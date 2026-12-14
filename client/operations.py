"""Luồng xử lý phía máy khách và kiểm tra cục bộ dữ liệu đã khôi phục."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tempfile

from common.core import (BackupError, audit, checked_path, describe, identifier, is_read_only, machine_id, overlap,
                         relative_path, sync_dir)
from common.manifest import scan, verify
from client.transport import SSHTransport


def move_entries(stage, destination):
    """Chuyển nội dung vùng tạm sang đích, kể cả khi có thư mục chỉ đọc."""
    # rsync giữ nguyên quyền của nguồn nên chính vùng tạm cũng có thể chỉ đọc.
    os.chmod(stage, 0o700)
    for entry in list(stage.iterdir()):
        mode = stat.S_IMODE(entry.lstat().st_mode)
        # Tài khoản thường không chuyển được thư mục thiếu quyền ghi sang thư
        # mục cha khác: cấp quyền tạm thời rồi trả lại đúng quyền cũ.
        locked = entry.is_dir() and not mode & stat.S_IWUSR
        if locked:
            os.chmod(entry, mode | stat.S_IWUSR)
        os.rename(entry, destination / entry.name)
        if locked:
            os.chmod(destination / entry.name, mode)


class Client:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.transport = transport or SSHTransport(cfg)

    def execute(self, operation, **options):
        run_id = identifier()
        request = {"operation": operation, "run_id": run_id, "client_id": self.cfg["CLIENT_ID"],
                   "machine_id": machine_id(), **options}
        log = self.cfg["LOG_FILE"]
        stage = None
        destination = None
        published = False
        snapshot_id = options.get("snapshot_id")
        quiet = is_read_only(operation, options.get("apply"))
        if not quiet:
            audit(log, run_id=run_id, operation=operation, status="started", client_id=self.cfg["CLIENT_ID"])
        try:
            if operation == "backup":
                source = checked_path(self.cfg["BACKUP_SOURCE"])
                request["local_path"] = str(source)
                # Vẫn quét khi tắt đối chiếu với nguồn: loại tệp không hỗ trợ
                # không được phép biến mất âm thầm vì rsync bỏ qua.
                skipped = [] if self.cfg.get("SKIP_SYMLINKS") else None
                manifest = scan(source, skipped)
                if skipped:
                    request["skipped"] = skipped
                request["manifest"] = manifest if self.cfg["VERIFY_CHECKSUM"] else None
            elif operation == "restore":
                relative_path(options.get("path", "."))
                target = options.pop("destination", None)
                request.pop("destination", None)
                if target is None:
                    target = str(Path(self.cfg["RESTORE_ROOT"]) / (str(options["snapshot_id"]) + "-" + run_id))
                destination = checked_path(target, exists=False)
                request["local_path"] = str(destination)
                source = checked_path(self.cfg["BACKUP_SOURCE"], exists=False)
                if overlap(destination, source):
                    raise BackupError("Đích khôi phục phải tách biệt với BACKUP_SOURCE", 2)
                if destination.exists():
                    raise BackupError("Thư mục đích đã tồn tại, hãy chọn thư mục mới", 2)
                # Thư mục cha phải tồn tại sẵn, không tự tạo cây thư mục tùy ý.
                parent = checked_path(destination.parent)
                if not parent.is_dir():
                    raise BackupError("Thư mục cha của đích không phải là thư mục", 2)
            with self.transport.session() as session:
                session.send(request)
                first = session.receive()
                if operation == "backup":
                    snapshot_id = first["snapshot_id"]
                    self.transport.transfer("upload", snapshot_id, source)
                    # Đã yêu cầu máy chủ công bố thì việc mất phản hồi không chứng
                    # minh được là chưa có snapshot nào được công bố.
                    published = "unknown"
                    session.send({"action": "finish", "transfer_exit": 0})
                    result = session.receive()["result"]
                    published = True
                    if request.get("skipped"):
                        result = result | {"skipped": request["skipped"]}
                elif operation == "restore":
                    stage = Path(tempfile.mkdtemp(prefix=".restore-" + run_id + "-", dir=parent))
                    self.transport.transfer("download", options["snapshot_id"], stage,
                                            options.get("path", "."), kind=first["kind"])
                    verify(stage, first["manifest"])
                    checked_path(destination, exists=False)
                    if destination.exists():
                        raise BackupError("Thư mục đích xuất hiện trong lúc truyền, không ghi đè", 2)
                    # Giữ chỗ đích bằng cách tạo độc quyền rồi mới chuyển dữ liệu vào,
                    # vì os.rename có thể thay thế một thư mục rỗng đã có.
                    destination.mkdir(mode=0o700)
                    published = "partial"
                    move_entries(stage, destination)
                    stage.rmdir()
                    sync_dir(destination)
                    sync_dir(destination.parent)
                    published = True
                    session.send({"action": "finish", "verified": True})
                    result = session.receive()["result"] | {"destination": str(destination),
                                                           "source_verification": first["source_verification"]}
                else:
                    result = first["result"]
            if not quiet:
                audit(log, run_id=run_id, operation=operation, status="success", client_id=self.cfg["CLIENT_ID"],
                      published=published, result=result)
            return result
        except (BackupError, OSError, ValueError, KeyError) as exc:
            message = describe(exc)
            details = {"error": message, "published": published,
                       "snapshot_id": snapshot_id,
                       "restore_staging": str(stage) if stage else None,
                       "destination": str(destination) if destination else None}
            try:
                audit(log, run_id=run_id, operation=operation, status="failed",
                      client_id=self.cfg["CLIENT_ID"], **details)
            except (BackupError, OSError) as log_exc:
                message += f"; đồng thời không ghi được nhật ký: {describe(log_exc)}"
            if operation in ("backup", "restore"):
                if snapshot_id:
                    message += f"; phiên: {snapshot_id}"
                state = {True: "có", False: "không", "unknown": "chưa rõ", "partial": "một phần"}[published]
                message += f"; công bố: {state}"
            if stage:
                message += f"; vùng tạm: {stage}; đích: {destination}"
            raise BackupError(message, getattr(exc, "code", 1)) from exc
