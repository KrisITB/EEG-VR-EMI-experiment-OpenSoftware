from __future__ import annotations

import logging
import multiprocessing
from pathlib import Path

from eeg.custom_logging import ProcessSafeRotatingFileHandler


def _record(sequence: int) -> logging.LogRecord:
    return logging.LogRecord(
        name="test.process-safe-rotation",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="diagnostic %03d %s",
        args=(sequence, "x" * 48),
        exc_info=None,
    )


def _concurrent_writer(log_path_value: str, writer_id: int) -> None:
    handler = ProcessSafeRotatingFileHandler(
        log_path_value,
        maxBytes=512,
        backupCount=20,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    try:
        for sequence in range(20):
            record = _record(sequence)
            record.msg = "writer=%d diagnostic=%03d %s"
            record.args = (writer_id, sequence, "y" * 32)
            handler.emit(record)
    finally:
        handler.close()


def test_rotating_handlers_release_shared_windows_file_between_records(tmp_path) -> None:
    log_path = tmp_path / "diagnostics.log"
    formatter = logging.Formatter("%(levelname)s %(name)s %(message)s")
    handlers = [
        ProcessSafeRotatingFileHandler(
            log_path,
            maxBytes=256,
            backupCount=2,
            encoding="utf-8",
        )
        for _ in range(2)
    ]
    for handler in handlers:
        handler.setFormatter(formatter)

    try:
        for sequence in range(24):
            handlers[sequence % 2].emit(_record(sequence))

        assert log_path.is_file()
        assert (tmp_path / "diagnostics.log.1").is_file()
        assert all(handler.stream is None for handler in handlers)
        combined = "".join(
            path.read_text(encoding="utf-8")
            for path in sorted(tmp_path.glob("diagnostics.log*"))
            if not path.name.endswith(".lock")
        )
        assert "test.process-safe-rotation" in combined
    finally:
        for handler in handlers:
            handler.close()


def test_two_spawned_processes_rotate_one_log_without_windows_rename_collision(tmp_path) -> None:
    log_path = tmp_path / "shared-diagnostics.log"
    context = multiprocessing.get_context("spawn")
    writers = [
        context.Process(target=_concurrent_writer, args=(str(log_path), writer_id))
        for writer_id in range(2)
    ]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=20)
        if writer.is_alive():
            writer.terminate()
            writer.join(timeout=5)
        assert writer.exitcode == 0

    combined = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(Path(tmp_path).glob("shared-diagnostics.log*"))
        if not path.name.endswith(".lock")
    )
    assert "writer=0" in combined
    assert "writer=1" in combined
