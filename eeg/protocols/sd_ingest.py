"""``SDIngestService`` -- stops SD recording and canonicalizes hardware or
emulator SD attachments.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Callable, Optional

from .manifest_utils import _json_safe, _now
from .sd_attach import attach_sd_file_to_run

logger = logging.getLogger("eeg-vr-emi.protocols")


class SDIngestService:
    """
    Stops SD recording and canonicalizes hardware or emulator SD attachments.

    This service ensures that SD card recordings are safely terminated,
    manages asynchronous wait times to prevent file corruption, and
    automates the ingest of emulated recordings when applicable.
    """

    MANUAL_UPLOAD_REASON = (
        "Stock OpenBCI Cyton firmware does not expose an over-air SD file dump command. "
        "Copy the SD card file into data/sd_dropzone/; if matching is ambiguous, attach it from the run row in the Run Data Library."
    )

    def __init__(self, close_delay_s: Optional[float] = None) -> None:
        """
        Initializes the SD ingest service.

        Parameters
        ----------
        close_delay_s : float, optional
            The time to wait for the SD file handle to close gracefully.
        """
        # Use provided delay or read from environment/defaults
        self.close_delay_s = close_delay_s if close_delay_s is not None else float(os.getenv("EEG_SD_CLOSE_DELAY_S", "2.0"))
        self._tasks: set[asyncio.Task] = set()

    def start_job(
        self,
        *,
        run_dir: Path,
        run_id: str,
        board_manager,
        manifest_callback: Callable[[dict], None],
        restore_stream: bool = False,
    ) -> dict:
        """
        Queues or directly executes the SD card stop-and-ingest job.

        Parameters
        ----------
        run_dir : Path
            The directory for the current run.
        run_id : str
            The identifier of the run.
        board_manager : object
            The hardware board manager.
        manifest_callback : Callable
            A function to notify the manifest tracker of status changes.

        Returns
        -------
        dict
            The initial job status dictionary.
        """
        # Construct the queued status response
        status = {
            "status": "queued",
            "phase": "queued",
            "run_id": run_id,
            "started_at": _now(),
            "provenance": "automated",
        }
        self._write_status(run_dir, status)
        manifest_callback(status)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # If no asyncio loop is running, execute it synchronously
            final_status = asyncio.run(
                self._run_job(run_dir, run_id, board_manager, manifest_callback, restore_stream=restore_stream)
            )
            return final_status

        # If a loop exists, schedule it as an asynchronous task
        task = loop.create_task(
            self._run_job(run_dir, run_id, board_manager, manifest_callback, restore_stream=restore_stream),
            name=f"sd-ingest-{run_id}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return status

    async def close(self, *, timeout_s: float = 15.0) -> None:
        """Finish owned SD close/ingest jobs before application shutdown."""

        tasks = [task for task in self._tasks if not task.done()]
        if not tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=max(timeout_s, self.close_delay_s + 1.0),
            )
        except asyncio.TimeoutError:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job(
        self,
        run_dir: Path,
        run_id: str,
        board_manager,
        manifest_callback: Callable[[dict], None],
        *,
        restore_stream: bool = False,
    ) -> dict:
        """
        Executes the logic to stop the SD recording and manage the file.

        Parameters
        ----------
        run_dir : Path
            The run directory.
        run_id : str
            The run identifier.
        board_manager : object
            The board manager object.
        manifest_callback : Callable
            The callback for updating the manifest.

        Returns
        -------
        dict
            The final status of the job.
        """
        # Mark the job as running and update the tracker
        status = {
            "status": "running",
            "phase": "stop_sd_recording",
            "run_id": run_id,
            "started_at": _now(),
            "provenance": "automated",
        }
        self._write_status(run_dir, status)
        manifest_callback(status)

        try:
            # Issue the stop command to the board
            stop_result = await self._stop_sd_recording(board_manager, restore_stream=restore_stream)
            stop_summary = self._sd_stop_summary(stop_result)
            
            # Transition to waiting for the SD card file handle to flush
            status.update({"phase": "waiting_for_file_close"})
            if stop_summary:
                status["sd_stop"] = stop_summary
            self._write_status(run_dir, status)
            manifest_callback(status)
            
            # Delay to ensure SD hardware has time to save the file
            if self.close_delay_s > 0 and not bool(
                isinstance(stop_result, dict)
                and stop_result.get("close_delay_completed")
            ):
                await asyncio.sleep(self.close_delay_s)
                
            # If emulating, automatically copy the mock SD file
            if getattr(board_manager, "is_emulator", False):
                status.update(
                    await asyncio.to_thread(
                        self._attach_emulated_sd_recording,
                        run_dir,
                        run_id,
                        board_manager,
                        stop_result,
                    )
                )
            else:
                # Actual hardware requires manual user upload via dropzone
                status.update(self._manual_upload_required_status())
        except Exception as exc:
            # Catch errors to prevent silents failure in background tasks
            logger.exception("SD ingest failed for %s.", run_id)
            status.update(self._manual_upload_required_status(phase="failed", reason=str(exc)))

        # Finalize the status state
        self._write_status(run_dir, status)
        manifest_callback(status)
        return status

    async def _stop_sd_recording(self, board_manager, *, restore_stream: bool = False) -> Optional[dict]:
        """
        Issues the command to stop the SD recording.

        Parameters
        ----------
        board_manager : object
            The hardware abstraction layer manager.

        Returns
        -------
        dict or None
            A summary of the stop command result.
        """
        # Handle emulator paths cleanly
        if getattr(board_manager, "is_emulator", False) and hasattr(board_manager, "stop_emulated_sd_recording"):
            return await asyncio.to_thread(board_manager.stop_emulated_sd_recording)

        if getattr(board_manager, "source_mode", None) == "hardware":
            closer = getattr(board_manager, "close_physical_main_recording", None)
            if not callable(closer):
                raise RuntimeError(
                    "Physical board manager lacks the authoritative stopped-state SD close"
                )
            # D-WALK-4 (pm157): the restart, when asked, is the close's own last step.
            if restore_stream:
                return await closer(close_delay_s=self.close_delay_s, restore_stream=True)
            return await closer(close_delay_s=self.close_delay_s)
            
        # Retain the non-physical test/provisional adapter.
        board = getattr(board_manager, "board", None)
        sender = getattr(board_manager, "send_board_command", None)
        if board is not None and callable(sender):
            result = await asyncio.to_thread(
                sender, "j", provenance="protocol_sd_stop"
            )
            return {"status": "stopped", "board_response": result}
        if board is not None and hasattr(board, "config_board"):
            result = await asyncio.to_thread(board.config_board, "j")
            return {"status": "stopped", "board_response": result}
        return None

    def _attach_emulated_sd_recording(
        self,
        run_dir: Path,
        run_id: str,
        board_manager,
        stop_result: Optional[dict],
    ) -> dict:
        """
        Locates and attaches an emulated SD file to the run directory.

        Parameters
        ----------
        run_dir : Path
            The target run directory.
        run_id : str
            The target run ID.
        board_manager : object
            The emulator board manager.
        stop_result : dict or None
            Metadata returned from stopping the emulator.

        Returns
        -------
        dict
            The final attachment status payload.

        Raises
        ------
        FileNotFoundError
            If the emulator did not yield a valid SD file path.
        """
        # Attempt to determine which file the emulator generated
        source = self.emulated_sd_source_path(board_manager, stop_result, run_id=run_id)
        if source is None:
            raise FileNotFoundError("No emulated SD recording path was reported by the OpenBCI emulator.")
        if not source.exists():
            raise FileNotFoundError(f"Emulated SD recording does not exist: {source}")

        # Create the mockup directory and copy the file
        mockup_run_dir = self._emulated_sd_mockup_root(run_dir) / run_id
        mockup_run_dir.mkdir(parents=True, exist_ok=True)
        mockup_file = self._unique_path(mockup_run_dir / source.name)
        shutil.copy2(source, mockup_file)

        # Trigger the standard attachment flow for the mock file
        attached = attach_sd_file_to_run(run_dir, mockup_file, provenance="emulator_mockup_auto_attach")
        if not attached.get("marked_file"):
            # Flag for review if the emulator didn't properly sync markers
            return {
                "status": "manual_upload_required",
                "phase": "emulator_mockup_needs_review",
                "provenance": "emulator_mockup_auto_attach",
                "reason": "Emulator SD recording did not contain complete H1 SD-side sync events.",
                "raw_file": attached["raw_file"],
                "parsed_file": attached.get("parsed_file"),
                "marked_file": attached.get("marked_file"),
                "marker_alignment": attached.get("marker_alignment"),
                "mockup_file": str(mockup_file),
                "emulated_sd_source": str(source),
                "size_bytes": attached["size_bytes"],
                "completed_at": _now(),
            }
            
        # Report successful ingestion of the mockup
        return {
            "status": "complete",
            "phase": "emulator_mockup_auto_attach",
            "provenance": "emulator_mockup_auto_attach",
            "raw_file": attached["raw_file"],
            "parsed_file": attached.get("parsed_file"),
            "marked_file": attached.get("marked_file"),
            "marker_alignment": attached.get("marker_alignment"),
            "mockup_file": str(mockup_file),
            "emulated_sd_source": str(source),
            "size_bytes": attached["size_bytes"],
            "completed_at": _now(),
        }

    def emulated_sd_source_path(self, board_manager, stop_result: Optional[dict], *, run_id: Optional[str] = None) -> Optional[Path]:
        """
        Determines the most likely valid SD file generated by the emulator.

        Parameters
        ----------
        board_manager : object
            The emulator board manager.
        stop_result : dict, optional
            The command payload containing path hints.
        run_id : str, optional
            The run ID to match against file contents.

        Returns
        -------
        Path or None
            The chosen file path, if found.
        """
        candidate_paths: list[Path] = []
        exact_run_paths: list[Path] = []
        candidate_values = []
        
        # Look for explicit paths in the stop payload
        if isinstance(stop_result, dict):
            direct_sd = stop_result.get("sd_card") if isinstance(stop_result.get("sd_card"), dict) else {}
            emulator = stop_result.get("emulator") if isinstance(stop_result.get("emulator"), dict) else {}
            emulator_sd = emulator.get("sd_card") if isinstance(emulator.get("sd_card"), dict) else {}
            candidate_values.extend(
                [
                    (stop_result.get("path"), stop_result.get("run_id")),
                    (direct_sd.get("path"), direct_sd.get("run_id")),
                    (emulator_sd.get("path"), emulator_sd.get("run_id")),
                ]
            )
        for value, candidate_run_id in candidate_values:
            if value:
                path = Path(value)
                candidate_paths.append(path)
                if run_id and candidate_run_id == run_id:
                    exact_run_paths.append(path)

        # Ask the emulator for any recordings it knows about
        if hasattr(board_manager, "list_emulated_sd_recordings"):
            recordings = board_manager.list_emulated_sd_recordings()
            for item in recordings:
                if item.get("path"):
                    path = Path(item["path"])
                    candidate_paths.append(path)
                    segment = item.get("segment") if isinstance(item.get("segment"), dict) else {}
                    candidate_run_id = item.get("run_id") or segment.get("run_id")
                    if run_id and candidate_run_id == run_id:
                        exact_run_paths.append(path)

        # Deduplicate paths
        unique_paths: list[Path] = []
        seen: set[str] = set()
        for path in candidate_paths:
            key = str(path.resolve(strict=False))
            if key in seen or not path.exists():
                continue
            seen.add(key)
            unique_paths.append(path)
            
        if not unique_paths:
            return None

        # The emulator records the owning Run ID in its stopped-segment metadata.
        # Prefer that authoritative association over file age/size heuristics, which
        # can select a neighbouring run when several SD files share one directory.
        exact_keys = {str(path.resolve(strict=False)) for path in exact_run_paths if path.exists()}
        exact_candidates = [path for path in unique_paths if str(path.resolve(strict=False)) in exact_keys]
        if len(exact_candidates) == 1:
            return exact_candidates[0]
        if len(exact_candidates) > 1:
            return None

        # Score paths based on how well their contents match the expected protocol sync events
        scored = [(self._emulated_sd_sync_score(path, run_id=run_id), path) for path in unique_paths]
        sync_candidates = [item for item in scored if item[0]["condition_pairs"] > 0]
        
        if len(sync_candidates) == 1:
            return sync_candidates[0][1]

        # Missing or ambiguous exact Run association must not silently attach a
        # neighbouring emulator recording.
        return None

    @staticmethod
    def _emulated_sd_sync_score(path: Path, *, run_id: Optional[str] = None) -> dict:
        """
        Scans a text-based emulated SD file to calculate a sync marker score.

        Parameters
        ----------
        path : Path
            The file path to score.
        run_id : str, optional
            The specific run ID to demand in the text headers.

        Returns
        -------
        dict
            A scoring dictionary including event counts and file properties.
        """
        event_count = 0
        condition_starts = 0
        condition_ends = 0
        try:
            # Read line by line to handle large mockup files safely
            with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if "H1SYNCv1" not in line:
                        continue
                    if run_id and f"run={run_id}" not in line and f"%Run ID = {run_id}" not in line:
                        continue
                    # Count synchronization markers indicating proper protocol execution
                    event_count += line.count("H1SYNCv1")
                    condition_starts += line.count("event=CONDITION_START")
                    condition_ends += line.count("event=CONDITION_END")
        except OSError:
            pass
            
        stat = Path(path).stat() if Path(path).exists() else None
        return {
            "event_count": event_count,
            "condition_starts": condition_starts,
            "condition_ends": condition_ends,
            "condition_pairs": min(condition_starts, condition_ends),
            "size_bytes": stat.st_size if stat else 0,
            "modified": stat.st_mtime if stat else 0.0,
        }

    def _emulated_sd_mockup_root(self, run_dir: Path) -> Path:
        """
        Determines the root directory for storing emulator mockups.

        Parameters
        ----------
        run_dir : Path
            The current active run directory.

        Returns
        -------
        Path
            The path to the mockup root.
        """
        # Respect environment variable overrides
        configured = os.getenv("EEG_EMULATED_SD_MOCKUP_DIR")
        if configured:
            path = Path(configured)
            return path if path.is_absolute() else Path.cwd() / path
            
        # Default to a sibling directory of the run tree
        return Path(run_dir).parent.parent / "sd_mockup"

    @staticmethod
    def _unique_path(path: Path) -> Path:
        """
        Generates a unique path by appending a counter if the file exists.

        Parameters
        ----------
        path : Path
            The intended target path.

        Returns
        -------
        Path
            A guaranteed non-colliding file path.
        """
        if not path.exists():
            return path
        counter = 2
        while True:
            # Append _2, _3, etc., until a free name is found
            candidate = path.with_name(f"{path.stem}_{counter}{path.suffix}")
            if not candidate.exists():
                return candidate
            counter += 1

    def _manual_upload_required_status(self, *, phase: str = "manual_upload_required", reason: Optional[str] = None) -> dict:
        """
        Builds the standard status dictionary indicating human intervention is needed.

        Parameters
        ----------
        phase : str, optional
            The current workflow phase.
        reason : str, optional
            The explanation for why manual upload is required.

        Returns
        -------
        dict
            The status dictionary.
        """
        return {
            "status": "manual_upload_required",
            "phase": phase,
            "provenance": "manual_upload_required",
            "reason": reason or self.MANUAL_UPLOAD_REASON,
            "operator_action": "copy_sd_card_to_dropzone_or_manual_upload",
            "completed_at": _now(),
        }

    @staticmethod
    def _sd_stop_summary(stop_result: Optional[dict]) -> Optional[dict]:
        """
        Extracts a clean summary of the board's SD stop result payload.

        Parameters
        ----------
        stop_result : dict, optional
            The raw data returned by the board/emulator on stop.

        Returns
        -------
        dict or None
            A simplified summary dictionary.
        """
        if not isinstance(stop_result, dict):
            return None
            
        # Flatten nested emulator or SD card properties safely
        sd_card = stop_result.get("sd_card") if isinstance(stop_result.get("sd_card"), dict) else {}
        emulator = stop_result.get("emulator") if isinstance(stop_result.get("emulator"), dict) else {}
        emulator_sd = emulator.get("sd_card") if isinstance(emulator.get("sd_card"), dict) else {}
        
        summary = {
            "status": stop_result.get("status") or stop_result.get("final_state"),
            "board_response": stop_result.get("board_response") or stop_result.get("close_response"),
            "close_command": stop_result.get("close_command"),
            "close_command_sent": stop_result.get("close_command_sent"),
            "close_delay_completed": stop_result.get("close_delay_completed"),
            "expected_filename": stop_result.get("expected_filename"),
            "connection_generation": stop_result.get("connection_generation"),
            "path": stop_result.get("path") or sd_card.get("path") or emulator_sd.get("path"),
            "duration": stop_result.get("duration") or sd_card.get("duration") or emulator_sd.get("duration"),
            "sample_rate_hz": stop_result.get("sample_rate_hz") or sd_card.get("sample_rate_hz") or emulator_sd.get("sample_rate_hz"),
            "samples_written": stop_result.get("samples_written") or sd_card.get("samples_written") or emulator_sd.get("samples_written"),
        }
        
        # Remove any null keys to keep JSON output clean
        return {key: value for key, value in summary.items() if value is not None}

    @staticmethod
    def _write_status(run_dir: Path, status: dict) -> None:
        """
        Writes the ingest status to a persistent JSON file in the run directory.

        Parameters
        ----------
        run_dir : Path
            The base run directory.
        status : dict
            The status data payload.
        """
        sd_dir = run_dir / "sd_card"
        sd_dir.mkdir(parents=True, exist_ok=True)
        # Serialize the status dictionary, sorting keys for predictability
        (sd_dir / "transfer_status.json").write_text(json.dumps(_json_safe(status), indent=2, sort_keys=True), encoding="utf-8")


