"""Durable, company-scoped receipts for native Mac recovery exports.

A worker holds one advisory lock across all stdio clients. Polling never starts
work. A disconnected client can recover the outcome without creating a second
archive. A killed worker can never leave a lock that looks live indefinitely.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from threading import Thread
import time

from app import __version__
from app.portfolio.private_files import private_text
from app.portfolio.recovery_kit import (
    BackupError,
    build,
    private_folder,
    require,
)


def _sync_folder(folder):
    # A durable completion receipt must not precede publication of its files.
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(path, receipt):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(receipt, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        _sync_folder(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _receipt(path):
    # An atomic stage update can unlink the previous descriptor between
    # open and fstat. Reopen the receipt, keeping every private file check.
    for attempt in range(3):
        try:
            payload = private_text(path)
            break
        except ValueError:
            if attempt == 2:
                raise
    return json.loads(payload)


def _lock(path, create):
    import fcntl

    flags = (
        os.O_NOFOLLOW
        | os.O_NONBLOCK
        | (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
    )
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077,
            "Check local recovery lock permissions.",
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        return fd
    except BaseException:
        os.close(fd)
        raise


def _publish(temporary, target):
    # Same-volume link is atomic and fails instead of overwriting a previous file.
    with temporary.open("rb") as stream:
        os.fsync(stream.fileno())
    os.link(temporary, target, follow_symlinks=False)


def _private_regular(info):
    return (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and not info.st_mode & 0o077
    )


def _archive_matches(path, size, checksum):
    # Hash one verified descriptor. A path replaced while a large backup is
    # being checked must not get the old archive's successful receipt.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            start = os.fstat(fd)
            if not _private_regular(start) or start.st_size != size:
                return False
            with os.fdopen(fd, "rb", closefd=False) as stream:
                if file_digest(stream, "sha256").hexdigest() != checksum:
                    return False
            end = path.lstat()
            return (
                _private_regular(end)
                and os.path.samestat(start, end)
                and start.st_size == end.st_size
                and start.st_mtime_ns == end.st_mtime_ns
                and start.st_ctime_ns == end.st_ctime_ns
            )
        finally:
            os.close(fd)
    except OSError:
        return False


def _password_location(path):
    # The password can have been saved and removed. Never read it to poll.
    try:
        private_folder(path.parent)
        return str(path) if _private_regular(path.lstat()) else None
    except (BackupError, OSError):
        return None


@dataclass(frozen=True)
class NativeRecovery:
    root: Path
    database: Path
    credential: Path
    executable: Path

    @property
    def archives(self):
        return self.root / "Recovery Backups"

    @property
    def passwords(self):
        return self.root / "Recovery Passwords"

    def __call__(self, key, identity, start, wait):
        try:
            connection = identity["connection"]
            binding = identity["expected_connection"]
            session = binding["company_session_id"]
            binary = binding["executable_sha256"]
            manifest = connection["build"]["manifest"]
            require(
                connection["company_file"] == self.database.name
                and connection["company_session_id"] == session
                and session
                and connection["database_engine"] == "sqlite"
                and connection["app_version"] == __version__
                and connection["build"]["executable_sha256"] == binary
                and manifest["dirty"] is False,
                "Reconnect BBRE and confirm the selected company and build.",
            )
            private_folder(self.root)
            request = sha256(
                json.dumps([self.database.name, session, key]).encode()
            ).hexdigest()
            folder = self.root / "Recovery Jobs"
            if not start and not folder.exists():
                return {"status": "not_found"}
            private_folder(folder, create=start)
            receipt = folder / (request + ".json")
            lock = folder / "active"
            if start:
                return self._start(
                    receipt, lock, session, binary, manifest["source_commit"]
                )
            end = time.monotonic() + wait
            while True:
                result = self._status(receipt, lock)
                remaining = end - time.monotonic()
                if result["status"] != "running" or remaining <= 0:
                    return result
                time.sleep(min(0.5, remaining))
        except BackupError as exc:
            return {"status": "rejected", "detail": str(exc)}
        except Exception:
            return {
                "status": "unavailable",
                "detail": "Check the Mac installation and private recovery folders. Check status with the same key before retrying.",
            }

    def _status(self, receipt, lock):
        if not receipt.exists():
            return {"status": "not_found"}
        result = _receipt(receipt)
        if result["status"] == "running":
            fd = _lock(lock, False)
            if fd is not None:
                os.close(fd)
                live = False
            else:
                live = private_text(lock) == receipt.stem
            if not live:
                # This job can finish and hand the lock to a different key
                # between the first receipt read and the ownership check.
                result = _receipt(receipt)
            if result["status"] == "running" and not live:
                return {
                    "status": "interrupted",
                    "detail": "Check local recovery folders for an existing pair before starting a new backup key.",
                }
        if result["status"] == "completed":
            name = result.pop("name")
            require(
                re.fullmatch("BBRE-Recovery-[0-9]{8}-[0-9]{6}Z-[a-f0-9]{12}", name),
                "Check recovery receipt.",
            )
            private_folder(self.archives)
            archive = self.archives / (name + ".zip")
            password = self.passwords / (name + ".txt")
            if not _archive_matches(archive, result["archive_bytes"], result["sha256"]):
                return {
                    "status": "archive_unavailable",
                    "sha256": result["sha256"],
                    "detail": "Check the saved archive, its checksum and owner-only permissions.",
                }
            result.update(
                archive_path=str(archive),
                password_path=_password_location(password),
                guidance="Store the password separately in a password manager. Never send the password or store it with the ZIP. Save an off-device copy of the ZIP and its SHA-256.",
            )
        return result

    def _start(self, receipt, lock, session, binary, commit):
        if receipt.exists():
            return self._status(receipt, lock)
        fd = _lock(lock, True)
        if fd is None:
            return (
                self._status(receipt, lock)
                if receipt.exists()
                else {
                    "status": "busy",
                    "detail": "Another recovery backup is running. Retry this same key later.",
                }
            )
        try:
            if receipt.exists():
                return self._status(receipt, lock)
            for directory in (self.archives, self.passwords):
                private_folder(directory, create=True)
            _sync_folder(self.root)
            os.ftruncate(fd, 0)
            os.write(fd, receipt.stem.encode())
            result = {"status": "running", "stage": "starting"}
            _save(receipt, result)
            Thread(
                target=self._worker,
                args=(fd, receipt, session, binary, commit),
                daemon=False,
            ).start()
            fd = None  # The worker now owns the lock.
            return result
        finally:
            if fd is not None:
                os.close(fd)

    def _worker(self, fd, receipt, session, binary, commit):
        stage = "starting"
        published = False

        def update(value):
            nonlocal stage
            stage = value
            _save(receipt, {"status": "running", "stage": value})

        try:
            name = datetime.now(timezone.utc).strftime(
                "BBRE-Recovery-%Y%m%d-%H%M%SZ-"
            ) + secrets.token_hex(6)
            archive = self.archives / (name + ".zip")
            password = self.passwords / (name + ".txt")
            with tempfile.TemporaryDirectory(
                dir=self.archives
            ) as tmp, tempfile.TemporaryDirectory(dir=self.passwords) as keys:
                pending = Path(tmp) / "archive.part"
                pending.touch(mode=0o600, exist_ok=False)
                secret = Path(keys) / "password.part"
                with secret.open("xb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(secrets.token_urlsafe(32).encode() + b"\n")
                result = build(
                    self,
                    session,
                    binary,
                    commit,
                    pending,
                    private_text(secret).strip().encode(),
                    update,
                )
                update("publishing")
                _publish(secret, password)
                try:
                    _publish(pending, archive)
                    published = True
                except BaseException:
                    password.unlink()
                    raise
            # Drop the staging links before reporting successful publication.
            _sync_folder(self.passwords)
            _sync_folder(self.archives)
            _save(receipt, {"status": "completed", "name": name, **result})
        except Exception as exc:
            if published:
                # Both files exist. Keep completed or interrupted status even
                # if receipt persistence or staging cleanup was interrupted.
                return
            detail = (
                str(exc)
                if isinstance(exc, BackupError)
                else "Check free space, file permissions and the Mac build. Use a new key after fixing the problem."
            )
            try:
                _save(receipt, {"status": "failed", "stage": stage, "detail": detail})
            except OSError:
                pass  # A full volume leaves a detectable interrupted job.
        finally:
            os.close(fd)
