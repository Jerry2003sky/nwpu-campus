"""Cross-platform data/cache directory resolution, path sanitization, Git guard, and dual locks."""

from __future__ import annotations

import errno
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Literal

from nwpu_campus.errors import CAMPUS_TZ, InvalidArgsError, UpstreamError

APP_DIR_NAME = "nwpu-campus"
CUSTOM_DIR_DISPLAY = "<custom-dir>"
_WIN_RETRYABLE_ERRNOS = frozenset({errno.EACCES, errno.EDEADLK, errno.EAGAIN})
_WIN_RETRYABLE_WINERRORS = frozenset({32, 33})  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION

__all__ = [
    "APP_DIR_NAME",
    "AppPaths",
    "CUSTOM_DIR_DISPLAY",
    "FileLock",
    "LockBusyError",
    "directory_size_bytes",
    "ensure_dir",
    "is_inside_git_worktree",
    "now_campus",
    "reap_orphan_chrome",
    "resolve_paths",
]

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LockBusyError(Exception):
    """Raised when a non-blocking lock cannot be acquired immediately."""


def now_campus() -> datetime:
    return datetime.now(CAMPUS_TZ)


def is_inside_git_worktree(path: Path) -> bool:
    """Walk realpath ancestors to check whether `path` resides inside a Git worktree."""
    real = Path(os.path.realpath(str(path)))
    for candidate in (real, *real.parents):
        if (candidate / ".git").exists():
            return True
    return False


@dataclass(frozen=True, slots=True)
class AppPaths:
    data_dir: Path
    cache_dir: Path
    data_dir_custom: bool
    cache_dir_custom: bool
    data_dir_display: str
    cache_dir_display: str

    @property
    def chrome_profile_dir(self) -> Path:
        return self.cache_dir / "chrome-profile"

    @property
    def browser_lock_file(self) -> Path:
        return self.cache_dir / "browser.lock"

    @property
    def store_lock_file(self) -> Path:
        return self.data_dir / "store.lock"

    @property
    def config_file(self) -> Path:
        return self.data_dir / "config.json"

    @property
    def meta_file(self) -> Path:
        return self.data_dir / "meta.json"

    @property
    def rooms_file(self) -> Path:
        return self.data_dir / "rooms.json"

    @property
    def bus_file(self) -> Path:
        return self.data_dir / "bus.json"

    @property
    def courses_file(self) -> Path:
        return self.data_dir / "courses.json"

    @property
    def sync_state_file(self) -> Path:
        return self.data_dir / "sync_state.json"

    def in_git_worktree(self) -> bool:
        return is_inside_git_worktree(self.data_dir) or is_inside_git_worktree(self.cache_dir)

    def check_writable_data_dir(self) -> list[str]:
        return _check_writable_dir(self.data_dir, self.data_dir_custom, label="数据目录")

    def check_writable_cache_dir(self) -> list[str]:
        return _check_writable_dir(self.cache_dir, self.cache_dir_custom, label="缓存目录")


def _check_writable_dir(path: Path, is_custom: bool, *, label: str) -> list[str]:
    if not is_inside_git_worktree(path):
        return []
    if is_custom:
        raise InvalidArgsError(
            f"环境变量指定的自定义{label}位于 Git 工作树内，已拒绝写入以防隐私数据或凭证误提交。",
            hint="请将 NWPU_CAMPUS_DATA_DIR / NWPU_CAMPUS_CACHE_DIR / XDG_DATA_HOME / XDG_CACHE_HOME 指向 Git 仓库之外的目录，或取消自定义覆写使用系统默认目录。",
            stage="config_load",
        )
    return [
        f"默认{label}位于 Git 工作树中（可能为主目录 dotfiles 仓库），请确保未将个人数据或 chrome-profile 纳入 Git 追踪。"
    ]


def resolve_paths(
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> AppPaths:
    """Resolve platform-native data & cache directories with strict display sanitization."""
    environ = os.environ if env is None else env
    plat = sys.platform if platform is None else platform
    is_windows = plat.startswith("win")
    is_macos = plat == "darwin"

    home = Path(environ.get("HOME", str(Path.home())))
    local_app_data = environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")

    env_data = (environ.get("NWPU_CAMPUS_DATA_DIR") or "").strip()
    xdg_data = (environ.get("XDG_DATA_HOME") or "").strip()
    if env_data:
        data_dir = Path(os.path.expanduser(env_data))
        data_custom = True
        data_display = CUSTOM_DIR_DISPLAY
    elif xdg_data:
        data_dir = Path(os.path.expanduser(xdg_data)) / APP_DIR_NAME
        data_custom = True
        data_display = CUSTOM_DIR_DISPLAY
    elif is_windows:
        data_dir = Path(local_app_data) / APP_DIR_NAME
        data_custom = False
        data_display = r"%LOCALAPPDATA%\nwpu-campus"
    else:
        data_dir = home / ".local" / "share" / APP_DIR_NAME
        data_custom = False
        data_display = "~/.local/share/nwpu-campus"

    env_cache = (environ.get("NWPU_CAMPUS_CACHE_DIR") or "").strip()
    xdg_cache = (environ.get("XDG_CACHE_HOME") or "").strip()
    if env_cache:
        cache_dir = Path(os.path.expanduser(env_cache))
        cache_custom = True
        cache_display = CUSTOM_DIR_DISPLAY
    elif xdg_cache:
        cache_dir = Path(os.path.expanduser(xdg_cache)) / APP_DIR_NAME
        cache_custom = True
        cache_display = CUSTOM_DIR_DISPLAY
    elif is_windows:
        cache_dir = Path(local_app_data) / APP_DIR_NAME / "Cache"
        cache_custom = False
        cache_display = r"%LOCALAPPDATA%\nwpu-campus\Cache"
    elif is_macos:
        cache_dir = home / "Library" / "Caches" / APP_DIR_NAME
        cache_custom = False
        cache_display = "~/Library/Caches/nwpu-campus"
    else:
        cache_dir = home / ".cache" / APP_DIR_NAME
        cache_custom = False
        cache_display = "~/.cache/nwpu-campus"

    return AppPaths(
        data_dir=data_dir,
        cache_dir=cache_dir,
        data_dir_custom=data_custom,
        cache_dir_custom=cache_custom,
        data_dir_display=data_display,
        cache_dir_display=cache_display,
    )


def ensure_dir(path: Path, *, secure: bool = False) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if secure and os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


class FileLock:
    """Cross-platform advisory file lock (POSIX fcntl.flock / Windows msvcrt.locking)."""

    def __init__(self, lock_path: Path, *, blocking: bool = True, secure_parent: bool = False) -> None:
        self.lock_path = lock_path
        self.blocking = blocking
        self.secure_parent = secure_parent
        self._fp: BinaryIO | None = None

    def acquire(self) -> None:
        ensure_dir(self.lock_path.parent, secure=self.secure_parent)
        fp = open(self.lock_path, "a+b")
        try:
            if os.name == "nt":
                if os.fstat(fp.fileno()).st_size == 0:
                    fp.write(b" ")
                    fp.flush()
                if not self.blocking:
                    fp.seek(0)
                    try:
                        msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError as exc:
                        raise LockBusyError("lock busy") from exc
                else:
                    while True:
                        fp.seek(0)
                        try:
                            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                            break
                        except OSError as exc:
                            winerr = getattr(exc, "winerror", None)
                            retryable = (
                                (exc.errno is None and winerr is None)
                                or exc.errno in _WIN_RETRYABLE_ERRNOS
                                or winerr in _WIN_RETRYABLE_WINERRORS
                            )
                            if not retryable:
                                raise
                            time.sleep(0.05)
            else:
                flags = fcntl.LOCK_EX | (0 if self.blocking else fcntl.LOCK_NB)
                try:
                    fcntl.flock(fp.fileno(), flags)
                except BlockingIOError as exc:
                    raise LockBusyError("lock busy") from exc
        except Exception:
            fp.close()
            raise
        self._fp = fp

    def release(self) -> None:
        fp = self._fp
        if fp is None:
            return
        self._fp = None
        try:
            if os.name == "nt":
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fp.close()

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


def directory_size_bytes(path: Path) -> int:
    """Compute total disk size of a directory tree without following symlinks."""
    if not path.exists():
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            fpath = os.path.join(root, name)
            try:
                if not os.path.islink(fpath):
                    total += os.path.getsize(fpath)
            except OSError:
                pass
    return total


_SINGLETON_FILES = ("SingletonLock", "SingletonSocket", "SingletonCookie")
_DEBUG_PORT_ARG_RE = re.compile(r"^--remote-debugging-port=([1-9]\d{0,4})$")
_DEBUG_PORT_TEXT_RE = re.compile(r"(?:^|\s)--remote-debugging-port=([1-9]\d{0,4})(?=$|\s)")
_ORPHAN_HINT = "请先手动关闭占用本工具专用浏览器目录的后台浏览器进程，或重启电脑后重试。"
_ERR_UNCERTAIN = "无法安全确认占用浏览器目录的后台进程归属，已保留锁文件与目录以防误操作。"
_ERR_TERMINATE_FAILED = "未能结束仍在占用浏览器目录的后台浏览器进程，已保留锁文件与目录。"


def _orphan_error(message: str) -> UpstreamError:
    return UpstreamError(message, hint=_ORPHAN_HINT, stage="browser_launch")


def _remove_singleton_files(profile_dir: Path) -> None:
    for name in _SINGLETON_FILES:
        try:
            (profile_dir / name).unlink(missing_ok=True)
        except OSError:
            pass


def _run_ps(args: list[str], *, timeout: float = 2.0) -> str | None:
    try:
        res = subprocess.run(["ps", *args], capture_output=True, text=True, timeout=timeout, check=False)
    except Exception:
        return None
    return res.stdout if res.returncode == 0 else None


def _read_proc_argv(pid: int) -> list[str] | None:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    return [p.decode("utf-8", errors="replace") for p in raw.rstrip(b"\x00").split(b"\x00") if p]


def _is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            _, sep, after = proc_stat.read_text(encoding="utf-8", errors="replace").rpartition(")")
            return not (sep and after.split()[:1] == ["Z"])
        except OSError:
            return True
    out = _run_ps(["-p", str(pid), "-o", "stat="])
    return not (out is not None and out.strip().startswith("Z"))


def _read_process_cmdline_info(pid: int) -> tuple[list[str] | None, str | None]:
    """Read process argv (Linux /proc NUL-split) or joined command line text (macOS/BSD ps)."""
    if Path("/proc/self/cmdline").is_file():
        argv = _read_proc_argv(pid)
        return (argv, None) if argv is not None else (None, None)
    out = _run_ps(["-ww", "-p", str(pid), "-o", "command="])
    text = out.strip() if out else ""
    return (None, text) if text else (None, None)


def _list_local_processes() -> list[tuple[int, list[str] | None, str | None]] | None:
    """List non-zombie local POSIX processes for malformed-lock fallback scan; None on failure."""
    if Path("/proc/self/cmdline").is_file():
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            return None
        procs: list[tuple[int, list[str] | None, str | None]] = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid <= 1 or pid == os.getpid():
                continue
            argv = _read_proc_argv(pid)
            if argv:
                procs.append((pid, argv, None))
        return procs

    out = _run_ps(["-axww", "-o", "pid=,stat=,command="], timeout=3.0)
    if out is None:
        return None
    procs_ps: list[tuple[int, list[str] | None, str | None]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or parts[1].startswith("Z"):
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid > 1 and pid != os.getpid():
            procs_ps.append((pid, None, parts[2].strip()))
    return procs_ps


def _classify_process_ownership(
    argv: list[str] | None,
    cmdline_text: str | None,
    profile_dir: Path,
) -> Literal["orphan", "unrelated", "uncertain"]:
    """Classify a process by dual launch flags (--user-data-dir=<profile> + non-zero debug port)."""
    candidates = [c for c in {str(profile_dir).rstrip("/"), os.path.realpath(str(profile_dir)).rstrip("/")} if c]
    if not candidates:
        return "unrelated"

    if argv is not None:
        exact_tokens = {f"--user-data-dir={c}" for c in candidates}
        if not any(arg in exact_tokens for arg in argv):
            return "unrelated"
        has_port = any((m := _DEBUG_PORT_ARG_RE.match(a)) and 1 <= int(m.group(1)) <= 65535 for a in argv)
        return "orphan" if has_port else "uncertain"

    if cmdline_text is None:
        return "uncertain"

    found_exact = False
    for cand in candidates:
        pat = re.compile(rf"(?:^|\s)--user-data-dir={re.escape(cand)}(?=$|\s)(?=(\s+\S+)?)")
        for m in pat.finditer(cmdline_text):
            tail = (m.group(1) or "").lstrip()
            if tail and not tail.startswith("--"):
                return "uncertain"
            found_exact = True
    if not found_exact:
        return "unrelated"
    has_port = any(1 <= int(m.group(1)) <= 65535 for m in _DEBUG_PORT_TEXT_RE.finditer(cmdline_text))
    return "orphan" if has_port else "uncertain"


def _wait_until_stopped(pids: list[int], timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if not any(_is_pid_running(p) for p in pids):
            return True
        time.sleep(0.05)
    return not any(_is_pid_running(p) for p in pids)


def _terminate_orphan_pid(pid: int, *, terminate_timeout: float = 2.0) -> None:
    """Terminate a confirmed orphan PID (SIGTERM -> SIGKILL); raise UpstreamError if still alive."""
    for sig, wait_s in ((signal.SIGTERM, max(0.0, terminate_timeout)), (signal.SIGKILL, 1.0)):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return
        except OSError:
            if not _is_pid_running(pid):
                return
            raise _orphan_error(_ERR_TERMINATE_FAILED) from None
        if _wait_until_stopped([pid], wait_s):
            return
    raise _orphan_error(_ERR_TERMINATE_FAILED)


def _scan_and_reap_orphan_processes(profile_dir: Path, *, terminate_timeout: float = 2.0) -> bool:
    """Fallback scan when SingletonLock is malformed/invalid: reap orphans, raise on uncertain/failure."""
    procs = _list_local_processes()
    if procs is None:
        raise _orphan_error(_ERR_UNCERTAIN)

    orphan_pids: list[int] = []
    uncertain_pids: list[int] = []
    for pid, argv, cmd_text in procs:
        if pid <= 1 or pid == os.getpid():
            continue
        status = _classify_process_ownership(argv, cmd_text, profile_dir)
        if status != "unrelated" and _is_pid_running(pid):
            (orphan_pids if status == "orphan" else uncertain_pids).append(pid)

    if orphan_pids:
        for pid in orphan_pids:
            _terminate_orphan_pid(pid, terminate_timeout=terminate_timeout)
        # Helper/GPU/Utility children may inherit --user-data-dir without debug port and exit naturally.
        if uncertain_pids and not _wait_until_stopped(uncertain_pids, 1.0):
            raise _orphan_error(_ERR_UNCERTAIN)
        _remove_singleton_files(profile_dir)
        return True

    if uncertain_pids:
        raise _orphan_error(_ERR_UNCERTAIN)

    _remove_singleton_files(profile_dir)
    return False


def reap_orphan_chrome(profile_dir: Path, *, terminate_timeout: float = 2.0) -> bool:
    """Reap an orphaned Chrome holding profile_dir/SingletonLock (POSIX; caller holds browser.lock)."""
    if os.name != "posix":
        return False
    lock_path = profile_dir / "SingletonLock"
    if not os.path.islink(lock_path):
        return False
    try:
        target = os.readlink(lock_path)
    except FileNotFoundError:
        return False
    except OSError:
        return _scan_and_reap_orphan_processes(profile_dir, terminate_timeout=terminate_timeout)

    host, sep, pid_str = target.rpartition("-")
    pid = int(pid_str) if (sep and host and pid_str.isascii() and pid_str.isdigit()) else None
    if pid is None or pid <= 1 or pid == os.getpid():
        return _scan_and_reap_orphan_processes(profile_dir, terminate_timeout=terminate_timeout)

    if not _is_pid_running(pid):
        _remove_singleton_files(profile_dir)
        return False

    argv, cmd_text = _read_process_cmdline_info(pid)
    if argv is None and cmd_text is None:
        if not _is_pid_running(pid):
            _remove_singleton_files(profile_dir)
            return False
        raise _orphan_error(_ERR_UNCERTAIN)

    status = _classify_process_ownership(argv, cmd_text, profile_dir)
    if status == "unrelated":
        _remove_singleton_files(profile_dir)
        return False
    if status == "uncertain":
        raise _orphan_error(_ERR_UNCERTAIN)

    _terminate_orphan_pid(pid, terminate_timeout=terminate_timeout)
    _remove_singleton_files(profile_dir)
    return True
