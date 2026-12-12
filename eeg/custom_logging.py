import logging
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterator

# Where rotated-out log files are archived.  CLAUDE.md section 2 rule 6 says
# experiment data and logs are archived, never deleted, and section 8 names
# ``~/archive/`` as the established archive location.  A dedicated ``logs``
# subdirectory keeps rotated logs from mixing with other archives.
LOG_ARCHIVE_DIR_ENV = "EEGVR_LOG_ARCHIVE_DIR"

# Name of the small plain-text audit trail written beside the logs whenever a
# file is archived out of, or deliberately kept in, the log directory.  It is
# written with a direct file write rather than through the logging module,
# because emitting a log record from inside a rotating handler would re-enter
# that same handler and deadlock on its own cross-process lock.
ROTATION_EVENT_FILENAME = "log_rotation_events.log"

# Third-party rendering libraries whose DEBUG output is pure volume.  Measured
# on this repository's ``logs/diagnostics.log``: 145,586 of 145,586 lines came
# from ``svglib.svglib`` alone, with zero lines from the experiment.  Because
# rotation evicts by volume, that chatter is what would destroy the record of a
# real Run.  Their level is raised to INFO, so genuine warnings and errors from
# the same libraries still reach every log file; nothing the experiment emits is
# affected.
NOISY_THIRD_PARTY_DEBUG_LOGGERS: tuple[str, ...] = (
    "svglib",
    "matplotlib.font_manager",
    "matplotlib.backends.backend_pdf",
    "PIL.PngImagePlugin",
)

# Set this to 1/true/yes to restore full DEBUG output from the libraries above
# for a deliberate PDF-rendering debugging session.
VERBOSE_THIRD_PARTY_ENV = "EEGVR_LOG_VERBOSE_THIRD_PARTY"


def default_log_archive_dir() -> Path:
    """Return the directory rotated log files are archived into."""

    configured = os.getenv(LOG_ARCHIVE_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path.home() / "archive" / "logs"


def _candidate_names(original_name: str) -> Iterator[str]:
    """Yield collision-free archive names for one source file.

    The first candidate is ``<original name>.<UTC timestamp>.p<pid>``.  The
    original name is kept verbatim so an archived file stays findable by the
    name it had; the timestamp orders it; the process id keeps two processes
    rotating in the same second apart; the trailing ``-1``, ``-2`` counter
    keeps repeated rotations inside one second apart.
    """

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    stem = f"{original_name}.{stamp}.p{os.getpid()}"
    yield stem
    for suffix in range(1, 100_000):
        yield f"{stem}-{suffix}"


def _claim_and_fill(
    source: Path,
    destination_dir: Path,
    *,
    keep_source: bool,
    name_hint: str | None = None,
) -> Path:
    """Place ``source`` in ``destination_dir`` under a name nothing else holds.

    Two properties matter and both are enforced:

    * **Nothing is overwritten.**  Every destination name is claimed with a hard
      link, which is atomic and refuses to clobber an existing file.
    * **A destination name never exists half-written.**  A truncated archive is
      worse than a missing one, because it looks complete.  When the bytes have
      to be copied, they are copied into a temporary file first and the final
      name is only created once that copy is complete and flushed to disk.

    The source is unlinked last, so an interruption at any point leaves the
    source intact rather than losing it.
    """

    name = name_hint or source.name
    destination = None
    if not keep_source:
        # Same filesystem: the move is a link plus an unlink and no bytes are
        # copied, so there is no window in which anything is half-written.
        destination = _link_into_place(source, destination_dir, name)
    if destination is None:
        destination = _copy_into_place(source, destination_dir, name)
    if not keep_source:
        os.unlink(source)
    return destination


def _link_into_place(
    source: Path, destination_dir: Path, name: str
) -> Path | None:
    """Hard-link ``source`` into the destination under a free name.

    Returns ``None`` when this filesystem cannot do it — a different device, or
    no hard-link support — leaving the caller to copy instead.
    """

    for candidate in _candidate_names(name):
        destination = destination_dir / candidate
        try:
            os.link(source, destination)
        except FileExistsError:
            continue
        except OSError:
            return None
        return destination
    raise OSError(f"no free archive name available for {name}")


def _copy_into_place(source: Path, destination_dir: Path, name: str) -> Path:
    """Copy ``source`` into the destination directory, completely or not at all.

    The bytes go to a hidden temporary file in the destination directory, which
    is flushed to disk before the final name is created.  If the copy fails
    part-way — a full disk is the realistic case — the temporary file is removed
    and nothing appears under a final name, so a truncated file can never be
    mistaken for a complete archived log.
    """

    handle, temporary_name = tempfile.mkstemp(
        dir=destination_dir, prefix=".incoming-", suffix=".partial"
    )
    temporary = Path(temporary_name)
    try:
        with open(handle, "wb", closefd=True) as sink:
            with open(source, "rb") as origin:
                shutil.copyfileobj(origin, sink)
            sink.flush()
            os.fsync(sink.fileno())
        return _publish_completed_copy(temporary, destination_dir, name)
    finally:
        # On success the final name is a second link to these bytes and this
        # one is redundant; on failure it is a partial file that must not
        # survive.  Either way it goes.
        try:
            temporary.unlink()
        except OSError:
            pass


def _publish_completed_copy(
    temporary: Path, destination_dir: Path, name: str
) -> Path:
    """Give a fully written temporary file its archive name, without clobbering."""

    for candidate in _candidate_names(name):
        destination = destination_dir / candidate
        try:
            os.link(temporary, destination)
        except FileExistsError:
            continue
        except OSError:
            # This filesystem has no hard links at all.
            break
        return destination
    else:
        raise OSError(f"no free archive name available for {name}")

    # Fallback for a filesystem without hard links: claim the final name
    # exclusively, then rename the completed temporary over our own empty
    # reservation.  The name can be seen empty or complete, never half-written.
    for candidate in _candidate_names(name):
        destination = destination_dir / candidate
        try:
            os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            continue
        os.replace(temporary, destination)
        return destination
    raise OSError(f"no free archive name available for {name}")


def archive_log_file(
    source,
    archive_dir=None,
    *,
    keep_source: bool = False,
) -> Path:
    """Archive one log file and return where it was put.

    With ``keep_source`` the live file is left in place and a point-in-time
    copy is archived; otherwise the file is moved.  Raises on failure — callers
    are expected to fall back to keeping the file rather than deleting it.
    """

    source_path = Path(source)
    if not source_path.is_file():
        raise FileNotFoundError(f"no such log file to archive: {source_path}")
    destination_dir = (
        Path(archive_dir).expanduser()
        if archive_dir is not None
        else default_log_archive_dir()
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    return _claim_and_fill(source_path, destination_dir, keep_source=keep_source)


@contextmanager
def _exclusive_file_lock(path: str):
    """Hold a small cross-process lock beside one rotating log file."""

    lock_path = f"{path}.lock"
    lock_handle = open(lock_path, "a+b")
    try:
        lock_handle.seek(0, os.SEEK_END)
        if lock_handle.tell() == 0:
            lock_handle.write(b"\0")
            lock_handle.flush()
        lock_handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(lock_handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_handle.seek(0)
                msvcrt.locking(lock_handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
    finally:
        lock_handle.close()


class ProcessSafeRotatingFileHandler(RotatingFileHandler):
    """Rotate safely while Uvicorn reload generations briefly overlap.

    Windows cannot rename a log that another process keeps open.  This handler
    serializes each emission across processes and closes the data file before
    releasing the lock, so no idle reload generation retains a conflicting
    handle.  The tiny adjacent ``.lock`` file is intentionally persistent.

    It also refuses to delete a log.  The stock ``RotatingFileHandler`` unlinks
    the oldest backup on every rollover, which CLAUDE.md section 2 rule 6
    forbids: logs are archived, never deleted.  This handler archives that file
    out of the log directory first, and if it cannot, keeps it rather than
    losing it.
    """

    def __init__(self, filename, *args, archive_dir=None, **kwargs):
        kwargs["delay"] = True
        self.archive_dir = archive_dir
        self._reported_rotation_events: set[tuple[str, str, str]] = set()
        super().__init__(filename, *args, **kwargs)

    # -- retention ------------------------------------------------------

    def doRollover(self) -> None:
        """Roll over, having first rescued the file the base class would delete.

        ``RotatingFileHandler.doRollover`` unlinks ``<log>.<backupCount>``
        before shifting the series up.  Moving that file out of the way first
        means the base class finds nothing to delete.  If it cannot be rescued
        at all, the rollover is skipped: an over-large log is recoverable, a
        deleted one is not.
        """

        if self.backupCount > 0:
            oldest = self.rotation_filename(
                f"{self.baseFilename}.{self.backupCount}"
            )
            if os.path.exists(oldest) and not self._retain_instead_of_deleting(oldest):
                return
        super().doRollover()

    def _retain_instead_of_deleting(self, path: str) -> bool:
        """Archive ``path``, or keep it in place.  Never delete it.

        Returns ``True`` when the file is safely out of the rotation series and
        the rollover may proceed, ``False`` when it could not be rescued and the
        rollover must be abandoned.
        """

        try:
            destination = archive_log_file(path, self.archive_dir)
        except Exception as archive_error:
            reason = f"{type(archive_error).__name__}: {archive_error}"
            try:
                parked = self._park_beside_the_log(path)
            except Exception as park_error:
                self._record_rotation_event(
                    "archive-and-retention-failed",
                    path,
                    reason,
                    f"could not archive ({reason}) and could not keep it aside "
                    f"({type(park_error).__name__}: {park_error}); rotation "
                    f"skipped, nothing deleted",
                )
                return False
            self._record_rotation_event(
                "archive-failed",
                path,
                reason,
                f"could not archive ({reason}); kept as {parked} in the log "
                f"directory, nothing deleted",
            )
            return True
        self._record_rotation_event(
            "archived",
            path,
            "",
            f"archived to {destination}",
            deduplicate=False,
        )
        return True

    def _park_beside_the_log(self, path: str) -> str:
        """Keep a log that could not be archived, out of the rotation series.

        The ``.retained.`` infix means the name no longer matches
        ``<log>.<number>``, so no later rollover will consider it again.
        """

        source = Path(path)
        return str(
            _claim_and_fill(
                source,
                source.parent,
                keep_source=False,
                name_hint=f"{source.name}.retained",
            )
        )

    def _record_rotation_event(
        self,
        kind: str,
        path: str,
        reason: str,
        message: str,
        *,
        deduplicate: bool = True,
    ) -> None:
        """Append one line to the rotation audit trail beside the logs.

        Deliberately not routed through the logging module: emitting a record
        from inside a handler's own rollover would re-enter this handler and
        block on the cross-process lock it already holds.

        **Every successful archiving gets its own line** — the audit trail's
        whole job is to say where each file went, so one line per archived file
        is the point.  Only *failures* are deduplicated, and only against an
        identical earlier failure, so that a persistent fault (an unreachable
        archive volume retried on every emit) cannot itself fill the disk.

        Any problem here is swallowed — archiving must never stop the
        application or a Run.
        """

        if deduplicate:
            key = (kind, path, reason)
            if key in self._reported_rotation_events:
                return
            self._reported_rotation_events.add(key)
        line = (
            f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}Z  "
            f"{kind}  {path}  {message}\n"
        )
        try:
            sys.stderr.write(f"log rotation: {line}")
        except Exception:
            pass
        try:
            events_path = os.path.join(
                os.path.dirname(self.baseFilename) or ".", ROTATION_EVENT_FILENAME
            )
            with open(events_path, "a", encoding="utf-8") as events:
                events.write(line)
        except Exception:
            pass

    # -- process safety -------------------------------------------------

    def _close_stream(self) -> None:
        if self.stream is None:
            return
        try:
            self.stream.flush()
        finally:
            self.stream.close()
            self.stream = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with _exclusive_file_lock(self.baseFilename):
                self._close_stream()
                try:
                    super().emit(record)
                finally:
                    self._close_stream()
        except Exception:
            self.handleError(record)

class ColorizedFormatter(logging.Formatter):
    """
    Custom formatter that injects ANSI escape codes for critical and warning levels.
    """
    # ANSI color codes
    RED_BOLD = "\033[91;1m"
    ORANGE = "\033[93m"
    RESET = "\033[0m"

    def format(self, record):
        # We don't want to modify the original record permanently
        original_msg = record.msg
        original_args = record.args
        
        # Format the message first so %s format specifiers are resolved
        msg = record.getMessage()
        
        if record.levelno >= logging.ERROR:
            # Big capital letters and RED for errors/critical
            msg = f"{self.RED_BOLD}{msg.upper()}{self.RESET}"
        elif record.levelno == logging.WARNING:
            # Orange for warnings
            msg = f"{self.ORANGE}{msg}{self.RESET}"
            
        # Replace the msg and clear args so super.format doesn't try to format it again
        record.msg = msg
        record.args = None
        
        formatted_message = super().format(record)
        
        # Restore original message and args
        record.msg = original_msg
        record.args = original_args
        
        return formatted_message

def _quieten_third_party_debug_chatter() -> tuple[str, ...]:
    """Cap the named third-party rendering loggers at INFO, reversibly.

    Surgical by design: each logger is named explicitly and only its own DEBUG
    output stops.  The root logger stays at DEBUG, so everything the experiment
    emits is unaffected, and WARNING and ERROR records from these same libraries
    still reach every log file.

    This function is called every time :func:`setup_logging` runs, which can be
    more than once in a single process (e.g. ``main.py`` calls it unconditionally
    at import time, and a later debugging session or test may call
    :func:`setup_logging` again with the verbose env var set). It must therefore
    be idempotent in both directions: it is not a one-shot latch that quiets the
    loggers once and then leaves that level stuck. When verbose mode is
    requested it actively restores each logger to ``NOTSET`` so it goes back to
    inheriting its effective level (DEBUG, from the root logger) instead of
    silently keeping whatever level an earlier, non-verbose call left behind.
    """

    if str(os.getenv(VERBOSE_THIRD_PARTY_ENV, "")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        for name in NOISY_THIRD_PARTY_DEBUG_LOGGERS:
            logging.getLogger(name).setLevel(logging.NOTSET)
        return ()
    for name in NOISY_THIRD_PARTY_DEBUG_LOGGERS:
        logging.getLogger(name).setLevel(logging.INFO)
    return NOISY_THIRD_PARTY_DEBUG_LOGGERS


def setup_logging(log_level="INFO", log_dir="logs", archive_dir=None):
    """
    Configure global logging with a colored console output and uncolored rotating file output.

    Rotated-out files are archived rather than deleted; ``archive_dir`` overrides
    where, defaulting to the location :func:`default_log_archive_dir` reports.
    """
    # Create logs directory if it doesn't exist
    if not os.path.exists(log_dir):
        os.makedirs(log_dir)

    root_logger = logging.getLogger()
    
    # Remove any existing handlers
    if root_logger.hasHandlers():
        root_logger.handlers.clear()
        
    console_level = getattr(logging, str(log_level).upper(), logging.INFO)
    # Keep concise milestones on the terminal while retaining DEBUG-level
    # diagnostics in a separate file for operational investigations.
    root_logger.setLevel(logging.DEBUG)

    # Formatting rules
    # We define two formatters: one for the console (colored), one for the file (clean text)
    console_format_str = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"
    file_format_str = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"
    
    console_formatter = ColorizedFormatter(console_format_str)
    file_formatter = logging.Formatter(file_format_str)

    # 1. Console Stream Handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(console_formatter)
    console_handler.setLevel(console_level)
    root_logger.addHandler(console_handler)

    # 2. File Rotating Handler
    # 5 backups of 5MB each
    log_file = os.path.join(log_dir, "app.log")
    file_handler = ProcessSafeRotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
        archive_dir=archive_dir,
    )
    file_handler.setFormatter(file_formatter)
    file_handler.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)

    diagnostics_file = os.path.join(log_dir, "diagnostics.log")
    diagnostics_handler = ProcessSafeRotatingFileHandler(
        diagnostics_file,
        maxBytes=20 * 1024 * 1024,
        backupCount=10,
        encoding="utf-8",
        archive_dir=archive_dir,
    )
    diagnostics_handler.setFormatter(file_formatter)
    diagnostics_handler.setLevel(logging.DEBUG)
    root_logger.addHandler(diagnostics_handler)

    error_file = os.path.join(log_dir, "errors.log")
    error_handler = ProcessSafeRotatingFileHandler(
        error_file,
        maxBytes=10 * 1024 * 1024,
        backupCount=10,
        encoding="utf-8",
        archive_dir=archive_dir,
    )
    error_handler.setFormatter(file_formatter)
    error_handler.setLevel(logging.ERROR)
    root_logger.addHandler(error_handler)

    silenced = _quieten_third_party_debug_chatter()

    logging.getLogger(__name__).info(
        "Third-party rendering libraries capped at INFO: %s",
        ", ".join(silenced) if silenced else "none (verbose mode requested)",
    )
    logging.getLogger(__name__).info(
        "Logging active: console=%s app=%s diagnostics=%s errors=%s",
        logging.getLevelName(console_level),
        log_file,
        diagnostics_file,
        error_file,
    )
