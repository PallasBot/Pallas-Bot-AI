"""AI 服务落盘日志路径解析与有界尾部读取。"""

from __future__ import annotations

import errno
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.core.config import settings

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

ServiceLogKind = Literal["uvicorn", "celery", "celery-media", "celery-fast"]
SPLIT_API_LOG_DIR = Path("/server/logs/api")
LEGACY_DOCKER_LOG_DIR = Path("/server/logs")
_API_LAUNCHER_LOGS = ("api.log", "uvicorn.log")

LOG_KIND_FILENAMES: dict[ServiceLogKind, tuple[str, ...]] = {
    "uvicorn": ("uvicorn.log", "api.log", "app.log"),
    "celery": ("celery.log",),
    "celery-media": ("celery-media.log",),
    "celery-fast": ("celery-fast.log",),
}

_SPLIT_WORKERS = {"celery-media": "media", "celery-fast": "fast"}
_DIR_FD_SUPPORTED = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY")


class UnsafeLogPathError(OSError):
    """固定日志路径已被链接、非普通文件或目录替换；不读取其内容。"""


def logs_dir() -> Path:
    # abspath 仅整理路径，不跟随符号链接；不能让任意链接伪装成官方共享卷。
    return Path(os.path.abspath(settings.log_path))  # noqa: PTH100


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _require_regular(info: os.stat_result) -> None:
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise UnsafeLogPathError("unsafe log file")


@contextmanager
def _directory_fd(path: Path) -> Iterator[int]:
    """POSIX 从根目录逐级打开实际目录，不跟随任何链接。"""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _directory_identities(path: Path) -> tuple[tuple[int, int], ...]:
    """无 dir_fd 的平台（Windows）核验完整目录链的身份，拒绝 reparse point。"""
    identities = []
    for directory in (*reversed(path.parents), path):
        info = directory.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise UnsafeLogPathError("unsafe log directory")
        identities.append(_identity(info))
    return tuple(identities)


def _verify_directory(path: Path) -> None:
    if _DIR_FD_SUPPORTED:
        with _directory_fd(path):
            pass
    else:
        _directory_identities(path)


@contextmanager
def _open_log_file(path: Path) -> Iterator[BinaryIO]:
    """打开一次并在读取前核对实际文件和目录身份，避免检查后再按路径读取。"""
    if _DIR_FD_SUPPORTED:
        with _directory_fd(path.parent) as directory:
            original = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            _require_regular(original)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(path.name, flags, dir_fd=directory)
            with os.fdopen(fd, "rb", buffering=0) as fh, _directory_fd(path.parent) as current:
                actual = os.fstat(fh.fileno())
                _require_regular(actual)
                current_file = os.stat(path.name, dir_fd=current, follow_symlinks=False)
                _require_regular(current_file)
                if (
                    _identity(actual) != _identity(original)
                    or _identity(current_file) != _identity(actual)
                    or _identity(os.fstat(directory)) != _identity(os.fstat(current))
                ):
                    raise UnsafeLogPathError("log path replaced")
                yield fh
        return

    directories = _directory_identities(path.parent)
    original = path.lstat()
    _require_regular(original)
    with path.open("rb", buffering=0) as fh:
        actual = os.fstat(fh.fileno())
        _require_regular(actual)
        current = path.lstat()
        _require_regular(current)
        if (
            _identity(actual) != _identity(original)
            or _identity(current) != _identity(actual)
            or directories != _directory_identities(path.parent)
        ):
            raise UnsafeLogPathError("log path replaced")
        yield fh


def _candidates(kind: ServiceLogKind) -> tuple[Path, ...]:
    names = LOG_KIND_FILENAMES.get(kind, ())
    base = logs_dir()
    if base == SPLIT_API_LOG_DIR and kind == "uvicorn":
        return (base / "app.log",)
    if base == SPLIT_API_LOG_DIR and kind in _SPLIT_WORKERS:
        # 官方媒体全栈模板挂载同一日志卷，API/Worker 分目录；禁止回退至 API
        # 目录中残留的同名旧文件，也不以普通 api 目录名猜测相邻实例。
        return (base.parent / _SPLIT_WORKERS[kind] / "app.log",)
    if kind == "uvicorn" and base != LEGACY_DOCKER_LOG_DIR:
        # ctl.sh 的源码部署将 API stdout/stderr 写入 api.log。
        names = (*_API_LAUNCHER_LOGS, "app.log")
    return tuple(base / name for name in names)


def _tail_open_file(fh: BinaryIO, n: int, max_tail_bytes: int = 256_000) -> list[str]:
    count = max(1, min(int(n), 2000))
    size = os.fstat(fh.fileno()).st_size
    offset = max(0, size - max_tail_bytes)
    fh.seek(offset)
    # 即使文件在读取期间继续增长，也不能超过读取上限。
    raw = fh.read(max_tail_bytes)
    if offset:
        nl = raw.find(b"\n")
        if nl >= 0:
            raw = raw[nl + 1 :]
    return raw.decode("utf-8", errors="ignore").splitlines()[-count:]


def _error_code(error: OSError) -> tuple[str, str]:
    if isinstance(error, FileNotFoundError):
        return "log_missing", "日志文件不存在"
    if isinstance(error, UnsafeLogPathError) or error.errno in {errno.ELOOP, errno.ENOTDIR, errno.EISDIR}:
        return "path_denied", "日志路径不安全"
    return "log_unreadable", "日志文件不可读取"


def read_service_log(kind: ServiceLogKind, n: int) -> dict[str, object]:
    """返回兼容旧客户端的日志结果，error/code 仅使用受控文本，不泄露异常。"""
    paths = _candidates(kind)
    # 未部署时仍返回首选固定路径，方便诊断，不公开被拒绝的链接目标。
    expected = paths[0] if paths else None
    error: OSError = FileNotFoundError()
    result: dict[str, object] = {"kind": kind, "path": str(expected) if expected else "", "lines": [], "source": "ai"}
    try:
        # 官方分目录模式亦要求 API 自身目录安全存在。
        if logs_dir() == SPLIT_API_LOG_DIR and kind in _SPLIT_WORKERS:
            _verify_directory(logs_dir())
        empty: dict[str, object] | None = None
        for path in paths:
            if empty is not None and path.name not in _API_LAUNCHER_LOGS:
                return empty
            try:
                with _open_log_file(path) as fh:
                    lines = _tail_open_file(fh, n)
                    is_empty = os.fstat(fh.fileno()).st_size == 0
                current = {**result, "path": str(path), "lines": lines, "error": None}
                if kind == "uvicorn" and path.name in _API_LAUNCHER_LOGS and is_empty:
                    if empty is None:
                        empty = current
                    continue
                return current
            except FileNotFoundError:
                continue
            except OSError:
                result["path"] = str(path)
                raise
        if empty is not None:
            return empty
    except OSError as exc:
        error = exc
    code, message = _error_code(error)
    return {**result, "error": message, "code": code}


def resolve_service_log_path(kind: ServiceLogKind) -> Path | None:
    """保留路径查询 helper；HTTP 入口使用 read_service_log，避免重复打开文件。"""
    paths = _candidates(kind)
    try:
        if logs_dir() == SPLIT_API_LOG_DIR and kind in _SPLIT_WORKERS:
            _verify_directory(logs_dir())
        empty: Path | None = None
        for path in paths:
            if empty is not None and path.name not in _API_LAUNCHER_LOGS:
                return empty
            try:
                with _open_log_file(path) as fh:
                    if kind == "uvicorn" and path.name in _API_LAUNCHER_LOGS and os.fstat(fh.fileno()).st_size == 0:
                        if empty is None:
                            empty = path
                        continue
                    return path
            except FileNotFoundError:
                continue
        if empty is not None:
            return empty
    except OSError:
        return None
    return paths[0] if paths else None


def tail_log_lines(path: Path, n: int, *, max_tail_bytes: int = 256_000) -> list[str]:
    """读取普通文件的有界尾部；不存在或不可安全读取时返回空列表。"""
    try:
        with _open_log_file(Path(os.path.abspath(path))) as fh:  # noqa: PTH100
            return _tail_open_file(fh, n, max_tail_bytes)
    except OSError:
        return []
