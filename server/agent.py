#!/usr/bin/env python3
"""Điểm vào qua SSH và lớp bọc rsync. Chạy bằng tài khoản sao lưu chuyên dụng."""
from __future__ import annotations

import argparse
import base64
import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.core import (is_read_only, BackupError, check_id, checked_path, describe, history, load_config,
                         lock, machine_id, overlap, read_json, relative_path)
from common.manifest import subset
from common.protocol import receive, send
from server.store import Store


def session(store):
    request = receive(sys.stdin.buffer, store.cfg["TIMEOUT_SECONDS"])
    operation = request.get("operation")
    if operation not in {"backup", "restore", "verify", "list-files", "cleanup", "status", "history"}:
        raise BackupError("Thao tác không được hỗ trợ", 2)
    if request.get("client_id") != store.cfg["CLIENT_ID"]:
        raise BackupError("Mã máy khách không khớp với cấu hình máy chủ", 2)
    run_id = check_id(request.get("run_id"))
    if operation in ("backup", "restore") and request.get("machine_id") == machine_id():
        local = checked_path(request.get("local_path", ""), exists=False)
        if overlap(local, store.root):
            raise BackupError("Nguồn hoặc đích khôi phục chồng lên kho lưu trữ trên cùng máy", 2)
    snapshot_id = request.get("snapshot_id")
    published = False
    # Thao tác chỉ đọc không ghi nhật ký khi thành công, lỗi thì vẫn ghi.
    quiet = is_read_only(operation, request.get("apply"))
    with contextlib.ExitStack() as stack:
        stack.enter_context(lock(store.usage_lock, exclusive=operation == "cleanup"))
        if operation == "backup":
            stack.enter_context(lock(store.writer_lock, exclusive=True))
        store.check()
        try:
            if not quiet:
                store.event(run_id, operation, "started", snapshot_id=snapshot_id)
            if operation == "backup":
                expected = request.get("manifest")
                skipped = request.get("skipped", [])
                if not isinstance(skipped, list):
                    raise BackupError("Danh sách mục bỏ qua không hợp lệ", 2)
                for name in skipped:
                    relative_path(name)
                snapshot_id = store.begin(run_id, expected)
                send(sys.stdout.buffer, {"ok": True, "snapshot_id": snapshot_id})
                finish = receive(sys.stdin.buffer, store.cfg["TIMEOUT_SECONDS"])
                if finish.get("action") != "finish" or finish.get("transfer_exit") != 0:
                    raise BackupError("Truyền dữ liệu sao lưu chưa hoàn tất", 4)
                result = store.finish(snapshot_id, expected, skipped)
                published = True
            elif operation == "restore":
                path, meta = store.snapshot(snapshot_id)
                selection = relative_path(request.get("path", "."))
                # Verify stored baseline before allowing a transfer; never regenerate it.
                store.verify(snapshot_id)
                manifest, kind = subset(read_json(path / "manifest.json"), selection)
                send(sys.stdout.buffer, {"ok": True, "manifest": manifest, "kind": kind,
                                         "source_verification": meta["verification"]})
                finish = receive(sys.stdin.buffer, store.cfg["TIMEOUT_SECONDS"])
                if finish.get("action") != "finish" or finish.get("verified") is not True:
                    raise BackupError("Máy khách chưa hoàn tất truyền hoặc kiểm tra bản khôi phục", 5)
                result = {"snapshot_id": snapshot_id, "verified": True, "path": selection}
            elif operation == "verify":
                result = store.verify(snapshot_id)
            elif operation == "list-files":
                path, _ = store.snapshot(snapshot_id)
                selection = relative_path(request.get("path", "."))
                manifest, kind = subset(read_json(path / "manifest.json"), selection)
                if kind != "dir":
                    raise BackupError("Hãy chọn một thư mục trong phiên", 2)
                children = [{"name": name, "type": entry["type"]}
                            for name, entry in manifest["entries"].items() if "/" not in name]
                children.sort(key=lambda entry: (entry["type"] != "dir", entry["name"]))
                result = {"path": selection, "entries": children}
            elif operation == "cleanup":
                if type(request.get("apply", False)) is not bool:
                    raise BackupError("Giá trị apply phải là true hoặc false", 2)
                result = store.cleanup(apply=request.get("apply", False))
            elif operation == "history":
                limit = request.get("limit", 100)
                if type(limit) is not int or not 1 <= limit <= 10000:
                    raise BackupError("Số dòng lịch sử phải từ 1 đến 10000", 2)
                result = {"events": history(store.log, limit, request.get("filter_operation"))}
            else:
                # Một bản hỏng không được che mất các bản còn dùng được.
                snapshots, damaged = store.inspect_snapshots()
                result = {"client_id": store.cfg["CLIENT_ID"], "snapshots": snapshots,
                          "latest": snapshots[-1]["snapshot_id"] if snapshots else None,
                          "damaged": [{"name": name, "error": str(error)} for name, error in damaged],
                          "staging": sorted(p.name for p in store.staging.iterdir())}
            if not quiet:
                store.event(run_id, operation, "success", snapshot_id=snapshot_id, published=published)
            send(sys.stdout.buffer, {"ok": True, "result": result})
        except (BackupError, OSError, ValueError) as exc:
            # Nếu ghi nhật ký hoặc gửi phản hồi lỗi sau khi rename thì metadata trên
            # đĩa vẫn là căn cứ. Giữ lại vùng tạm để điều tra sau lỗi.
            if operation == "backup" and snapshot_id and (store.snapshots / check_id(snapshot_id)).is_dir():
                published = True
            try:
                store.event(run_id, operation, "failed", snapshot_id=snapshot_id,
                            published=published, error=describe(exc))
            except (OSError, BackupError) as log_exc:
                print(f"Không ghi được nhật ký: {describe(log_exc)}", file=sys.stderr)
            note = f"; máy chủ đã công bố phiên {snapshot_id}" if published else ""
            raise BackupError(describe(exc) + note,
                              getattr(exc, "code", 1)) from exc


def rsync(store, args):
    direction, snapshot_id, selection_token, *options = args
    check_id(snapshot_id)
    if direction not in ("upload", "download") or not options or options[0] != "--server":
        raise BackupError("Lệnh gọi lớp bọc rsync không hợp lệ", 2)
    remote = "payload" if direction == "upload" else "payload/"
    if len(options) < 3 or options[-2:] != [".", remote]:
        raise BackupError("Đường dẫn rsync từ xa không hợp lệ", 2)
    if ("--sender" in options) != (direction == "download"):
        raise BackupError("Chiều truyền rsync không khớp", 2)
    # Khóa bổ sung được giữ suốt vòng đời tiến trình truyền dữ liệu, kể cả khi
    # kết nối SSH điều khiển (tách riêng) bị ngắt.
    with lock(store.usage_lock):
        store.check()
        if direction == "upload":
            path = checked_path(store.staging / snapshot_id / "payload")
            if not path.is_relative_to(store.staging):
                raise BackupError("Đường dẫn vùng tạm không hợp lệ")
            read_json(path.parent / "run.json")
        else:
            snapshot, _ = store.snapshot(snapshot_id)
            try:
                selection = base64.urlsafe_b64decode(selection_token.encode()).decode("utf-8")
            except (ValueError, UnicodeError) as exc:
                raise BackupError("Lựa chọn khôi phục không hợp lệ", 2) from exc
            relative_path(selection)
            _, kind = subset(read_json(snapshot / "manifest.json"), selection)
            path = checked_path(snapshot / "payload" / selection)
            if not path.is_relative_to(snapshot / "payload"):
                raise BackupError("Lựa chọn khôi phục nằm ngoài dữ liệu của phiên", 2)
            path = str(path if kind == "dir" else path.parent) + "/"
        options[-1] = str(path)
        # Lớp bọc thoát đột ngột không được nhả khóa khi rsync còn chạy:
        # truyền cho tiến trình con một mô tả tệp đang giữ usage lock riêng.
        fd = os.open(store.usage_lock, os.O_RDONLY | os.O_NOFOLLOW)
        import fcntl
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            proc = subprocess.run(["rsync", *options], pass_fds=(fd,), check=False)
            return proc.returncode
        finally:
            os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("command", choices=("init", "session", "rsync"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        store = Store(load_config(args.config, "server"))
        if args.command == "init":
            send(sys.stdout.buffer, store.initialize())
        else:
            store.check()
            if args.command == "rsync":
                if len(args.args) < 6:
                    raise BackupError("Thiếu tham số rsync", 2)
                return rsync(store, args.args)
            session(store)
        return 0
    except (BackupError, OSError, ValueError) as exc:
        if args.command == "session":
            try:
                send(sys.stdout.buffer, {"ok": False, "error": describe(exc), "code": getattr(exc, "code", 1)})
            except (OSError, BackupError):
                # Tránh BrokenPipeError lần nữa khi trình thông dịch tắt.
                fd = os.open(os.devnull, os.O_WRONLY)
                os.dup2(fd, sys.stdout.fileno())
                os.close(fd)
        else:
            print(f"Lỗi: {describe(exc)}", file=sys.stderr)
        return getattr(exc, "code", 1)


if __name__ == "__main__":
    raise SystemExit(main())
