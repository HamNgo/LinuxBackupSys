"""Bounded newline-delimited JSON control protocol; stdout is reserved for JSON."""
import json
import select

from common.core import BackupError

MAX_MESSAGE = 64 * 1024 * 1024


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def send(stream, value):
    data = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_MESSAGE:
        raise BackupError("Thông điệp điều khiển hoặc danh mục vượt quá 64 MiB", 2)
    remaining = memoryview(data)
    while remaining:
        written = stream.write(remaining)
        if not written:
            raise BackupError("Kết nối điều khiển ngừng nhận dữ liệu", 4)
        remaining = remaining[written:]
    stream.flush()


def receive(stream, timeout):
    # Callers use unbuffered pipes to avoid hidden read-ahead and select races.
    if not select.select([stream], [], [], timeout)[0]:
        raise BackupError("Phiên điều khiển quá thời gian chờ", 4)
    data = bytearray()
    # A buffered readline would lose the timeout on a partial message. Read with
    # a fixed deadline and check for the terminator after each chunk instead.
    import os
    import time
    deadline = time.monotonic() + timeout
    while True:
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            raise BackupError("Kết nối điều khiển đóng trước khi hoàn tất", 4)
        data.extend(chunk)
        if len(data) > MAX_MESSAGE:
            raise BackupError("Thông điệp điều khiển vượt quá 64 MiB", 2)
        if data.endswith(b"\n"):
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise BackupError("Nhận thông điệp điều khiển quá thời gian chờ", 4)
    try:
        value = json.loads(data, object_pairs_hook=no_duplicates)
    except (ValueError, UnicodeError) as exc:
        raise BackupError("Dữ liệu giao thức không hợp lệ", 2) from exc
    if not isinstance(value, dict):
        raise BackupError("Dữ liệu giao thức phải là một đối tượng JSON", 2)
    return value
