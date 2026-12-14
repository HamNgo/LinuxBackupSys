"""Cấu hình, đường dẫn an toàn, ghi JSON bền vững, khóa và nhật ký."""
from __future__ import annotations

import contextlib
import datetime as dt
import errno
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import tomllib
import uuid


class BackupError(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


OS_ERRORS = {
    errno.EACCES: "Không đủ quyền truy cập", errno.EPERM: "Thao tác không được phép",
    errno.ENOENT: "Không tìm thấy tệp hoặc thư mục", errno.EEXIST: "Tệp hoặc thư mục đã tồn tại",
    errno.ENOSPC: "Ổ đĩa đã đầy", errno.EROFS: "Hệ thống tệp chỉ đọc", errno.EIO: "Lỗi đọc ghi ổ đĩa",
    errno.EPIPE: "Kết nối bị ngắt",
}


def is_read_only(operation, apply=False):
    """Thao tác chỉ xem, không làm thay đổi dữ liệu."""
    return operation in ("status", "history", "list-files") or (operation == "cleanup" and not apply)


def describe(exc):
    """Diễn giải lỗi bằng tiếng Việt, kể cả lỗi do hệ điều hành trả về."""
    if isinstance(exc, BackupError):
        return str(exc)
    if isinstance(exc, OSError):
        text = OS_ERRORS.get(exc.errno, f"Lỗi hệ thống (mã {exc.errno})" if exc.errno else "Lỗi hệ thống")
        return f"{text}: {exc.filename}" if exc.filename else text
    return f"Dữ liệu không hợp lệ ({type(exc).__name__})"


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def timestamp():
    return utcnow().isoformat()


def machine_id():
    # Boot ID phân biệt hai máy kể cả khi cấu trúc thư mục giống hệt nhau. Chỉ
    # dùng để phát hiện nguồn/đích khôi phục chồng lên kho trên CÙNG một máy.
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def identifier():
    return utcnow().strftime("%Y%m%dT%H%M%S%fZ-") + uuid.uuid4().hex[:12]


def check_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{8}T\d{12}Z-[0-9a-f]{12}", value):
        raise BackupError("Mã phiên hoặc mã lần chạy không hợp lệ", 2)
    return value


def relative_path(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise BackupError("Đường dẫn tương đối không hợp lệ", 2)
    if value == ".":
        return value
    path = PurePosixPath(value)
    if path.is_absolute() or any(x in ("", ".", "..") for x in value.split("/")):
        raise BackupError("Đường dẫn phải là tương đối, không có thành phần rỗng, '.' hoặc '..'", 2)
    return value


def checked_path(value, *, exists=True):
    """Từ chối symlink ở mọi thành phần đang tồn tại, không so sánh tiền tố chuỗi."""
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise BackupError(f"Cần đường dẫn tuyệt đối, không chứa '..': {path}", 2)
    for part in [*reversed(path.parents), path]:
        if part.is_symlink():
            raise BackupError(f"Không hỗ trợ đường dẫn qua symlink: {part}", 2)
    if exists and not path.exists():
        raise BackupError(f"Đường dẫn không tồn tại: {path}", 2)
    if path.resolve(strict=exists) != path:
        raise BackupError(f"Đường dẫn chưa ở dạng chuẩn: {path}", 2)
    return path


def contained(root, path):
    root = checked_path(root)
    path = checked_path(path)
    if not path.is_relative_to(root) or path == root:
        raise BackupError(f"Đường dẫn nằm ngoài thư mục được quản lý: {path}", 2)
    return path


def overlap(a, b):
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


CLIENT_DEFAULTS = {
    "SSH_PORT": 22, "VERIFY_CHECKSUM": True, "COMPRESSION": False,
    "TIMEOUT_SECONDS": 300, "SKIP_SYMLINKS": False,
}
CLIENT_REQUIRED = {
    "CLIENT_ID", "BACKUP_SOURCE", "SSH_HOST", "SSH_USER", "SSH_IDENTITY",
    "SSH_KNOWN_HOSTS", "SERVER_PROGRAM", "SERVER_CONFIG", "LOG_FILE", "RESTORE_ROOT",
}
SERVER_DEFAULTS = {"RETENTION_DAYS": 7, "TIMEOUT_SECONDS": 300}
SERVER_REQUIRED = {"CLIENT_ID", "STORAGE_ROOT"}


def load_config(filename, role):
    path = checked_path(filename)
    if not path.is_file():
        raise BackupError("Cấu hình phải là một tệp thường", 2)
    if os.name == "posix" and (path.stat().st_mode & 0o022 or path.stat().st_uid not in (0, os.geteuid())):
        raise BackupError("Tệp cấu hình phải thuộc root hoặc tài khoản chạy dịch vụ, nhóm và người khác không được ghi", 2)
    try:
        with path.open("rb") as handle:
            values = tomllib.load(handle)
    except (ValueError, OSError) as exc:
        raise BackupError(f"Không đọc được cấu hình, sai cú pháp TOML ({path})", 2) from exc
    defaults, required = ((CLIENT_DEFAULTS, CLIENT_REQUIRED) if role == "client"
                          else (SERVER_DEFAULTS, SERVER_REQUIRED))
    unknown = values.keys() - (defaults.keys() | required)
    missing = required - values.keys()
    if unknown or missing:
        raise BackupError(f"Khóa cấu hình: thiếu {sorted(missing)}, không nhận ra {sorted(unknown)}", 2)
    cfg = defaults | values
    if not isinstance(cfg["CLIENT_ID"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", cfg["CLIENT_ID"]):
        raise BackupError("CLIENT_ID gồm 1-64 chữ cái, chữ số, '_' hoặc '-'", 2)
    for key, value in cfg.items():
        if key in ("VERIFY_CHECKSUM", "COMPRESSION", "SKIP_SYMLINKS"):
            if type(value) is not bool:
                raise BackupError(f"{key} phải là true hoặc false", 2)
        elif key in ("SSH_PORT", "RETENTION_DAYS", "TIMEOUT_SECONDS"):
            limit = {"SSH_PORT": 65535, "RETENTION_DAYS": 36500, "TIMEOUT_SECONDS": 86400}[key]
            if type(value) is not int or not 1 <= value <= limit:
                raise BackupError(f"{key} phải là số nguyên từ 1 đến {limit}", 2)
        elif not isinstance(value, str) or not value or "\x00" in value or "\n" in value or "\r" in value:
            raise BackupError(f"{key} phải là chuỗi một dòng, không rỗng", 2)
    if role == "client":
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", cfg["SSH_HOST"]):
            raise BackupError("SSH_HOST phải là địa chỉ IPv4 hoặc tên DNS", 2)
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", cfg["SSH_USER"]):
            raise BackupError("SSH_USER không hợp lệ", 2)
        for key in ("SERVER_PROGRAM", "SERVER_CONFIG"):
            value = PurePosixPath(cfg[key])
            if not value.is_absolute() or ".." in value.parts:
                raise BackupError(f"{key} phải là đường dẫn tuyệt đối trên máy chủ", 2)
        local_keys = ("BACKUP_SOURCE", "SSH_IDENTITY", "SSH_KNOWN_HOSTS", "LOG_FILE", "RESTORE_ROOT")
    else:
        local_keys = ("STORAGE_ROOT",)
    for key in local_keys:
        checked_path(cfg[key], exists=False)
    if role == "client":
        source = Path(cfg["BACKUP_SOURCE"])
        for key in ("LOG_FILE", "RESTORE_ROOT", "SSH_IDENTITY", "SSH_KNOWN_HOSTS"):
            if overlap(source, Path(cfg[key])):
                raise BackupError(f"BACKUP_SOURCE phải tách biệt với {key}", 2)
    return cfg


def sync_dir(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_json(path, value):
    path = Path(path)
    checked_path(path, exists=False)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=True, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path):
    from common.protocol import no_duplicates
    path = checked_path(path)
    if not path.is_file():
        raise BackupError(f"Cần một tệp JSON thường: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=no_duplicates)
    except (ValueError, UnicodeError) as exc:
        raise BackupError(f"JSON không hợp lệ: {path}") from exc


@contextlib.contextmanager
def lock(path, *, exclusive=False, blocking=False):
    if os.name != "posix":
        raise BackupError("Khóa tệp cần Linux, hãy chạy trên Ubuntu hoặc WSL")
    import fcntl
    checked_path(path, exists=False)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(fd, flags | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise BackupError("Máy chủ đang bận với thao tác khác, hãy thử lại sau", 3) from exc
        yield
    finally:
        os.close(fd)


def audit(path, **fields):
    """Ghi nhật ký lỗi nghĩa là thao tác lỗi, kể cả khi snapshot đã được công bố."""
    path = checked_path(path, exists=False)
    if not path.parent.is_dir():
        raise BackupError(f"Thư mục nhật ký phải tồn tại: {path.parent}")
    record = {"time": timestamp(), **fields}
    with lock(path.with_name(path.name + ".lock"), exclusive=True, blocking=True):
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        # Lần ghi trước bị cắt giữa chừng: xuống dòng để bản ghi mới không dính vào.
        size = os.fstat(fd).st_size
        torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            if torn:
                handle.write("\n")
            handle.write(json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def history(path, limit=100, operation=None):
    from common.protocol import no_duplicates
    import collections
    path = checked_path(path, exists=False)
    if not path.exists():
        return []
    result = collections.deque(maxlen=limit)
    with lock(path.with_name(path.name + ".lock"), blocking=True), path.open(encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            try:
                record = json.loads(line, object_pairs_hook=no_duplicates)
                if not isinstance(record, dict):
                    raise ValueError("not an object")
            except ValueError:
                # Báo dòng hỏng thay vì bỏ cả nhật ký. Luôn hiển thị, kể cả khi lọc.
                result.append({"operation": "history", "status": "corrupt", "line": number})
                continue
            if operation is None or record.get("operation") == operation:
                result.append(record)
    return list(result)
