"""Canonical atomic file writes and exclusive creation with Windows retry."""

from __future__ import annotations

from collections.abc import Callable
import errno
import logging
import os
from pathlib import Path
import stat
import tempfile
import time

_log = logging.getLogger(__name__)

# Win32 transient sharing/access/lock violations during replace/link:
#   5  = ERROR_ACCESS_DENIED
#   32 = ERROR_SHARING_VIOLATION
#   33 = ERROR_LOCK_VIOLATION
_WINDOWS_TRANSIENT_WINERRORS: frozenset[int] = frozenset({5, 32, 33})

_HARDLINK_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EXDEV", "ENOTSUP", "EOPNOTSUPP", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)

_DEFAULT_RETRY_ATTEMPTS = 8
_DEFAULT_RETRY_BASE_DELAY = 0.01
_DEFAULT_RETRY_MAX_DELAY = 0.2

PathReplaceFn = Callable[[str | os.PathLike[str], str | os.PathLike[str]], None]


def _is_windows_retryable_error(error: OSError) -> bool:
    """Return True only for Win32 transient sharing/access/lock contention."""
    return getattr(error, "winerror", None) in _WINDOWS_TRANSIENT_WINERRORS


def _is_hardlink_unsupported(error: OSError) -> bool:
    """Return True when the filesystem does not support hard links."""
    if getattr(error, "winerror", None) in (1, 50):
        return True
    return error.errno in _HARDLINK_UNSUPPORTED_ERRNOS


def _is_existing_directory(path: str | os.PathLike[str]) -> bool:
    """Return True when ``path`` already exists as a real directory."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _cleanup_temp_file(temp_path: str) -> None:
    """Remove a temporary staging file without masking primary errors."""
    try:
        os.unlink(temp_path)
    except FileNotFoundError:
        return
    except OSError as error:
        _log.debug(
            "temporary file cleanup failed (%s)",
            type(error).__name__,
            exc_info=True,
        )


def _write_temp_file(
    directory: Path,
    target_name: str,
    payload: bytes,
    *,
    mkdir_parents: bool = True,
) -> str:
    """Create an exclusive same-directory temp file, write payload, flush, and fsync."""
    if mkdir_parents:
        directory.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        dir=str(directory),
        prefix=f".{target_name}.tmp-",
        suffix=".tmp",
    )
    closed = False
    try:
        with os.fdopen(fd, "wb") as handle:
            closed = True
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return temp_name
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError as close_error:
                _log.debug(
                    "temporary file descriptor close failed (%s)",
                    type(close_error).__name__,
                    exc_info=True,
                )
        _cleanup_temp_file(temp_name)
        raise


def replace_with_windows_retry(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    max_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = _DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = _DEFAULT_RETRY_MAX_DELAY,
    replace_fn: PathReplaceFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying WinError {5, 32, 33} boundedly."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    op = os.replace if replace_fn is None else replace_fn
    for attempt in range(max_attempts):
        try:
            op(src, dst)
            return
        except OSError as error:
            if not _is_windows_retryable_error(error) or attempt + 1 >= max_attempts:
                raise
            if getattr(error, "winerror", None) == 5 and _is_existing_directory(dst):
                raise
            delay = min(max_delay, base_delay * (2**attempt))
            sleep_fn(delay)


def _link_with_windows_retry(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    max_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = _DEFAULT_RETRY_BASE_DELAY,
    max_delay: float = _DEFAULT_RETRY_MAX_DELAY,
    link_fn: PathReplaceFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Atomically link ``src`` to ``dst``, retrying transient WinError {5, 32, 33}."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    op = os.link if link_fn is None else link_fn
    for attempt in range(max_attempts):
        try:
            op(src, dst)
            return
        except FileExistsError:
            raise
        except OSError as error:
            if not _is_windows_retryable_error(error) or attempt + 1 >= max_attempts:
                raise
            if getattr(error, "winerror", None) == 5 and _is_existing_directory(dst):
                raise
            delay = min(max_delay, base_delay * (2**attempt))
            sleep_fn(delay)


def _create_exclusive_direct(target: Path, payload: bytes) -> bool:
    """Fallback exclusive create via O_CREAT|O_EXCL when hard links are unsupported."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(os.fspath(target), flags, 0o666)
    except FileExistsError:
        return False
    closed = False
    try:
        with os.fdopen(fd, "wb") as handle:
            closed = True
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return True
    except BaseException:
        if not closed:
            try:
                os.close(fd)
            except OSError as close_error:
                _log.debug(
                    "exclusive file descriptor close failed (%s)",
                    type(close_error).__name__,
                    exc_info=True,
                )
        _cleanup_temp_file(os.fspath(target))
        raise


def atomic_write_bytes(
    path: Path | str,
    payload: bytes,
    *,
    mkdir_parents: bool = True,
    max_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = _DEFAULT_RETRY_BASE_DELAY,
    replace_fn: PathReplaceFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Write ``payload`` to an exclusive same-directory temp file, fsync, and replace ``path``."""
    target = Path(path)
    temp_name = _write_temp_file(
        target.parent, target.name, payload, mkdir_parents=mkdir_parents
    )
    replaced = False
    try:
        replace_with_windows_retry(
            temp_name,
            target,
            max_attempts=max_attempts,
            base_delay=base_delay,
            replace_fn=replace_fn,
            sleep_fn=sleep_fn,
        )
        replaced = True
    finally:
        if not replaced:
            _cleanup_temp_file(temp_name)


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    mkdir_parents: bool = True,
    max_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = _DEFAULT_RETRY_BASE_DELAY,
    replace_fn: PathReplaceFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    """Encode ``text`` and atomically replace ``path`` via :func:`atomic_write_bytes`."""
    atomic_write_bytes(
        path,
        text.encode(encoding),
        mkdir_parents=mkdir_parents,
        max_attempts=max_attempts,
        base_delay=base_delay,
        replace_fn=replace_fn,
        sleep_fn=sleep_fn,
    )


def create_exclusive_bytes(
    path: Path | str,
    payload: bytes,
    *,
    max_attempts: int = _DEFAULT_RETRY_ATTEMPTS,
    base_delay: float = _DEFAULT_RETRY_BASE_DELAY,
    link_fn: PathReplaceFn | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Atomically create ``path`` only if it does not already exist.

    Writes and fsyncs ``payload`` to an exclusive same-directory temp file, then
    publishes via ``os.link`` so concurrent readers never see partial bytes and
    pre-existing files are never overwritten (no check-then-replace TOCTOU race).
    Returns ``True`` if created, ``False`` if ``path`` already existed.
    """
    target = Path(path)
    temp_name = _write_temp_file(target.parent, target.name, payload)
    try:
        try:
            _link_with_windows_retry(
                temp_name,
                target,
                max_attempts=max_attempts,
                base_delay=base_delay,
                link_fn=link_fn,
                sleep_fn=sleep_fn,
            )
            return True
        except FileExistsError:
            return False
        except OSError as error:
            if _is_hardlink_unsupported(error):
                return _create_exclusive_direct(target, payload)
            raise
    finally:
        _cleanup_temp_file(temp_name)
