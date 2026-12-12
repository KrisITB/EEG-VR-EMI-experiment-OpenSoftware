"""``RunProvenanceBuilder`` -- builds run-level audit metadata for
protocol-owned runs.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
"""

from __future__ import annotations

import platform
from pathlib import Path
from typing import Optional

from emulators.openbci import display_profile_for_headset
from vr.backends import vr_backend_for_headset

from eeg.runtime_fingerprint import cached_runtime_fingerprint
from .manifest_utils import _looks_like_git_hash, _normalize_enum_value, _now, _optional_int
from .run_record import ProtocolRun


class RunProvenanceBuilder:
    """
    Builds run-level audit metadata for protocol-owned runs.

    This class compiles hardware versions, Git hashes, environment states,
    and display configurations into a comprehensive dictionary to provide
    traceability for any given experimental run.
    """

    def __init__(self, *, repo_root: Optional[Path] = None) -> None:
        """
        Initializes the provenance builder.

        Parameters
        ----------
        repo_root : Path, optional
            The root directory of the repository. If not provided, it is
            inferred relative to this file's location.
        """
        # Resolve the repository root to locate the Git metadata directory
        self.repo_root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]

    def build(self, run: ProtocolRun, board_manager) -> dict:
        """
        Constructs the comprehensive provenance dictionary for a protocol run.

        Parameters
        ----------
        run : ProtocolRun
            The run for which provenance is being built.
        board_manager : object
            The hardware board manager handling the EEG connection.

        Returns
        -------
        dict
            A dictionary containing environment, hardware, and protocol metadata.
        """
        # Extract live sample rates from the active board connection
        lsl_sample_rate = _optional_int(getattr(board_manager, "sample_rate", None))
        sd_sample_rate = _optional_int(getattr(board_manager, "sd_sample_rate", None)) or 250
        
        # Determine headset capabilities
        headset_model = self._headset_model(run)
        panel_profile = display_profile_for_headset(headset_model)
        identity_provider = getattr(board_manager, "hardware_identity", None)
        hardware_identity = identity_provider() if callable(identity_provider) else None
        
        # Assemble the provenance block combining system and protocol details
        return {
            "created_at": _now(),
            "git_hash": self.git_hash(),
            # the runtime the Run was collected under (commit above is
            # provenance; the fingerprint is what "same software" means).
            "runtime_fingerprint": self.runtime_fingerprint(),
            "python_version": platform.python_version(),
            "mne_version": self.mne_version(),
            "brainflow_board_id": self.brainflow_board_id(board_manager),
            "brainflow_version": (
                hardware_identity.get("brainflow_version")
                if isinstance(hardware_identity, dict)
                else None
            ),
            "hardware_identity": hardware_identity,
            "lsl_sample_rate_hz": lsl_sample_rate,
            "sd_sample_rate_hz": sd_sample_rate,
            "headset_model": headset_model,
            "panel_technology": run.config.get("panel_technology") or panel_profile.technology,
            "vr_backend": run.config.get("vr_backend") or vr_backend_for_headset(headset_model),
            "refresh_rate_hz": self._refresh_rate(run),
            "brightness": run.config.get("brightness")
            or run.config.get("brightness_level")
            or run.config.get("brightness_percent"),
            "adb_serial": run.config.get("adb_serial"),
            "prng_seed": run.config.get("prng_seed") or run.protocol.prng_seed,
            "sd_transfer_status": None,
            "sd_transfer_provenance": None,
            "sd_transfer": None,
            "impedance_baselines": {"pre": None, "post": None},
        }

    def runtime_fingerprint(self) -> Optional[str]:
        """runtime fingerprint of the repository, computed once
        process (``eeg.runtime_fingerprint``); ``None`` when unknown."""

        found = cached_runtime_fingerprint(self.repo_root)
        return found.fingerprint if found.known else None

    def git_hash(self) -> Optional[str]:
        """
        Retrieves the current Git commit hash of the repository.

        Returns
        -------
        str or None
            The full Git hash, or None if the Git directory cannot be read.
        """
        # Locate the .git directory safely
        git_dir = self._git_dir()
        if git_dir is None:
            return None
        head_path = git_dir / "HEAD"
        try:
            head = head_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None

        # Parse the HEAD reference to resolve the actual commit hash
        if head.startswith("ref:"):
            ref = head.partition(":")[2].strip()
            try:
                # Read the loose ref first
                value = (git_dir / ref).read_text(encoding="utf-8").strip()
            except OSError:
                # Fall back to packed-refs if the ref is packed
                value = self._packed_ref(git_dir, ref)
        else:
            # If detached HEAD, the file contains the hash directly
            value = head
            
        return value if _looks_like_git_hash(value) else None

    @staticmethod
    def mne_version() -> Optional[str]:
        """
        Retrieves the installed MNE Python version safely.

        Returns
        -------
        str or None
            The MNE version string, or None if the package is unavailable.
        """
        # Try to import MNE locally to avoid hard dependencies if it's absent
        try:
            import mne
        except Exception:
            return None
        return getattr(mne, "__version__", None)

    @staticmethod
    def brainflow_board_id(board_manager) -> Optional[str]:
        """
        Retrieves the active Brainflow Board ID.

        Parameters
        ----------
        board_manager : object
            The hardware board manager.

        Returns
        -------
        str or None
            The string representation of the board ID enum value.
        """
        # Extract the configured board ID from the manager
        board_id = getattr(board_manager, "board_id", None)
        if board_id is None:
            try:
                # Fall back to the default module configuration if not found
                from eeg.board import BOARD_ID
            except Exception:
                return None
            board_id = BOARD_ID
        return _normalize_enum_value(board_id)

    def _headset_model(self, run: ProtocolRun) -> Optional[str]:
        """
        Resolves the headset model used in the run.

        Parameters
        ----------
        run : ProtocolRun
            The run being evaluated.

        Returns
        -------
        str or None
            The model name of the headset.
        """
        # Check various config keys and fall back to the protocol definition
        return (
            run.config.get("headset_model")
            or run.config.get("headset")
            or run.config.get("hmd_model")
            or run.protocol.headset
        )

    def _refresh_rate(self, run: ProtocolRun) -> Optional[int]:
        """
        Resolves the configured refresh rate.

        Parameters
        ----------
        run : ProtocolRun
            The run being evaluated.

        Returns
        -------
        int or None
            The refresh rate in Hz.
        """
        # Look for explicit refresh rate overrides in the configuration
        explicit = (
            run.config.get("refresh_rate_hz")
            or run.config.get("refresh_rate")
            or run.config.get("rate_hz")
        )
        if explicit is not None:
            return _optional_int(explicit)
            
        # If the protocol specifies only one rate, use it as the implicit default
        if len(run.protocol.rates) == 1:
            return int(run.protocol.rates[0])
        return None

    @staticmethod
    def _packed_ref(git_dir: Path, ref: str) -> Optional[str]:
        """
        Looks up a Git reference in the packed-refs file.

        Parameters
        ----------
        git_dir : Path
            The path to the .git directory.
        ref : str
            The reference to locate (e.g., 'refs/heads/main').

        Returns
        -------
        str or None
            The Git hash if found, otherwise None.
        """
        try:
            # Read the entire packed-refs file
            lines = (git_dir / "packed-refs").read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
            
        # Parse each line, skipping comments and traits
        for line in lines:
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            value, _, packed_ref = line.partition(" ")
            if packed_ref.strip() == ref:
                return value.strip()
        return None

    def _git_dir(self) -> Optional[Path]:
        """
        Locates the active .git directory, handling submodules or worktrees.

        Returns
        -------
        Path or None
            The path to the Git directory if valid.
        """
        git_path = self.repo_root / ".git"
        if git_path.is_dir():
            return git_path
        if not git_path.is_file():
            return None
            
        # If it's a file, it might be a git-worktree pointer
        try:
            pointer = git_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        prefix, _, raw_path = pointer.partition(":")
        if prefix.strip().lower() != "gitdir" or not raw_path.strip():
            return None
            
        candidate = Path(raw_path.strip())
        if not candidate.is_absolute():
            candidate = self.repo_root / candidate
        return candidate


