"""``ProtocolMarkerTracker`` -- parses WebXR protocol JSON markers into run
manifest provenance.

Move-only split of the former single-file ``eeg/protocols.py`` ((b)). No logic changed.
"""

from __future__ import annotations

import json
from typing import Optional

from .manifest_utils import _json_safe, _now


class ProtocolMarkerTracker:
    """
    Parses WebXR protocol JSON markers into run manifest provenance.

    This class filters incoming LSL markers, extracting structured protocol
    lifecycle events (like condition starts and protocol stops) to append
    them to the experiment manifest for robust audit trails.
    """

    MARKER_TYPES = {
        "PROTOCOL_START",
        "STIMULUS_SEQUENCE_COMPLETE",
        "REFRESH_STABILIZATION_START",
        "REFRESH_STABILIZATION_END",
        "CONDITION_START",
        "CONDITION_END",
        "PROTOCOL_STOP",
    }

    def record(self, manifest: dict, *, ts: float, marker: str) -> bool:
        """
        Attempts to parse and record a marker event in the manifest.

        Parameters
        ----------
        manifest : dict
            The protocol run manifest to mutate.
        ts : float
            The LSL timestamp of the marker.
        marker : str
            The raw marker string received from the LSL stream.

        Returns
        -------
        bool
            True if the marker was parsed and recorded, False otherwise.
        """
        # Parse the raw string into a recognized type and JSON payload
        marker_type, payload = self._parse(marker)
        if marker_type is None:
            return False
            
        # Ensure the marker belongs to the current manifest's run
        if not self._matches_manifest(manifest, payload):
            return False

        # Build the generic event structure
        events = manifest.setdefault("events", [])
        event = {
            "type": marker_type,
            "lsl_timestamp": float(ts),
            "recorded_at": _now(),
            "payload": payload,
        }
        if "sequence_index" in payload:
            event["sequence_index"] = payload.get("sequence_index")
        events.append(event)

        # Handle specific marker types to update higher-level manifest state
        if marker_type == "PROTOCOL_START":
            self._record_protocol_start(manifest, payload)
        elif marker_type in {"CONDITION_START", "CONDITION_END"}:
            self._record_condition_event(manifest, marker_type, payload, ts)
            self._record_sequence_if_present(manifest, payload, source="browser_marker")
        elif marker_type == "PROTOCOL_STOP":
            webxr = manifest.setdefault("webxr", {})
            webxr["protocol_stop_marker_at"] = _now()
            self._record_sequence_if_present(manifest, payload, source="browser_marker")

        return True

    def _record_protocol_start(self, manifest: dict, payload: dict) -> None:
        """
        Extracts initialization metadata from the PROTOCOL_START marker.

        Parameters
        ----------
        manifest : dict
            The manifest being updated.
        payload : dict
            The payload extracted from the marker.
        """
        webxr = manifest.setdefault("webxr", {})
        # Copy relevant start parameters into the webxr provenance block
        for key in (
            "hypothesis_name",
            "run_id",
            "session_id",
            "prng_seed",
            "prng_algorithm",
            "headset",
        ):
            if key in payload and payload.get(key) is not None:
                webxr[key] = payload.get(key)
                
        self._record_sequence_if_present(manifest, payload, source="browser_marker")
        webxr["protocol_start_marker_at"] = _now()

    def _record_sequence_if_present(self, manifest: dict, payload: dict, *, source: str) -> None:
        """
        Extracts the generated stimulus sequence if embedded in the marker.

        Parameters
        ----------
        manifest : dict
            The manifest being updated.
        payload : dict
            The payload which might contain the sequence array.
        source : str
            A label indicating where the sequence data originated.
        """
        sequence = payload.get("sequence")
        if not isinstance(sequence, list):
            return
            
        webxr = manifest.setdefault("webxr", {})
        webxr["sequence"] = _json_safe(sequence)
        webxr["sequence_source"] = source
        
        # Capture seed information if available
        if payload.get("prng_seed") is not None:
            webxr["prng_seed"] = payload.get("prng_seed")
            manifest.setdefault("provenance", {})["prng_seed"] = payload.get("prng_seed")
        if payload.get("prng_algorithm") is not None:
            webxr["prng_algorithm"] = payload.get("prng_algorithm")

    def _record_condition_event(self, manifest: dict, marker_type: str, payload: dict, ts: float) -> None:
        """
        Records the structured start/end interval bounds for a specific stimulus condition.

        Parameters
        ----------
        manifest : dict
            The manifest being updated.
        marker_type : str
            Either 'CONDITION_START' or 'CONDITION_END'.
        payload : dict
            The marker payload.
        ts : float
            The LSL timestamp of the event.
        """
        condition_events = manifest.setdefault("condition_events", [])
        condition_events.append(
            {
                "event": "start" if marker_type == "CONDITION_START" else "end",
                "sequence_index": payload.get("sequence_index"),
                "condition": _json_safe(payload.get("condition")),
                "condition_id": ((payload.get("condition") or {}).get("condition_id")),
                "epoch_id": payload.get("epoch_id"),
                "semantic_event_id": payload.get("semantic_event_id"),
                "refresh_revision": payload.get("refresh_revision"),
                "host_condition_event_id": payload.get("host_condition_event_id"),
                "lsl_timestamp": float(ts),
                "recorded_at": _now(),
            }
        )

    def _parse(self, marker: str) -> tuple[Optional[str], dict]:
        """
        Parses a raw marker string looking for a valid JSON payload format.

        Format expected: `MARKER_TYPE:{"json":"payload"}`

        Parameters
        ----------
        marker : str
            The raw string from LSL.

        Returns
        -------
        tuple[Optional[str], dict]
            A tuple containing the marker type and parsed dict payload. Returns
            (None, {}) if the marker is invalid or not a recognized type.
        """
        if not marker or ":" not in marker:
            return None, {}
            
        marker_type, _, raw_payload = marker.partition(":")
        if marker_type not in self.MARKER_TYPES:
            return None, {}
            
        try:
            payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            return None, {}
            
        if not isinstance(payload, dict):
            return None, {}
            
        return marker_type, payload

    def _matches_manifest(self, manifest: dict, payload: dict) -> bool:
        """
        Validates that the marker belongs to the current manifest's run session.

        Parameters
        ----------
        manifest : dict
            The run manifest.
        payload : dict
            The parsed marker payload containing run/session IDs.

        Returns
        -------
        bool
            True if the marker belongs to this run, False otherwise.
        """
        expected_run_id = manifest.get("run_id")
        payload_run_id = payload.get("run_id") or payload.get("session_id")
        # Ensure ID matches if both are present
        if payload_run_id and expected_run_id and payload_run_id != expected_run_id:
            return False

        expected_hypothesis = manifest.get("hypothesis_name")
        payload_hypothesis = payload.get("hypothesis_name")
        # Ensure hypothesis matches if both are present
        if payload_hypothesis and expected_hypothesis and payload_hypothesis != expected_hypothesis:
            return False

        return True
