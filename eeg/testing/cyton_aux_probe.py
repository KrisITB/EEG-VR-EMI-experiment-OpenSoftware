"""QC-only stock-firmware Cyton AUX clock/marker capability probe.

The probe preserves raw Wireless and SD evidence and classifies only exact
observations.  Emulator evidence is permanently barred from hardware approval.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol

from eeg.acquisition.cyton_packets import (
    CYTON_PACKET_BYTES,
    CytonStopByte,
    RawPacketEvidence,
    parse_cyton_packet,
)
from eeg.acquisition.io import atomic_write_bytes, atomic_write_json
from eeg.contracts.canonical_json import canonical_json_bytes, canonical_json_sha256


CAPABILITY_SCHEMA = "cyton_aux_clock_marker_capability.v1"
PROBE_POLICY = "cyton_aux_clock_marker_probe.v1"
QC_MARKING = (
    "TECHNICAL_VALIDATION — QC ONLY — NON-SCIENTIFIC\n"
    "No condition-separated spectra, target powers, contrasts, statistical models, "
    "cluster maps, FDR maps, or scientific reports were generated."
)
KNOWN_PACKET_TYPES = tuple(range(0xC0, 0xC7))


class ProbeCase(str, Enum):
    A_MARKER = "A"
    B_TIMESTAMP_RAW_AUX = "B"
    C_MARKER_THEN_TIMESTAMP = "C"
    D_TIMESTAMP_THEN_MARKER = "D"
    E_MARKER_DURING_TIMESTAMP = "E"
    F_REPEATED_TIMESTAMP_SYNC = "F"
    G_STREAMING_MODE_TRANSITION = "G"
    H_DAISY_PARITY = "H"


class CapabilityClassification(str, Enum):
    CONTINUOUS_TIMESTAMP_WITH_SEMANTIC_UDF = "continuous_timestamp_with_semantic_udf"
    CONTINUOUS_TIMESTAMP_WITH_SYNC_PULSE_ONLY = "continuous_timestamp_with_sync_pulse_only"
    TIMESTAMP_MARKER_MODE_INTERLEAVE_SUPPORTED = "timestamp_marker_mode_interleave_supported"
    SEMANTIC_MARKER_ONLY = "semantic_marker_only"
    UNSUPPORTED_OR_AMBIGUOUS = "unsupported_or_ambiguous"


@dataclass(frozen=True)
class ProbePolicy:
    packet_observation_s: float = 0.25
    command_settle_s: float = 0.05
    marker_values: tuple[int, ...] = (0x39, 0x39, 0x28, 0x29)
    repeated_sync_count: int = 3
    sd_command: str = "a"
    max_packets: int = 250_000
    max_raw_bytes: int = CYTON_PACKET_BYTES * 250_000
    purpose: str = "TECHNICAL_VALIDATION"
    qc_only: bool = True
    scientific_output_allowed: bool = False
    policy_id: str = PROBE_POLICY

    def __post_init__(self) -> None:
        if self.purpose != "TECHNICAL_VALIDATION" or not self.qc_only:
            raise ValueError("the Cyton AUX probe is permanently QC-only")
        if self.scientific_output_allowed:
            raise ValueError("scientific output is prohibited for the Cyton AUX probe")
        if self.packet_observation_s <= 0 or self.max_packets <= 0:
            raise ValueError("probe bounds must be positive")
        if any(not 1 <= value <= 255 for value in self.marker_values):
            raise ValueError("marker probes must be nonzero unsigned bytes")


@dataclass(frozen=True)
class ProbeCommandEvidence:
    command_ordinal: int
    case_id: str
    command_hex: str
    command_display: str
    host_send_time_s: float
    host_send_monotonic_s: float
    host_response_time_s: float | None = None
    host_response_monotonic_s: float | None = None
    response_hex: str | None = None


@dataclass(frozen=True)
class LosslessSDRow:
    source_line_number: int
    raw_line: str
    columns: tuple[str, ...]
    sample_counter: int | None
    available_values: Mapping[str, str]


@dataclass(frozen=True)
class LosslessSDEvidence:
    source_name: str
    source_sha256: str
    byte_size: int
    metadata_records: tuple[tuple[str, str | None, int], ...]
    write_performance_records: tuple[str, ...]
    rows: tuple[LosslessSDRow, ...]
    raw_line_count: int
    columns: tuple[str, ...]
    board_timestamp_column: str | None
    marker_columns: tuple[str, ...]
    aux_columns: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "cyton_lossless_sd_evidence.v1",
            "source_name": self.source_name,
            "source_sha256": self.source_sha256,
            "byte_size": self.byte_size,
            "metadata_records": [list(item) for item in self.metadata_records],
            "write_performance_records": list(self.write_performance_records),
            "rows": [asdict(item) for item in self.rows],
            "raw_line_count": self.raw_line_count,
            "columns": list(self.columns),
            "board_timestamp_column": self.board_timestamp_column,
            "marker_columns": list(self.marker_columns),
            "aux_columns": list(self.aux_columns),
        }


def _parse_counter(value: str) -> int | None:
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text, 0)
    except ValueError:
        try:
            return int(text, 16)
        except ValueError:
            return None


def parse_lossless_sd_evidence(path: str | Path) -> LosslessSDEvidence:
    """Retain every source line while extracting only unambiguous fields."""

    source = Path(path)
    payload = source.read_bytes()
    text = payload.decode("utf-8", errors="replace")
    lines = text.splitlines()
    metadata: list[tuple[str, str | None, int]] = []
    performance: list[str] = []
    rows: list[LosslessSDRow] = []
    columns: tuple[str, ...] = ()
    pending_metadata: tuple[str, int] | None = None
    in_performance = False

    for line_number, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if stripped.startswith("%"):
            key, separator, inline = stripped.partition("=")
            if not separator:
                key, separator, inline = stripped.partition(":")
            value = inline.strip() if separator and inline.strip() else None
            metadata.append((key.strip(), value, line_number))
            normalized = key.lower()
            if normalized.startswith("%columns") and value:
                columns = tuple(item.strip() for item in value.split(","))
            pending_metadata = (key.strip(), line_number) if value is None else None
            in_performance = "%block" in normalized or "%over" in normalized
            if "%block" in normalized:
                pending_metadata = None
            continue
        if pending_metadata is not None and stripped:
            key, source_line = pending_metadata
            metadata.append((key, stripped, source_line))
            if key.lower().startswith("%columns"):
                columns = tuple(item.strip() for item in stripped.split(","))
            pending_metadata = None
            continue
        if in_performance:
            performance.append(raw_line)
            continue
        if not stripped:
            continue
        tokens = tuple(item.strip() for item in raw_line.split(","))
        normalized = tuple(item.lower() for item in tokens)
        if not columns and normalized and normalized[0] in {"sample_index", "sample", "row_index"}:
            columns = tokens
            continue
        available = {
            columns[index]: value
            for index, value in enumerate(tokens)
            if index < len(columns)
        }
        counter_value = None
        for name in ("package_counter", "packet_counter", "sample_counter"):
            match = next((value for key, value in available.items() if key.lower() == name), None)
            if match is not None:
                counter_value = _parse_counter(match)
                break
        if counter_value is None and tokens:
            counter_value = _parse_counter(tokens[0])
        rows.append(LosslessSDRow(line_number, raw_line, tokens, counter_value, available))

    normalized_columns = {value.lower(): value for value in columns}
    timestamp_name = next(
        (normalized_columns[key] for key in ("board_time_ms", "board_timestamp_ms", "board_uptime_ms") if key in normalized_columns),
        None,
    )
    aux_columns = tuple(value for value in columns if "aux" in value.lower() or "udf" in value.lower())
    marker_columns = tuple(value for value in columns if "marker" in value.lower())
    return LosslessSDEvidence(
        source_name=source.name,
        source_sha256="sha256:" + hashlib.sha256(payload).hexdigest(),
        byte_size=len(payload),
        metadata_records=tuple(metadata),
        write_performance_records=tuple(performance),
        rows=tuple(rows),
        raw_line_count=len(lines),
        columns=columns,
        board_timestamp_column=timestamp_name,
        marker_columns=marker_columns,
        aux_columns=aux_columns,
    )


def copy_and_verify_sd_evidence(source: str | Path, destination: str | Path) -> LosslessSDEvidence:
    src = Path(source)
    dst = Path(destination)
    if dst.exists():
        raise FileExistsError(f"refusing to overwrite preserved SD evidence: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    temporary = dst.with_name(f".copy-{uuid.uuid4().hex[:12]}.tmp")
    try:
        shutil.copyfile(src, temporary)
        source_digest = hashlib.sha256(src.read_bytes()).digest()
        copied_digest = hashlib.sha256(temporary.read_bytes()).digest()
        if source_digest != copied_digest:
            raise IOError("copied SD evidence failed digest verification")
        os.replace(temporary, dst)
    finally:
        temporary.unlink(missing_ok=True)
    return parse_lossless_sd_evidence(dst)


class CaptureLimitReached(RuntimeError):
    pass


class ProbeStopRequested(RuntimeError):
    pass


class BoundedPacketCapture:
    """One new append-only binary/JSONL raw capture with explicit bounds."""

    def __init__(
        self,
        root: str | Path,
        *,
        capture_id: str,
        daisy_attached: bool,
        max_packets: int,
        max_raw_bytes: int,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.capture_id = str(capture_id)
        self.daisy_attached = bool(daisy_attached)
        self.max_packets = int(max_packets)
        self.max_raw_bytes = int(max_raw_bytes)
        self.binary_path = self.root / "wireless_packets.raw33.bin"
        self.jsonl_path = self.root / "wireless_packets.v1.jsonl"
        if self.binary_path.exists() or self.jsonl_path.exists():
            raise FileExistsError("raw packet capture identity already exists")
        self._binary = self.binary_path.open("xb")
        self._jsonl = self.jsonl_path.open("xb")
        self.packet_count = 0
        self.raw_bytes = 0
        self._closed = False

    def append(
        self,
        packet: bytes,
        *,
        host_serial_receive_time_s: float,
        host_monotonic_time_s: float,
        brainflow_metadata: Mapping[str, Any] | None = None,
    ) -> RawPacketEvidence:
        if self._closed:
            raise RuntimeError("capture is closed")
        raw = bytes(packet)
        if self.packet_count + 1 > self.max_packets or self.raw_bytes + len(raw) > self.max_raw_bytes:
            raise CaptureLimitReached("bounded raw packet capture limit reached")
        parsed = parse_cyton_packet(raw, daisy_attached=self.daisy_attached)
        evidence = RawPacketEvidence(
            capture_id=self.capture_id,
            packet_ordinal=self.packet_count,
            host_serial_receive_time_s=float(host_serial_receive_time_s),
            host_monotonic_time_s=float(host_monotonic_time_s),
            brainflow_metadata=dict(brainflow_metadata or {}),
            parsed=parsed,
        )
        self._binary.write(raw)
        self._binary.flush()
        os.fsync(self._binary.fileno())
        self._jsonl.write(canonical_json_bytes(evidence.to_dict()) + b"\n")
        self._jsonl.flush()
        os.fsync(self._jsonl.fileno())
        self.packet_count += 1
        self.raw_bytes += len(raw)
        return evidence

    def close(self) -> dict[str, Any]:
        if not self._closed:
            self._binary.close()
            self._jsonl.close()
            self._closed = True
        artifacts = []
        for path in (self.binary_path, self.jsonl_path):
            payload = path.read_bytes()
            artifacts.append({
                "relative_path": path.name,
                "byte_size": len(payload),
                "sha256": "sha256:" + hashlib.sha256(payload).hexdigest(),
            })
        return {
            "schema_version": "cyton_bounded_raw_capture_manifest.v1",
            "capture_id": self.capture_id,
            "packet_count": self.packet_count,
            "raw_byte_count": self.raw_bytes,
            "complete_packet_bytes": CYTON_PACKET_BYTES,
            "append_only": True,
            "bounded": True,
            "daisy_attached": self.daisy_attached,
            "artifacts": artifacts,
        }

    def __enter__(self) -> "BoundedPacketCapture":
        return self

    def __exit__(self, _type, _value, _traceback) -> None:
        self.close()


class ProbeAdapter(Protocol):
    serial_port: str

    def open(self) -> None: ...
    def close(self) -> None: ...
    def write(self, command: bytes) -> bytes: ...
    def collect_packets(self, timeout_s: float) -> tuple[tuple[bytes, float, float], ...]: ...
    def identity(self) -> Mapping[str, Any]: ...


class StockCytonSerialProbeAdapter:
    """Raw serial access using only documented stock Cyton commands."""

    def __init__(self, serial_port: str, *, baud_rate: int = 115200) -> None:
        self.serial_port = str(serial_port)
        self.baud_rate = int(baud_rate)
        self._serial = None
        self._buffer = bytearray()
        self._identity: dict[str, Any] = {
            "serial_port": self.serial_port,
            "baud_rate": self.baud_rate,
            "daisy_attached": None,
            "brainflow_version": importlib.metadata.version("brainflow"),
        }

    def open(self) -> None:
        import serial

        self._serial = serial.Serial(self.serial_port, self.baud_rate, timeout=0.02)
        time.sleep(2.0)
        startup = bytes(self._serial.read_all())
        self._identity["dongle_startup_response_hex"] = startup.hex()

    def close(self) -> None:
        if self._serial is not None:
            self._serial.close()
            self._serial = None

    def write(self, command: bytes) -> bytes:
        if self._serial is None:
            raise RuntimeError("stock Cyton probe adapter is not open")
        payload = bytes(command)
        self._serial.write(payload)
        self._serial.flush()
        return b""

    def read_response(self, wait_s: float = 0.25) -> bytes:
        if self._serial is None:
            raise RuntimeError("stock Cyton probe adapter is not open")
        time.sleep(float(wait_s))
        return bytes(self._serial.read_all())

    def query_identity(self) -> Mapping[str, Any]:
        self.write(b"V")
        response = self.read_response(0.5)
        self._identity["cyton_firmware_version"] = response.decode("ascii", errors="replace").strip()
        self._identity["firmware_response_hex"] = response.hex()
        return self.identity()

    def collect_packets(self, timeout_s: float) -> tuple[tuple[bytes, float, float], ...]:
        if self._serial is None:
            raise RuntimeError("stock Cyton probe adapter is not open")
        deadline = time.monotonic() + float(timeout_s)
        found: list[tuple[bytes, float, float]] = []
        while time.monotonic() < deadline:
            chunk = self._serial.read(self._serial.in_waiting or 1)
            wall = time.time()
            monotonic = time.monotonic()
            if chunk:
                self._buffer.extend(chunk)
            while len(self._buffer) >= CYTON_PACKET_BYTES:
                try:
                    start = self._buffer.index(0xA0)
                except ValueError:
                    self._buffer.clear()
                    break
                if start:
                    del self._buffer[:start]
                if len(self._buffer) < CYTON_PACKET_BYTES:
                    break
                candidate = bytes(self._buffer[:CYTON_PACKET_BYTES])
                if candidate[-1] & 0xF0 != 0xC0:
                    del self._buffer[0]
                    continue
                del self._buffer[:CYTON_PACKET_BYTES]
                found.append((candidate, wall, monotonic))
        return tuple(found)

    def identity(self) -> Mapping[str, Any]:
        return dict(self._identity)


def _command_display(command: bytes) -> str:
    if command.startswith(b"`") and len(command) == 2:
        return f"marker_write:0x{command[1]:02X}"
    return command.decode("ascii", errors="backslashreplace")


def _case_commands(case: ProbeCase, policy: ProbePolicy) -> tuple[tuple[str, bytes], ...]:
    markers = tuple((f"marker_{index}", b"`" + bytes((value,))) for index, value in enumerate(policy.marker_values))
    if case is ProbeCase.A_MARKER:
        return (("marker_mode", b"/4"), ("start_stream", b"b"), *markers)
    if case is ProbeCase.B_TIMESTAMP_RAW_AUX:
        return (("start_stream", b"b"), ("timestamp_enable", b"<"))
    if case is ProbeCase.C_MARKER_THEN_TIMESTAMP:
        return (("marker_mode", b"/4"), ("start_stream", b"b"), ("timestamp_enable", b"<"), *markers)
    if case is ProbeCase.D_TIMESTAMP_THEN_MARKER:
        return (("timestamp_enable", b"<"), ("marker_mode", b"/4"), ("start_stream", b"b"), *markers)
    if case is ProbeCase.E_MARKER_DURING_TIMESTAMP:
        return (("start_stream", b"b"), ("timestamp_enable", b"<"), *markers)
    if case is ProbeCase.F_REPEATED_TIMESTAMP_SYNC:
        return (
            ("start_stream", b"b"),
            *((f"timestamp_sync_{index}", b"<") for index in range(policy.repeated_sync_count)),
        )
    if case is ProbeCase.G_STREAMING_MODE_TRANSITION:
        return (
            ("start_stream", b"b"),
            ("timestamp_enable", b"<"),
            ("marker_mode", b"/4"),
            *markers,
            ("timestamp_mode_reentry", b"<"),
            ("explicit_resynchronization", b"<"),
        )
    if case is ProbeCase.H_DAISY_PARITY:
        return (("start_stream", b"b"), ("timestamp_enable", b"<"), *markers, ("timestamp_resync", b"<"))
    raise ValueError(f"unsupported probe case {case}")


def run_probe_matrix(
    *,
    adapter: ProbeAdapter,
    output_root: str | Path,
    cases: Iterable[ProbeCase | str] = tuple(ProbeCase),
    policy: ProbePolicy = ProbePolicy(),
    daisy_attached: bool,
    sd_enabled: bool,
    sd_source_by_case: Mapping[str, str | Path] | None = None,
    evidence_origin: str = "real_hardware",
    sleep=time.sleep,
    stop_requested=lambda: False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Execute selected cases with reset/stop cleanup around every case.

    The operator supplies each closed SD source path after the board has stopped.
    Absence of that source remains explicit and prevents an SD-persistence claim.
    """

    selected = tuple(ProbeCase(value) for value in cases)
    if ProbeCase.H_DAISY_PARITY in selected and not daisy_attached:
        raise ValueError("Case H requires a physically attached Daisy")
    root = Path(output_root)
    if root.exists():
        raise FileExistsError("probe output identity already exists")
    root.mkdir(parents=True, exist_ok=False)
    command_log: list[ProbeCommandEvidence] = []
    case_results: dict[str, dict[str, Any]] = {}
    capture_manifests: list[dict[str, Any]] = []
    sd_sources: list[LosslessSDEvidence] = []
    failures: list[str] = []
    command_ordinal = 0
    adapter.open()
    try:
        identity_started_wall = time.time()
        identity_started_mono = time.monotonic()
        query_identity = getattr(adapter, "query_identity", None)
        hardware_identity = dict(query_identity() if callable(query_identity) else adapter.identity())
        if callable(query_identity):
            command_ordinal += 1
            response_hex = hardware_identity.get("firmware_response_hex")
            command_log.append(ProbeCommandEvidence(
                command_ordinal=command_ordinal,
                case_id="IDENTITY",
                command_hex=b"V".hex(),
                command_display="query_firmware:V",
                host_send_time_s=identity_started_wall,
                host_send_monotonic_s=identity_started_mono,
                host_response_time_s=time.time(),
                host_response_monotonic_s=time.monotonic(),
                response_hex=str(response_hex) if response_hex else None,
            ))
        hardware_identity["daisy_attached"] = bool(daisy_attached)
        for case in selected:
            if stop_requested():
                failures.append("operator requested safe stop before the next matrix case")
                break
            case_root = root / f"case_{case.value}"
            capture_id = f"{root.name}-case-{case.value}"
            observed: list[RawPacketEvidence] = []
            marker_values: list[int] = []
            with BoundedPacketCapture(
                case_root,
                capture_id=capture_id,
                daisy_attached=daisy_attached,
                max_packets=policy.max_packets,
                max_raw_bytes=policy.max_raw_bytes,
            ) as capture:
                streaming = False

                def collect_now() -> None:
                    for raw, received_wall, received_mono in adapter.collect_packets(policy.packet_observation_s):
                        observed.append(capture.append(
                            raw,
                            host_serial_receive_time_s=received_wall,
                            host_monotonic_time_s=received_mono,
                            brainflow_metadata={
                                "source": "raw_serial_probe",
                                "serial_port": adapter.serial_port,
                                "brainflow_version": hardware_identity.get("brainflow_version"),
                                "brainflow_package_number": None,
                                "raw_package_counter": raw[1],
                            },
                        ))

                def send(label: str, command: bytes, *, collect_after: bool = False) -> None:
                    nonlocal command_ordinal, streaming
                    if stop_requested() and label not in {"stop_stream", "stop_close_sd"}:
                        raise ProbeStopRequested("operator requested safe stop")
                    command_ordinal += 1
                    wall = time.time()
                    mono = time.monotonic()
                    response = adapter.write(command)
                    command_log.append(ProbeCommandEvidence(
                        command_ordinal=command_ordinal,
                        case_id=case.value,
                        command_hex=command.hex(),
                        command_display=f"{label}:{_command_display(command)}",
                        host_send_time_s=wall,
                        host_send_monotonic_s=mono,
                        response_hex=response.hex() if response else None,
                    ))
                    if command == b"b":
                        streaming = True
                    elif command == b"s":
                        streaming = False
                    if command.startswith(b"`") and len(command) == 2:
                        marker_values.append(command[1])
                    if collect_after:
                        collect_now()

                # Known state is restored before the candidate sequence.
                send("restore_stop_stream", b"s")
                send("restore_timestamp_off", b">")
                send("restore_default_board_mode", b"/0")
                sleep(policy.command_settle_s)
                if sd_enabled:
                    send("start_sd_before_case", policy.sd_command.encode("ascii"))
                try:
                    for label, command in _case_commands(case, policy):
                        send(label, command, collect_after=(streaming or command == b"b"))
                        sleep(policy.command_settle_s)
                    if streaming:
                        collect_now()
                except ProbeStopRequested as exc:
                    failures.append(f"Case {case.value}: {exc}")
                finally:
                    if streaming:
                        send("stop_stream", b"s")
                    read_response = getattr(adapter, "read_response", None)
                    if callable(read_response) and not stop_requested():
                        command_ordinal += 1
                        query_wall = time.time()
                        query_mono = time.monotonic()
                        adapter.write(b"//")
                        response = bytes(read_response(policy.command_settle_s))
                        command_log.append(ProbeCommandEvidence(
                            command_ordinal=command_ordinal,
                            case_id=case.value,
                            command_hex=b"//".hex(),
                            command_display="query_resulting_board_mode://",
                            host_send_time_s=query_wall,
                            host_send_monotonic_s=query_mono,
                            host_response_time_s=time.time(),
                            host_response_monotonic_s=time.monotonic(),
                            response_hex=response.hex(),
                        ))
                    if sd_enabled:
                        send("stop_close_sd", b"j")
            capture_manifest = capture.close()
            capture_manifests.append(capture_manifest)
            sd_evidence = None
            source = (sd_source_by_case or {}).get(case.value)
            if sd_enabled and source is not None:
                sd_evidence = copy_and_verify_sd_evidence(source, case_root / "sd_original" / Path(source).name)
                atomic_write_json(case_root / "sd_lossless_parse.v1.json", sd_evidence.to_dict(), canonical=True)
                sd_sources.append(sd_evidence)
            elif sd_enabled:
                failures.append(f"Case {case.value}: closed original SD source was not supplied")
            result = analyze_probe_case(case, observed, marker_values=marker_values, sd_evidence=sd_evidence)
            special_packets = [packet for packet in observed if packet.parsed.is_timestamp_sync_packet]
            sync_commands = [
                item for item in command_log
                if item.case_id == case.value and "timestamp" in item.command_display and item.command_hex == b"<".hex()
            ]
            result["timestamp_sync_pulse_anchors"] = [
                {
                    "command_ordinal": command.command_ordinal,
                    "host_command_send_time_s": command.host_send_time_s,
                    "host_command_send_monotonic_s": command.host_send_monotonic_s,
                    "first_special_packet_ordinal": packet.packet_ordinal,
                    "first_special_packet_receive_time_s": packet.host_serial_receive_time_s,
                    "first_special_packet_receive_monotonic_s": packet.host_monotonic_time_s,
                    "observed_round_trip_ms": max(
                        0.0,
                        (packet.host_monotonic_time_s - command.host_send_monotonic_s) * 1000.0,
                    ),
                }
                for command, packet in zip(sync_commands, special_packets)
            ]
            result["resulting_board_mode_response_hex"] = next((
                item.response_hex for item in reversed(command_log)
                if item.case_id == case.value and item.command_display.startswith("query_resulting_board_mode")
            ), None)
            # Writable capacity is an observation only when sent marker values
            # appear in a timestamp packet UDF position.
            writable_indices = {
                index
                for packet in observed
                if packet.parsed.is_timestamp_packet
                for index, value in enumerate(packet.parsed.udf_bytes)
                if value in marker_values
            }
            result["writable_udf_byte_count"] = len(writable_indices)
            result["outcome"] = "completed" if observed else "failed"
            case_results[case.value] = result
            atomic_write_json(case_root / "case_result.v1.json", result, canonical=True)
            if stop_requested():
                break
    finally:
        try:
            adapter.write(b"s")
            adapter.write(b"j")
        finally:
            adapter.close()

    record = build_capability_record(
        hardware_identity=hardware_identity,
        case_results=case_results,
        raw_capture_manifests=capture_manifests,
        sd_sources=sd_sources,
        evidence_origin=evidence_origin,
        commands=command_log,
        failure_reasons=failures,
        probe_policy=policy,
    )
    atomic_write_json(root / "capability_candidate.v1.json", record, canonical=True)
    publication = publish_capability_record(record, root=root / "sealed_capability")
    return record, publication


def _counter_diagnostics(packets: Iterable[RawPacketEvidence]) -> dict[str, Any]:
    values = tuple(packets)
    gaps = duplicates = backward = 0
    for left, right in zip(values, values[1:]):
        expected = (left.parsed.sample_counter + 1) % 256
        actual = right.parsed.sample_counter
        if actual == left.parsed.sample_counter:
            duplicates += 1
        elif actual != expected:
            distance = (actual - expected) % 256
            if distance > 127:
                backward += 1
            else:
                gaps += distance + 1
    return {"packet_gaps": gaps, "duplicate_packets": duplicates, "backward_counters": backward}


def analyze_probe_case(
    case_id: ProbeCase | str,
    packets: Iterable[RawPacketEvidence],
    *,
    marker_values: Iterable[int] = (),
    sd_evidence: LosslessSDEvidence | None = None,
) -> dict[str, Any]:
    case = ProbeCase(case_id)
    values = tuple(packets)
    stop_counts = {f"0x{stop:02X}": 0 for stop in range(0xC0, 0xD0)}
    for packet in values:
        stop_counts[f"0x{packet.parsed.stop_byte:02X}"] += 1
    timestamps = tuple(
        int(packet.parsed.board_time_ms_raw)
        for packet in values
        if packet.parsed.board_time_ms_raw is not None
    )
    markers = tuple(int(value) for value in marker_values)
    observed_aux = tuple(packet.parsed.raw_aux_bytes for packet in values)
    marker_observed = {
        f"0x{marker:02X}": sum(aux.count(marker) for aux in observed_aux)
        for marker in sorted(set(markers))
    }
    marker_packet_ordinals = {
        f"0x{marker:02X}": [
            packet.packet_ordinal
            for packet in values
            if marker in packet.parsed.raw_aux_bytes
        ]
        for marker in sorted(set(markers))
    }
    monotonic = all(right >= left for left, right in zip(timestamps, timestamps[1:]))
    timestamp_packet_count = sum(packet.parsed.is_timestamp_packet for packet in values)
    sync_packet_count = sum(packet.parsed.is_timestamp_sync_packet for packet in values)
    udf_width = max((len(packet.parsed.udf_bytes) for packet in values if packet.parsed.is_timestamp_packet), default=0)
    continuity = _counter_diagnostics(values)
    sd_timestamp_values = tuple(
        row.available_values.get(sd_evidence.board_timestamp_column, "")
        for row in (sd_evidence.rows if sd_evidence else ())
        if sd_evidence and sd_evidence.board_timestamp_column
    )
    sd_timestamp = bool(sd_timestamp_values) and all(_parse_counter(value) is not None for value in sd_timestamp_values)
    sd_marker_values = {
        parsed
        for row in (sd_evidence.rows if sd_evidence else ())
        for column in ((sd_evidence.marker_columns + sd_evidence.aux_columns) if sd_evidence else ())
        for parsed in (_parse_counter(row.available_values.get(column, "")),)
        if parsed is not None
    }
    sd_marker = bool(markers) and all(marker in sd_marker_values for marker in markers)
    sd_sync_pulse_count = sum(
        1
        for row in (sd_evidence.rows if sd_evidence else ())
        for key, value in row.available_values.items()
        if key.lower() in {"stop_byte", "packet_stop_byte", "footer"}
        and _parse_counter(value) == int(CytonStopByte.TIMESTAMP_SET_RAW_AUX)
    )
    combined = bool(
        timestamps
        and any(
            packet.parsed.is_timestamp_packet
            and any(marker in packet.parsed.udf_bytes for marker in markers)
            for packet in values
        )
    )
    return {
        "schema_version": "cyton_aux_probe_case_result.v1",
        "case_id": case.value,
        "packet_count": len(values),
        "stop_byte_counts": stop_counts,
        "observed_stop_byte_types": sorted(key for key, count in stop_counts.items() if count),
        "timestamp_packet_count": timestamp_packet_count,
        "timestamp_sync_packet_count": sync_packet_count,
        "board_timestamp_available": bool(timestamps),
        "board_timestamp_monotonic": bool(timestamps) and monotonic,
        "board_timestamp_resolution_ms": min((right - left for left, right in zip(timestamps, timestamps[1:]) if right > left), default=None),
        "udf_byte_count": udf_width,
        "marker_observations": marker_observed,
        "marker_packet_ordinals": marker_packet_ordinals,
        "marker_lifetime_packets": {
            key: len(ordinals) for key, ordinals in marker_packet_ordinals.items()
        },
        "repeated_identical_marker_tested": len(markers) != len(set(markers)),
        "distinct_consecutive_markers_tested": any(left != right for left, right in zip(markers, markers[1:])),
        "marker_reset_observed": bool(markers) and any(
            all(marker not in packet.parsed.raw_aux_bytes for marker in set(markers))
            for packet in values
        ),
        "marker_available": bool(marker_observed) and all(count > 0 for count in marker_observed.values()),
        "combined_marker_timestamp_observed": combined,
        "wireless_timestamp_persistence": bool(timestamps),
        "wireless_marker_persistence": bool(marker_observed) and all(count > 0 for count in marker_observed.values()),
        "sd_timestamp_persistence": sd_timestamp,
        "sd_marker_persistence": sd_marker,
        "sd_timestamp_sync_pulse_count": sd_sync_pulse_count,
        "counter_continuity": continuity,
        "packet_loss_observed": any(continuity.values()),
        "parity_counts": {
            "cyton": sum(packet.parsed.parity_interpretation == "cyton" for packet in values),
            "daisy": sum(packet.parsed.parity_interpretation == "daisy" for packet in values),
        },
        "sd_start_records": [
            list(item) for item in (sd_evidence.metadata_records if sd_evidence else ())
            if item[0].lower().startswith("%start at")
        ],
        "sd_stop_records": [
            list(item) for item in (sd_evidence.metadata_records if sd_evidence else ())
            if item[0].lower().startswith("%stop at")
        ],
    }


def classify_capability(
    case_results: Mapping[str, Mapping[str, Any]], *, evidence_origin: str
) -> CapabilityClassification:
    """Apply the strict priority without inferring missing observations."""

    if evidence_origin != "real_hardware":
        return CapabilityClassification.UNSUPPORTED_OR_AMBIGUOUS
    a = case_results.get("A", {})
    b = case_results.get("B", {})
    combined_cases = tuple(case_results.get(key, {}) for key in ("C", "D", "E"))
    f = case_results.get("F", {})
    g = case_results.get("G", {})
    if (
        b.get("board_timestamp_available")
        and b.get("board_timestamp_monotonic")
        and b.get("sd_timestamp_persistence")
        and combined_cases
        and all(item.get("combined_marker_timestamp_observed") for item in combined_cases)
        and all(item.get("wireless_marker_persistence") and item.get("sd_marker_persistence") for item in combined_cases)
        and all(not item.get("packet_loss_observed") for item in combined_cases)
        and min((int(item.get("udf_byte_count") or 0) for item in combined_cases), default=0) >= 1
    ):
        return CapabilityClassification.CONTINUOUS_TIMESTAMP_WITH_SEMANTIC_UDF
    if (
        b.get("board_timestamp_available")
        and b.get("board_timestamp_monotonic")
        and b.get("sd_timestamp_persistence")
        and int(f.get("timestamp_sync_packet_count") or 0) >= 3
        and int(f.get("sd_timestamp_sync_pulse_count") or 0) >= 3
    ):
        return CapabilityClassification.CONTINUOUS_TIMESTAMP_WITH_SYNC_PULSE_ONLY
    if (
        g.get("board_timestamp_available")
        and g.get("board_timestamp_monotonic")
        and g.get("wireless_marker_persistence")
        and g.get("sd_marker_persistence")
        and not g.get("packet_loss_observed")
    ):
        return CapabilityClassification.TIMESTAMP_MARKER_MODE_INTERLEAVE_SUPPORTED
    if (
        a.get("wireless_marker_persistence")
        and a.get("sd_marker_persistence")
        and not b.get("board_timestamp_available")
    ):
        return CapabilityClassification.SEMANTIC_MARKER_ONLY
    return CapabilityClassification.UNSUPPORTED_OR_AMBIGUOUS


def build_capability_record(
    *,
    hardware_identity: Mapping[str, Any],
    case_results: Mapping[str, Mapping[str, Any]],
    raw_capture_manifests: Iterable[Mapping[str, Any]],
    sd_sources: Iterable[LosslessSDEvidence] = (),
    evidence_origin: str,
    commands: Iterable[ProbeCommandEvidence] = (),
    failure_reasons: Iterable[str] = (),
    probe_policy: ProbePolicy = ProbePolicy(),
) -> dict[str, Any]:
    results = {str(key): dict(value) for key, value in case_results.items()}
    classification = classify_capability(results, evidence_origin=evidence_origin)
    all_stops = sorted({stop for result in results.values() for stop in result.get("observed_stop_byte_types", ())})
    udf_counts = [int(result.get("udf_byte_count") or 0) for result in results.values()]
    marker_available = any(result.get("marker_available") for result in results.values())
    timestamp_available = any(result.get("board_timestamp_available") for result in results.values())
    combined = any(result.get("combined_marker_timestamp_observed") for result in results.values())
    return {
        "schema_version": CAPABILITY_SCHEMA,
        "purpose": "TECHNICAL_VALIDATION",
        "qc_only": True,
        "scientific_output_generated": False,
        "main_experiment_eligible": False,
        "production_slot_consumed": False,
        "evidence_origin": str(evidence_origin),
        "probe_policy": asdict(probe_policy),
        "board_hardware_identity": dict(hardware_identity),
        "daisy_presence": bool(hardware_identity.get("daisy_attached")),
        "cyton_firmware_version": hardware_identity.get("cyton_firmware_version"),
        "dongle_identity_version": hardware_identity.get("dongle_identity_version"),
        "brainflow_version": hardware_identity.get("brainflow_version"),
        "serial_port_identity": hardware_identity.get("serial_port"),
        "command_sequences": [asdict(item) for item in commands],
        "raw_capture_digests": [dict(item) for item in raw_capture_manifests],
        "sd_source_digests": [item.source_sha256 for item in sd_sources],
        "sd_evidence_summaries": [
            {
                "source_name": item.source_name,
                "byte_size": item.byte_size,
                "row_count": len(item.rows),
                "columns": list(item.columns),
                "metadata_records": [list(value) for value in item.metadata_records],
                "write_performance_record_count": len(item.write_performance_records),
                "board_timestamp_column": item.board_timestamp_column,
                "marker_columns": list(item.marker_columns),
                "aux_columns": list(item.aux_columns),
            }
            for item in sd_sources
        ],
        "observed_stop_byte_types": all_stops,
        "timestamp_availability": timestamp_available,
        "timestamp_resolution_ms": min((result.get("board_timestamp_resolution_ms") for result in results.values() if result.get("board_timestamp_resolution_ms") is not None), default=None),
        "timestamp_monotonicity": all(result.get("board_timestamp_monotonic") for result in results.values() if result.get("board_timestamp_available")) if timestamp_available else False,
        "timestamp_wrap_policy": "unsigned_32bit_ms_wrap_requires_unwrapping",
        "udf_byte_count": max(udf_counts, default=0),
        "writable_udf_byte_count": max((int(result.get("writable_udf_byte_count") or 0) for result in results.values()), default=0),
        "marker_availability": marker_available,
        "marker_persistence_wireless": any(result.get("wireless_marker_persistence") for result in results.values()),
        "marker_persistence_sd": any(result.get("sd_marker_persistence") for result in results.values()),
        "timestamp_persistence_wireless": any(result.get("wireless_timestamp_persistence") for result in results.values()),
        "timestamp_persistence_sd": any(result.get("sd_timestamp_persistence") for result in results.values()),
        "combined_marker_timestamp_support": combined,
        "mode_transition_continuity": results.get("G", {}).get("counter_continuity"),
        "packet_loss_evidence": {key: value.get("counter_continuity") for key, value in results.items()},
        "sample_counter_evidence": {key: value.get("counter_continuity") for key, value in results.items()},
        "cyton_daisy_parity_evidence": results.get("H", {}).get("parity_counts"),
        "case_results": results,
        "capability_classification": classification.value,
        "failure_reasons": list(failure_reasons),
        "hardware_approval_allowed": evidence_origin == "real_hardware",
        "production_promotion_allowed": False,
        "marking": QC_MARKING,
    }


def publish_capability_record(record: Mapping[str, Any], *, root: str | Path) -> dict[str, Any]:
    payload = dict(record)
    if payload.get("schema_version") != CAPABILITY_SCHEMA or payload.get("qc_only") is not True:
        raise ValueError("a complete QC-only cyton capability record is required")
    identity = {
        "schema_version": "cyton_aux_capability_identity.v1",
        "record_digest": canonical_json_sha256(payload),
        "hardware_identity": payload.get("board_hardware_identity"),
        "probe_policy_id": payload.get("probe_policy", {}).get("policy_id"),
    }
    publication_id = canonical_json_sha256(identity)
    destination = Path(root) / publication_id.split(":", 1)[1]
    record_path = destination / "cyton_aux_clock_marker_capability.v1.json"
    manifest_path = destination / "capability_manifest.v1.json"
    if destination.exists():
        try:
            names = (
                "cyton_aux_clock_marker_capability.v1.json",
                "capability_manifest.v1.json",
                "qc_report.txt",
            )
            contents = {name: (destination / name).read_bytes() for name in names}
            existing = json.loads(contents[names[0]].decode("utf-8"))
            manifest = json.loads(contents[names[1]].decode("utf-8"))
            inventory = json.loads((destination / "artifact_inventory.v1.json").read_text(encoding="utf-8"))
            seal = json.loads((destination / "capability_seal.v1.json").read_text(encoding="utf-8"))
            expected_artifacts = [
                {
                    "relative_path": name,
                    "byte_size": len(contents[name]),
                    "sha256": "sha256:" + hashlib.sha256(contents[name]).hexdigest(),
                }
                for name in names
            ]
            seal_without_digest = {key: value for key, value in seal.items() if key != "seal_digest"}
            if (
                canonical_json_sha256(existing) != identity["record_digest"]
                or manifest.get("publication_id") != publication_id
                or manifest.get("identity") != identity
                or manifest.get("qc_only") is not True
                or manifest.get("scientific_output_generated") is not False
                or inventory.get("publication_id") != publication_id
                or inventory.get("artifacts") != expected_artifacts
                or seal.get("publication_id") != publication_id
                or seal.get("inventory_digest") != canonical_json_sha256(inventory)
                or seal.get("scientific_validity") != "operational_qc_only"
                or seal.get("seal_digest") != canonical_json_sha256(seal_without_digest)
                or QC_MARKING.encode("utf-8") not in contents["qc_report.txt"]
            ):
                raise ValueError("capability identity, inventory, or seal is inconsistent")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError("existing capability publication failed verification") from exc
        return {**manifest, "seal_digest": seal["seal_digest"], "path": str(destination), "outcome": "reused_verified"}
    created_at = time.time()
    manifest = {
        "schema_version": "cyton_aux_capability_manifest.v1",
        "publication_id": publication_id,
        "identity": identity,
        "purpose": "TECHNICAL_VALIDATION",
        "qc_only": True,
        "scientific_output_generated": False,
        "main_experiment_eligible": False,
        "created_at_unix_s": created_at,
    }
    report = (QC_MARKING + "\n\n" + json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    atomic_write_json(record_path, payload, canonical=True)
    atomic_write_json(manifest_path, manifest, canonical=True)
    atomic_write_bytes(destination / "qc_report.txt", report)
    artifacts = []
    for path in (record_path, manifest_path, destination / "qc_report.txt"):
        content = path.read_bytes()
        artifacts.append({"relative_path": path.name, "byte_size": len(content), "sha256": "sha256:" + hashlib.sha256(content).hexdigest()})
    inventory = {"schema_version": "cyton_aux_capability_inventory.v1", "publication_id": publication_id, "artifacts": artifacts}
    seal = {
        "schema_version": "cyton_aux_capability_seal.v1",
        "publication_id": publication_id,
        "inventory_digest": canonical_json_sha256(inventory),
        "scientific_validity": "operational_qc_only",
    }
    seal["seal_digest"] = canonical_json_sha256(seal)
    atomic_write_json(destination / "artifact_inventory.v1.json", inventory, canonical=True)
    atomic_write_json(destination / "capability_seal.v1.json", seal, canonical=True)
    return {**manifest, "seal_digest": seal["seal_digest"], "path": str(destination), "outcome": "newly_created"}


@dataclass
class CytonAuxProbeService:
    root: Path
    _status: dict[str, Any] = field(default_factory=dict)
    _stop_event: threading.Event = field(default_factory=threading.Event)
    _task: Any = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self._status = self.initial_status()

    @staticmethod
    def initial_status() -> dict[str, Any]:
        return {
            "schema_version": "cyton_aux_probe_status.v1",
            "purpose": "TECHNICAL_VALIDATION",
            "qc_only": True,
            "status": "not_applicable",
            "current_case": None,
            "device_identity": None,
            "firmware": None,
            "daisy_attached": None,
            "sd_enabled": False,
            "current_board_mode": "unknown",
            "timestamp_state": "unknown",
            "live_stop_byte_counts": {f"0x{value:02X}": 0 for value in range(0xC0, 0xD0)},
            "raw_aux_bytes": None,
            "parsed_board_time_ms": None,
            "marker_values": [],
            "packet_gaps": 0,
            "case_outcomes": {},
            "capability_classification": CapabilityClassification.UNSUPPORTED_OR_AMBIGUOUS.value,
            "scientific_fields": [],
            "production_promotion_allowed": False,
            "failure_reasons": ["no sealed real-hardware capability record loaded"],
        }

    def status(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._status))

    def mark_blocked(self, reason: str) -> dict[str, Any]:
        self._status = {**self.initial_status(), "status": "blocked", "failure_reasons": [str(reason)]}
        return self.status()

    def begin(self, *, case_id: str, serial_port: str, daisy_attached: bool, sd_enabled: bool) -> dict[str, Any]:
        if self._status.get("status") in {"queued", "running", "stopping"}:
            raise RuntimeError("a Cyton AUX probe is already active")
        self._stop_event.clear()
        self._status = {
            **self.initial_status(),
            "status": "queued",
            "current_case": case_id,
            "device_identity": serial_port,
            "daisy_attached": bool(daisy_attached),
            "sd_enabled": bool(sd_enabled),
            "failure_reasons": [],
        }
        return self.status()

    def running(self) -> None:
        self._status["status"] = "running"

    def request_stop(self) -> dict[str, Any]:
        if self._status.get("status") not in {"queued", "running"}:
            return self.status()
        self._stop_event.set()
        self._status["status"] = "stopping"
        return self.status()

    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def complete(self, record: Mapping[str, Any], publication: Mapping[str, Any]) -> dict[str, Any]:
        results = dict(record.get("case_results") or {})
        latest = next(reversed(results.values()), {}) if results else {}
        continuity = latest.get("counter_continuity") or {}
        self._status.update({
            "status": "completed",
            "current_case": None,
            "firmware": record.get("cyton_firmware_version"),
            "current_board_mode": "observed_in_case_evidence",
            "timestamp_state": "available" if record.get("timestamp_availability") else "unavailable_or_unproven",
            "live_stop_byte_counts": latest.get("stop_byte_counts") or self._status["live_stop_byte_counts"],
            "raw_aux_bytes": None,
            "parsed_board_time_ms": None,
            "marker_values": latest.get("marker_observations") or {},
            "packet_gaps": int(continuity.get("packet_gaps") or 0),
            "case_outcomes": results,
            "capability_classification": record.get("capability_classification"),
            "failure_reasons": list(record.get("failure_reasons") or ()),
            "publication": dict(publication),
            "capability_record": dict(record),
        })
        return self.status()

    def fail(self, reason: str) -> dict[str, Any]:
        self._status["status"] = "failed"
        self._status.setdefault("failure_reasons", []).append(str(reason))
        return self.status()


__all__ = [
    "BoundedPacketCapture",
    "CAPABILITY_SCHEMA",
    "CapabilityClassification",
    "CaptureLimitReached",
    "CytonAuxProbeService",
    "LosslessSDEvidence",
    "LosslessSDRow",
    "ProbeCase",
    "ProbeCommandEvidence",
    "ProbePolicy",
    "ProbeStopRequested",
    "StockCytonSerialProbeAdapter",
    "analyze_probe_case",
    "build_capability_record",
    "classify_capability",
    "copy_and_verify_sd_evidence",
    "parse_lossless_sd_evidence",
    "publish_capability_record",
    "run_probe_matrix",
]
