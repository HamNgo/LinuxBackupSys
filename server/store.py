"""Vòng đời kho lưu trữ phía máy chủ. Chỉ gọi khi đang giữ usage lock."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
import shutil
import stat

from common.core import (BackupError, audit, check_id, checked_path, contained,
                         identifier, read_json, sync_dir, timestamp, utcnow, write_json)
from common.manifest import scan, validate, verify


class Store:
    def __init__(self, cfg):
        self.cfg = cfg
        self.root = checked_path(cfg["STORAGE_ROOT"], exists=False)
        if len(self.root.parts) < 3:
            raise BackupError("STORAGE_ROOT phải là thư mục riêng, sâu ít nhất hai cấp dưới /", 2)
        self.client = self.root / cfg["CLIENT_ID"]
        self.snapshots = self.client / "snapshots"
        self.staging = self.client / ".staging"
        self.trash = self.client / ".trash"  # snapshot đang xóa dở
        self.usage_lock = self.client / "usage.lock"
        self.writer_lock = self.client / "writer.lock"
        self.log = self.client / "history.jsonl"

    def initialize(self):
        self._parents_trusted()
        if self.client.exists():
            self.check()
            return {"initialized": True, "client_root": str(self.client), "existing": True}
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._private(self.root)
        self.client.mkdir(mode=0o700)
        self.snapshots.mkdir(mode=0o700)
        self.staging.mkdir(mode=0o700)
        write_json(self.client / "owner.json", {"schema": 1, "client_id": self.cfg["CLIENT_ID"]})
        sync_dir(self.root)
        return {"initialized": True, "client_root": str(self.client), "existing": False}

    @staticmethod
    def _private(path):
        checked_path(path)
        info = path.stat()
        if not stat.S_ISDIR(info.st_mode):
            raise BackupError(f"Cần một thư mục: {path}")
        if os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise BackupError(f"Thư mục kho phải thuộc tài khoản dịch vụ với quyền 0700: {path}")

    def _parents_trusted(self):
        for parent in self.root.parents:
            info = parent.stat()
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise BackupError(f"Người khác có thể sửa thư mục cha của kho: {parent}")

    def check(self):
        self._parents_trusted()
        for path in (self.root, self.client, self.snapshots, self.staging):
            self._private(path)
            if path.stat().st_dev != self.root.stat().st_dev:
                raise BackupError(f"Kho không hỗ trợ hệ thống tệp lồng bên trong: {path}")
        if read_json(self.client / "owner.json") != {"schema": 1, "client_id": self.cfg["CLIENT_ID"]}:
            raise BackupError("Dấu sở hữu kho không khớp với cấu hình này")

    def event(self, run_id, operation, status, **fields):
        audit(self.log, run_id=run_id, client_id=self.cfg["CLIENT_ID"],
              operation=operation, status=status, **fields)

    def snapshot(self, snapshot_id):
        check_id(snapshot_id)
        path = contained(self.snapshots, self.snapshots / snapshot_id)
        if not path.is_dir():
            raise BackupError("Phiên không phải là thư mục")
        meta = read_json(path / "metadata.json")
        if (not isinstance(meta, dict) or meta.get("schema") != 1 or
                meta.get("snapshot_id") != snapshot_id or meta.get("client_id") != self.cfg["CLIENT_ID"] or
                meta.get("publication") != "complete" or meta.get("transfer") != "complete" or
                meta.get("verification") not in ("verified", "skipped")):
            raise BackupError(f"Phiên thiếu thông tin hoàn tất hợp lệ: {snapshot_id}")
        try:
            completed = dt.datetime.fromisoformat(meta["completed_at"])
            if completed.tzinfo is None or completed.utcoffset() != dt.timedelta(0):
                raise ValueError("timestamp must be UTC")
        except (KeyError, TypeError, ValueError) as exc:
            raise BackupError(f"Thời điểm hoàn tất của phiên không hợp lệ: {snapshot_id}") from exc
        contained(path, path / "payload")
        return path, meta

    def inspect_snapshots(self):
        """Trả về (metadata của các bản hợp lệ, danh sách (tên, lỗi) của mục hỏng)."""
        result, damaged = [], []
        for entry in sorted(self.snapshots.iterdir()):
            try:
                _, meta = self.snapshot(entry.name)
            except (BackupError, OSError) as exc:
                damaged.append((entry.name, exc))
            else:
                result.append(meta)
        return sorted(result, key=lambda x: (x["completed_at"], x["snapshot_id"])), damaged

    def list_snapshots(self):
        result, damaged = self.inspect_snapshots()
        # Gặp mục lạ thì dừng dọn dẹp, không đoán nguồn gốc của nó.
        if damaged:
            raise damaged[0][1]
        return result

    def begin(self, run_id, expected):
        check_id(run_id)
        if expected is not None:
            validate(expected)
        snapshot_id = identifier()
        stage = self.staging / snapshot_id
        if (self.snapshots / snapshot_id).exists():
            raise BackupError("Trùng mã phiên")
        stage.mkdir(mode=0o700)  # không dùng exist_ok: không tái sử dụng vùng tạm của lần chạy khác
        (stage / "payload").mkdir(mode=0o700)
        write_json(stage / "run.json", {
            "run_id": run_id, "snapshot_id": snapshot_id, "started_at": timestamp(),
            "client_id": self.cfg["CLIENT_ID"], "state": "transferring",
        })
        return snapshot_id

    def finish(self, snapshot_id, expected, skipped=()):
        stage = contained(self.staging, self.staging / check_id(snapshot_id))
        run = read_json(stage / "run.json")
        manifest = scan(stage / "payload")
        if expected is not None and manifest != validate(expected):
            raise BackupError("Dữ liệu nhận được khác với nguồn trước khi truyền", 5)
        write_json(stage / "manifest.json", manifest)
        meta = {
            "schema": 1, "snapshot_id": snapshot_id, "client_id": self.cfg["CLIENT_ID"],
            "run_id": run["run_id"], "started_at": run["started_at"], "completed_at": timestamp(),
            "transfer": "complete", "verification": "verified" if expected is not None else "skipped",
            "publication": "complete", "files": sum(e["type"] == "file" for e in manifest["entries"].values()),
            "bytes": sum(e.get("size", 0) for e in manifest["entries"].values()),
        }
        if skipped:
            meta["skipped"] = list(skipped)  # symlink không có trong bản sao này
        # Ghi hẳn dữ liệu nhận được xuống đĩa trước khi công bố. Không sửa bản đã hoàn tất.
        for base, dirs, files in os.walk(stage / "payload", topdown=False):
            for name in files:
                with (Path(base) / name).open("rb") as handle:
                    os.fsync(handle.fileno())
            sync_dir(base)
        write_json(stage / "metadata.json", meta)
        destination = self.snapshots / snapshot_id
        checked_path(destination, exists=False)
        if destination.exists():
            raise BackupError("Trùng mã phiên khi công bố")
        os.rename(stage, destination)
        sync_dir(self.snapshots)
        sync_dir(self.staging)
        return meta

    def verify(self, snapshot_id):
        path, meta = self.snapshot(snapshot_id)
        result = verify(path / "payload", read_json(path / "manifest.json"))
        return {"snapshot_id": snapshot_id, "source_verification": meta["verification"], **result}

    def cleanup(self, *, apply=False, now=None):
        now = now or utcnow()
        snapshots = self.list_snapshots()
        newest = snapshots[-1]["snapshot_id"] if snapshots else None
        cutoff = now - dt.timedelta(days=self.cfg["RETENTION_DAYS"])
        decisions = []
        for meta in snapshots:
            snapshot_id = meta["snapshot_id"]
            expired = dt.datetime.fromisoformat(meta["completed_at"]) < cutoff
            remove = expired and snapshot_id != newest
            reason = "newest-successful" if snapshot_id == newest else "expired" if expired else "within-retention"
            decisions.append({"snapshot_id": snapshot_id, "completed_at": meta["completed_at"],
                              "path": str(self.snapshots / snapshot_id), "action": "delete" if remove else "keep",
                              "reason": reason, "deleted": False})
        uploads = self._stale_uploads(cutoff)
        # Kiểm tra mọi ứng viên trước khi xóa. Từ chối điểm mount lồng và symlink.
        if apply:
            self._purge_trash()
            for upload in uploads:
                if upload["action"] == "delete":
                    self._check_deletion_tree(self.staging / upload["snapshot_id"], self.staging)
            for decision in decisions:
                if decision["action"] == "delete":
                    path, _ = self.snapshot(decision["snapshot_id"])
                    self._check_deletion_tree(path)
            for decision in decisions:
                if decision["action"] != "delete":
                    continue
                self.check()
                path, _ = self.snapshot(decision["snapshot_id"])
                self._check_deletion_tree(path)
                self._discard(path)
                decision["deleted"] = True
                self.event(decision["snapshot_id"], "cleanup-delete", "success", snapshot_id=decision["snapshot_id"])
        if apply:
            for upload in uploads:
                if upload["action"] != "delete":
                    continue
                self.check()
                path = self.staging / upload["snapshot_id"]
                self._check_deletion_tree(path, self.staging)
                self._discard(path)
                upload["deleted"] = True
                self.event(upload["snapshot_id"], "cleanup-staging", "success", snapshot_id=upload["snapshot_id"])
        return {"dry_run": not apply, "retention_days": self.cfg["RETENTION_DAYS"],
                "cutoff": cutoff.isoformat(), "decisions": decisions, "uploads": uploads}

    def _stale_uploads(self, cutoff):
        """Các lần tải lên chưa hoàn tất.

        Dọn dẹp giữ usage lock độc quyền nên lúc này không còn lần truyền nào đang
        chạy. Chỉ xóa bản đã quá thời hạn lưu; mục không đọc được thì giữ lại.
        """
        uploads = []
        for path in sorted(self.staging.iterdir()):
            try:
                check_id(path.name)
                started = dt.datetime.fromisoformat(read_json(path / "run.json")["started_at"])
                expired = started < cutoff
            except (BackupError, OSError, ValueError, KeyError, TypeError):
                started, expired, reason = None, False, "unreadable"
            else:
                reason = "abandoned" if expired else "within-retention"
            uploads.append({"snapshot_id": path.name, "started_at": started.isoformat() if started else None,
                            "action": "delete" if expired else "keep", "reason": reason, "deleted": False})
        return uploads

    def _discard(self, path):
        # Đưa ra khỏi chỗ cũ bằng một thao tác rename rồi mới xóa. Nếu bị ngắt giữa
        # chừng, không còn bản xóa dở nằm lẫn với dữ liệu khác.
        self.trash.mkdir(mode=0o700, exist_ok=True)
        self._private(self.trash)
        doomed = self.trash / path.name
        source = path.parent
        os.rename(path, doomed)
        sync_dir(source)
        sync_dir(self.trash)
        self._remove_tree(doomed)

    def _purge_trash(self):
        """Xóa nốt những bản mà lần dọn trước bỏ dở."""
        if not self.trash.exists():
            return
        self._private(self.trash)
        for path in sorted(self.trash.iterdir()):
            check_id(path.name)
            self._check_deletion_tree(path, self.trash)
            self._remove_tree(path)

    def _remove_tree(self, path):
        # Chủ sở hữu vẫn xóa được thư mục nguồn chỉ đọc. Chỉ đổi quyền thư mục
        # nằm trong bản đang xóa.
        for base, dirs, files in os.walk(path):
            os.chmod(base, os.stat(base).st_mode | 0o700)
        shutil.rmtree(path)
        sync_dir(path.parent)

    def _check_deletion_tree(self, path, root=None):
        contained(root or self.snapshots, path)
        # Chỉ dùng st_dev/ismount sẽ bỏ sót bind mount cùng hệ thống tệp.
        # mountinfo mã hóa bát phân dấu cách, tab, xuống dòng và dấu gạch chéo ngược.
        import re
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            encoded = line.split()[4]
            decoded = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), encoded)
            mount = Path(decoded)
            if mount == path or mount.is_relative_to(path):
                raise BackupError(f"Không dọn khi có điểm mount lồng bên trong: {mount}")
        if path.stat().st_uid != os.geteuid():
            raise BackupError("Không xóa phiên thuộc người dùng khác")
        def failed(error):
            raise error
        for base, dirs, files in os.walk(path, followlinks=False, onerror=failed):
            for entry in [Path(base), *(Path(base) / name for name in dirs + files)]:
                checked_path(entry)
                info = entry.lstat()
                if info.st_dev != self.root.stat().st_dev or os.path.ismount(entry):
                    raise BackupError(f"Không dọn khi có điểm mount lồng bên trong: {entry}")
                if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                    raise BackupError(f"Không dọn khi có đối tượng lạ: {entry}")
