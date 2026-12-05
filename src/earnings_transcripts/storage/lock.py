"""单实例锁，以及按目标细分的锁。

scraper / translate 都会写同一批文件（英文原文、bilingual JSON、翻译缓存）。
两个进程写同一份目标才会互相覆盖、重复烧 token；两个进程写不同公司则没有任何
共享事实需要互斥。

ET-G06：锁的粒度是「目标」——``(provider, ticker, period)`` 或具体目标文件，
不再是根目录单独一把 ``.instance.lock``。同目标并发仍被内核字节锁挡住，并带
短退避等待；崩溃由操作系统自动释放（内核锁），残留的持有者信息里写着 PID，
接管或提示时据此区分「还在跑」和「已退出」。
"""

from __future__ import annotations

import atexit
import hashlib
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

try:
    import msvcrt                      # Windows
except ImportError:                    # pragma: no cover - 非 Windows
    msvcrt = None
    try:
        import fcntl                   # POSIX
    except ImportError:
        fcntl = None


# 只锁第 0 字节；持有者信息从第 1 字节开始写。
# Windows 的锁是强制锁——被锁的字节其它进程连读都会被拒绝，
# 所以提示信息必须落在锁区间之外，否则读提示本身就会抛 PermissionError。
_LOCK_BYTES = 1

#: 默认轮询间隔：短退避，让同目标的小竞争自己让开，而不是立刻失败。
_DEFAULT_POLL_SECONDS = 0.05

_HOLDER_PID_RE = re.compile(r"pid=(\d+)")


def _read_holder(path: Path) -> str:
    """读取锁文件里记录的持有者信息（跳过被锁的第 0 字节）。"""
    try:
        with open(path, "rb") as fh:
            fh.seek(_LOCK_BYTES)
            info = fh.read(200).decode("utf-8", "ignore").strip()
    except (OSError, IOError):
        return "未知进程（无法读取锁文件）"
    return info or "未知进程（上次可能异常退出）"


def holder_pid(info: str) -> int | None:
    """持有者信息里记录的 PID；没有记录时为 ``None``。"""
    match = _HOLDER_PID_RE.search(info or "")
    return int(match.group(1)) if match else None


def pid_alive(pid: int) -> bool:
    """该 PID 是否仍是活进程；只用于提示与清理，不参与互斥判定。"""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":                # pragma: no cover - 仅 Windows
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:   # pragma: no cover - 仅 Windows
    """Windows 上用同步句柄判断，绝不用 ``os.kill(pid, 0)``（那是终止进程）。"""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    synchronize = 0x00100000
    wait_timeout = 0x00000102
    error_invalid_parameter = 87
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        return kernel32.GetLastError() != error_invalid_parameter
    try:
        return kernel32.WaitForSingleObject(handle, 0) == wait_timeout
    finally:
        kernel32.CloseHandle(handle)


def _holder_report(path: Path) -> str:
    """持有者信息 + 死 PID 判断，避免把已退出的进程当成占用者。"""
    info = _read_holder(path)
    pid = holder_pid(info)
    if pid is not None and not pid_alive(pid):
        return f"{info}（该进程已不存在；残留锁文件可删除，内核锁会在持有者退出时自动释放）"
    return info


def note_release_failure(owner: "SingleInstanceLock", error: BaseException) -> None:
    """A refused best-effort unlock is recorded on the lock, never raised.

    ``release`` runs from a finalizer, so it must not raise and must not write
    to a channel the caller may be using as a machine protocol.
    """
    owner.release_failure = type(error).__name__


class SingleInstanceLock:
    """跨进程互斥锁。用法：acquire() 返回 (True, "") 才可继续。"""

    def __init__(
        self,
        path: Path,
        *,
        wait_seconds: float = 0.0,
        poll_seconds: float = _DEFAULT_POLL_SECONDS,
    ):
        self.path = Path(path)
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.poll_seconds = max(0.001, float(poll_seconds))
        self.release_failure: str | None = None
        self._fh: Any = None

    def acquire(self) -> tuple[bool, str]:
        """获取锁，最多等 ``wait_seconds``。

        失败时返回 (False, 持有者信息)，调用方应停止并提示用户。
        """
        deadline = time.monotonic() + self.wait_seconds
        while True:
            ok, holder = self._try_acquire()
            if ok:
                return True, ""
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, holder
            time.sleep(min(self.poll_seconds, remaining))

    def _try_acquire(self) -> tuple[bool, str]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")

        try:
            handle.seek(0)
            if msvcrt is not None:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, _LOCK_BYTES)
            elif fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            handle.close()
            return False, _holder_report(self.path)

        self._fh = handle
        # 接管时覆盖上一位持有者的信息（死 PID 的残留就此清理掉）。
        handle.seek(0)
        handle.truncate()
        handle.write(b"\0" * _LOCK_BYTES)
        handle.write(
            f"pid={os.getpid()} started={datetime.now().isoformat(timespec='seconds')}".encode()
        )
        handle.flush()
        atexit.register(self.release)
        return True, ""

    def release(self):
        if self._fh is None:
            return
        try:
            self._fh.seek(_LOCK_BYTES)
            self._fh.truncate()          # 清掉持有者信息，避免误导
            self._fh.flush()
        except (OSError, IOError) as error:
            note_release_failure(self, error)
        try:
            self._fh.seek(0)
            if msvcrt is not None:
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
        except (OSError, IOError) as error:
            note_release_failure(self, error)
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self):
        ok, holder = self.acquire()
        if not ok:
            raise RuntimeError(holder)
        return self

    def __exit__(self, *exc):
        self.release()


def scope_token(*scope: object) -> str:
    """一个目标的可读且安全的锁名：短 slug + 内容哈希。"""
    text = "|".join(str(part) for part in scope if part is not None)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")[:40]
    return f"{slug}-{digest}" if slug else digest


def scope_lock_path(base: Path, *scope: object) -> Path:
    """某个目标锁文件的位置：由配置里的基础锁路径派生。

    基础锁 ``<root>/.instance.lock`` 派生目录 ``<root>/.instance-locks/``，
    每个目标一个文件，互不相干。
    """
    base = Path(base)
    stem = base.stem or base.name or "instance"
    return base.parent / f"{stem}-locks" / f"{scope_token(*scope)}.lock"


class ScopedLocks:
    """一次运行持有的各目标锁；不同目标永不互斥。

    ``scope`` 的约定（按 owner 各自命名）：
      * scraper：``("scraper", source, ticker)``
      * translate：``("translate", ticker)``、``("translate-cache",)``
      * 批次共享产物：``("scraper-outputs", source)``
    """

    def __init__(
        self,
        base: Path,
        *,
        wait_seconds: float = 5.0,
        poll_seconds: float = _DEFAULT_POLL_SECONDS,
    ):
        self.base = Path(base)
        self.wait_seconds = max(0.0, float(wait_seconds))
        self.poll_seconds = max(0.001, float(poll_seconds))
        self._held: dict[str, SingleInstanceLock] = {}

    def path_for(self, *scope: object) -> Path:
        return scope_lock_path(self.base, *scope)

    def acquire(self, *scope: object) -> tuple[bool, str]:
        """获取某个目标锁；已持有则视为成功。"""
        key = scope_token(*scope)
        if key in self._held:
            return True, ""
        lock = SingleInstanceLock(
            self.path_for(*scope),
            wait_seconds=self.wait_seconds,
            poll_seconds=self.poll_seconds,
        )
        ok, holder = lock.acquire()
        if ok:
            self._held[key] = lock
        return ok, holder

    def release(self, *scope: object) -> None:
        lock = self._held.pop(scope_token(*scope), None)
        if lock is not None:
            lock.release()

    def release_all(self) -> None:
        for lock in list(self._held.values()):
            lock.release()
        self._held.clear()

    @contextmanager
    def hold(self, *scope: object) -> Iterator[tuple[bool, str]]:
        """临时持有某个目标锁（短临界区）。"""
        ok, holder = self.acquire(*scope)
        try:
            yield ok, holder
        finally:
            if ok:
                self.release(*scope)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release_all()
