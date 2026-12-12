"""Sandbox WebXR session state and marker helpers."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlencode

from pylsl import local_clock

SANDBOX_VISUAL_STATES = ["BLACK", "GRAY", "RED", "YELLOW", "WHITE", "NOISE"]
SANDBOX_RATES = [72, 80, 90, 120]


@dataclass
class SandboxSession:
    """
    Data class representing a single Sandbox session.

    Parameters
    ----------
    session_id : str
        The unique identifier for the session.
    started_at : str
        The ISO-8601 formatted timestamp when the session began.
    launch_url : str
        The URL used to launch the VR headset into this sandbox environment.
    status : str, optional
        The current status of the session ('running', 'ABORTED', etc.), by default "running".
    stopped_at : str, optional
        The timestamp when the session ended, if applicable, by default None.
    current_rate_hz : int, optional
        The currently applied refresh rate in Hz, by default None.
    current_visual_state : str, optional
        The current visual stimulus state displayed, by default None.
    """
    session_id: str
    started_at: str
    launch_url: str
    status: str = "running"
    stopped_at: Optional[str] = None
    current_rate_hz: Optional[int] = None
    current_visual_state: Optional[str] = None

    def to_dict(self) -> dict:
        """
        Convert the session state to a dictionary for API serialization.

        Returns
        -------
        dict
            A dictionary representation of the sandbox session suitable for JSON serialization.
        """
        return {
            "session_id": self.session_id,
            "mode": "sandbox",
            "session_label": "Sandbox",
            "marker_prefix": "SANDBOX",
            "control_profile": "manual",
            "started_at": self.started_at,
            "stopped_at": self.stopped_at,
            "status": self.status,
            "launch_url": self.launch_url,
            "rates": list(SANDBOX_RATES),
            "visual_states": list(SANDBOX_VISUAL_STATES),
            "current_rate_hz": self.current_rate_hz,
            "current_visual_state": self.current_visual_state,
        }


class SandboxSessionManager:
    """
    Owns the single interactive sandbox session.

    This manager guarantees that only one sandbox session runs at a time. It 
    generates the launch URLs and keeps track of the start and stop times.
    """

    def __init__(self) -> None:
        self.active_session: Optional[SandboxSession] = None

    def start(self) -> SandboxSession:
        """
        Starts a new sandbox session.

        Returns
        -------
        SandboxSession
            The newly created and activated sandbox session.

        Raises
        ------
        RuntimeError
            If a sandbox session is already running.
        """
        # Ensure we don't accidentally start a session when one is already active
        if self.active_session and self.active_session.status == "running":
            raise RuntimeError("A sandbox session is already running")

        session_id = self._new_session_id()
        launch_url = self._launch_url(session_id)
        
        # Instantiate and store the new session state
        self.active_session = SandboxSession(
            session_id=session_id,
            started_at=self._now(),
            launch_url=launch_url,
        )
        return self.active_session

    def stop(self, status: str = "ABORTED") -> Optional[SandboxSession]:
        """
        Stops the currently active sandbox session.

        Parameters
        ----------
        status : str, optional
            The final status string to assign to the session, by default "ABORTED".

        Returns
        -------
        SandboxSession | None
            The session object that was stopped, or None if no session was active.
        """
        if self.active_session is None:
            return None
            
        # Update the final state before clearing it from the manager
        self.active_session.status = status
        self.active_session.stopped_at = self._now()
        stopped = self.active_session
        self.active_session = None
        return stopped

    def find_session(self, session_id: Optional[str] = None) -> Optional[SandboxSession]:
        """
        Retrieves the active session, optionally matching a specific session ID.

        Parameters
        ----------
        session_id : str, optional
            The ID to match against the active session, by default None.

        Returns
        -------
        SandboxSession | None
            The matched session, or None if no match is found.
        """
        session = self.active_session
        if session is None:
            return None
            
        # If an ID is provided, it must strictly match the active session ID
        if session_id and session.session_id != session_id:
            return None
        return session

    @staticmethod
    def _launch_url(session_id: str) -> str:
        """
        Constructs the query string and URL required by the WebXR application.

        Parameters
        ----------
        session_id : str
            The session identifier.

        Returns
        -------
        str
            The full launch URL.
        """
        query = urlencode(
            {
                "mode": "sandbox",
                "session": session_id,
                "rates": ",".join(str(rate) for rate in SANDBOX_RATES),
                "condition": "manual",
            }
        )
        return f"vr.html?{query}"

    @staticmethod
    def _new_session_id() -> str:
        """
        Generates a timestamped, unique identifier for a session.

        Returns
        -------
        str
            The generated session ID string.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        return f"sandbox-{stamp}-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _now() -> str:
        """
        Returns the current UTC time in ISO-8601 format.

        Returns
        -------
        str
            The formatted timestamp string.
        """
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SandboxMarkerService:
    """
    Formats LSL markers for raw WebXR and sandbox commands.

    This service translates sandbox actions (like changing colors or rates) into 
    standardized Lab Streaming Layer (LSL) markers, ensuring that the manual 
    stimuli are properly synchronized with the EEG data.
    """

    def __init__(self, board_manager, session_manager: SandboxSessionManager) -> None:
        """
        Parameters
        ----------
        board_manager : object
            The manager handling the BrainFlow streaming and LSL markers.
        session_manager : SandboxSessionManager
            The manager tracking the active sandbox session.
        """
        self._bfm = board_manager
        self._sessions = session_manager

    def start_session(self, session: SandboxSession) -> list[str]:
        """
        Emits an LSL marker indicating the start of a sandbox session.

        Parameters
        ----------
        session : SandboxSession
            The session being started.

        Returns
        -------
        list[str]
            A list containing the emitted markers.
        """
        payload = {
            "session_id": session.session_id,
            "mode": "sandbox",
            "control_profile": "manual",
            "rates": list(SANDBOX_RATES),
            "visual_states": list(SANDBOX_VISUAL_STATES),
        }
        marker = f"SANDBOX_START:{json.dumps(payload, sort_keys=True)}"
        self._push(marker)
        return [marker]

    def stop_session(self, session: SandboxSession, status: str) -> list[str]:
        """
        Emits an LSL marker indicating the end of a sandbox session.

        Parameters
        ----------
        session : SandboxSession
            The session being stopped.
        status : str
            The reason or status for stopping.

        Returns
        -------
        list[str]
            A list containing the emitted markers.
        """
        marker = f"SANDBOX_STOP:{status}"
        self._push(marker)
        return [marker]

    def event(
        self,
        *,
        rate_hz: Optional[int] = None,
        visual_state: Optional[str] = None,
        raw_marker: Optional[str] = None,
    ) -> dict:
        """
        Emits a generic event marker.

        Parameters
        ----------
        rate_hz : int, optional
            The refresh rate associated with the event.
        visual_state : str, optional
            The visual state associated with the event.
        raw_marker : str, optional
            An explicitly provided marker string; overrides auto-generation.

        Returns
        -------
        dict
            A dictionary containing the generated timestamps and markers.
        """
        # Decide between an explicit string or generating a fallback standard marker
        marker = raw_marker or self._fallback_marker(rate_hz=rate_hz, visual_state=visual_state)
        
        # Only push to LSL if a marker string was actually created
        ts = self._push(marker) if marker else local_clock()
        return {"timestamp": ts, "lsl_timestamp": ts, "markers": [marker] if marker else []}

    def sandbox_command(
        self,
        session: SandboxSession,
        *,
        action: str,
        rate_hz: Optional[int] = None,
        color: Optional[str] = None,
    ) -> list[str]:
        """
        Executes a sandbox command and pushes corresponding LSL markers.

        Parameters
        ----------
        session : SandboxSession
            The current active session to update.
        action : str
            The action to perform ('set_rate', 'set_color', 'start_noise', 'stop_noise').
        rate_hz : int, optional
            The rate to apply, required if action is 'set_rate'.
        color : str, optional
            The color hex code to apply, required if action is 'set_color'.

        Returns
        -------
        list[str]
            The list of LSL markers that were pushed as a result of the command.
        """
        markers: list[str] = []

        # Route the action to the correct state update and marker formulation
        if action == "set_rate" and rate_hz is not None:
            session.current_rate_hz = int(rate_hz)
            markers.append(f"SANDBOX_RATE:{int(rate_hz)}")
        elif action == "set_color" and color:
            state = self._color_to_state(color)
            session.current_visual_state = state
            markers.append(f"SANDBOX_STATE:{state}_ON")
        elif action == "start_noise":
            session.current_visual_state = "NOISE"
            markers.append("SANDBOX_STATE:NOISE_ON")
        elif action == "stop_noise":
            session.current_visual_state = "BLACK"
            markers.append("SANDBOX_STATE:NOISE_OFF")

        for marker in markers:
            self._push(marker)
        return markers

    def _push(self, marker: str) -> float:
        """
        Internal helper to push a marker to the board manager if streaming.

        Parameters
        ----------
        marker : str
            The string to embed in the LSL stream.

        Returns
        -------
        float
            The LSL timestamp of the push, or local time if not streaming.
        """
        if self._bfm.is_streaming:
            ts = self._bfm.push_marker(marker)
            if ts is not None:
                return ts
        return local_clock()

    @staticmethod
    def _fallback_marker(rate_hz: Optional[int], visual_state: Optional[str]) -> Optional[str]:
        """
        Constructs a standard marker string based on rate and visual state.

        Parameters
        ----------
        rate_hz : int, optional
            The refresh rate.
        visual_state : str, optional
            The visual state.

        Returns
        -------
        str | None
            The formatted marker string, or None if neither rate nor state is given.
        """
        if rate_hz is not None and visual_state:
            return f"{int(rate_hz)}HZ_{visual_state.upper()}_ON"
        if visual_state:
            return f"{visual_state.upper()}_ON"
        if rate_hz is not None:
            return f"RATE:{int(rate_hz)}"
        return None

    @staticmethod
    def _color_to_state(color: str) -> str:
        """
        Maps a hex color string to its corresponding state name.

        Parameters
        ----------
        color : str
            The hex color code (e.g., '#ff0000').

        Returns
        -------
        str
            The normalized uppercase state name (e.g., 'RED').
        """
        normalized = color.strip().lower()
        return {
            "#000000": "BLACK",
            "#808080": "GRAY",
            "#ff0000": "RED",
            "#ffff00": "YELLOW",
            "#ffffff": "WHITE",
        }.get(normalized, normalized.upper())
