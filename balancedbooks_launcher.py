"""BalancedBooksRE native Mac entry point, isolated from upstream company files."""

import argparse
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time


def company_paths(data_dir, filename=None):
    """Keep every company's database and AI credential separate."""
    if filename is None or filename == "portfolio.db":
        database = data_dir / "portfolio.db"
        credential = data_dir / "ai-connection.token"
        if database.is_symlink() or (credential.exists() and not database.is_file()):
            raise ValueError(
                "The original company file is missing or is a symbolic link"
            )
        return database, credential, 3188
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.db", filename):
        raise ValueError("Invalid company filename")
    path = data_dir / "companies" / filename
    if not path.is_file() or path.is_symlink():
        raise ValueError("Company file does not exist")
    port = 10000 + int(hashlib.sha256(filename.encode()).hexdigest()[:8], 16) % 40000
    return path, data_dir / "companies" / (filename + ".token"), port


def selected_company(data_dir):
    marker = data_dir / "active-company.json"
    if marker.exists():
        filename = json.loads(marker.read_text())["file"]
        company_paths(data_dir, filename)
        return filename
    # Older installations can have the picker registry but no native marker.
    # Only an explicit selection identifies a named book. Never silently
    # initialize an empty original company beside existing named books.
    original, _, _ = company_paths(data_dir)
    if original.is_file():
        return original.name
    registry = data_dir / "companies.json"
    if registry.is_file():
        saved = json.loads(registry.read_text(encoding="utf-8-sig"))
        last = saved.get("last_opened")
        registered = {entry["file"] for entry in saved.get("companies", [])}
        if last and last in registered:
            path, _, _ = company_paths(data_dir, last)
            if path.is_file():
                return last
        if registered:
            raise ValueError(
                "Choose an existing registered company with --company-file"
            )
    if any((data_dir / "companies").glob("*.db")):
        raise ValueError("Choose an existing company with --company-file")
    return original.name


def prepare(data_dir, filename=None):
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(data_dir, 0o700)
    # This serializes setup only. Listener ownership after setup remains a
    # separate lifecycle concern; never hold this lock across server.run().
    with _startup_lock(data_dir):
        return _prepare_locked(data_dir, filename)


@contextmanager
def _startup_lock(data_dir):
    if os.name != "posix":
        raise RuntimeError("Native BalancedBooksRE setup requires macOS/POSIX locking")
    import fcntl

    fd = os.open(
        data_dir / ".native-setup.lock",
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise RuntimeError("Native setup lock must be a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # Releases the lock even after an interrupted setup.


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_create(path, contents):
    """Publish a complete private file without replacing an existing name."""
    fd, temporary = tempfile.mkstemp(prefix=".native-", dir=path.parent)
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)  # Atomic publication with no overwrite.
    finally:
        temporary.unlink(missing_ok=True)
    # Persist the final, single-link state expected by the credential reader.
    _sync_directory(path.parent)


def _private_text(path):
    from app.portfolio.private_files import private_text

    try:
        return private_text(
            path,
            limit=1024 * 1024 if path.name == "settings.env" else 4096,
            tighten=True,
        )
    except ValueError as exc:
        raise RuntimeError(
            "Cannot read the private native settings or credential file"
        ) from exc


@contextmanager
def _private_log(path, *, append=False):
    """Keep diagnostic files private even under a permissive process umask."""
    fd = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK,
        0o600,
    )
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
        ):
            raise RuntimeError("A native log must be a private regular file")
        os.fchmod(fd, 0o600)
        if not append:
            os.ftruncate(fd, 0)
        with os.fdopen(fd, "a", encoding="utf-8", closefd=False) as stream:
            yield stream
    finally:
        os.close(fd)


def _ensure_settings(env):
    from io import StringIO
    from dotenv import dotenv_values

    if not env.exists():
        _atomic_create(
            env,
            "PAYROLL_ENCRYPTION_SECRET="
            + secrets.token_hex(32)
            + "\nSESSION_SECRET_KEY="
            + secrets.token_hex(32)
            + "\n",
        )
    settings = dotenv_values(stream=StringIO(_private_text(env)))
    if not all(
        settings.get(key) for key in ("PAYROLL_ENCRYPTION_SECRET", "SESSION_SECRET_KEY")
    ):
        raise RuntimeError(
            "Native settings are incomplete; restore the existing settings.env backup. Secrets were not replaced."
        )


def _prepare_locked(data_dir, filename):
    from app import __version__

    env = data_dir / "settings.env"
    _ensure_settings(env)
    database, token_path, _ = company_paths(data_dir, filename)
    os.environ.update(
        SLOWBOOKS_DATA_DIR=str(data_dir),
        SLOWBOOKS_ENV_FILE=str(env),
        DATABASE_URL="sqlite:///" + str(database),
        APP_DEBUG="true",
        FORCE_HTTPS="false",
        APP_HOST="127.0.0.1",
        SLOWBOOKS_DESKTOP="1",
        # Upstream installers cannot open the BBRE portfolio schema.
        SLOWBOOKS_UPDATE_CHECK="0",
        APP_VERSION=__version__,
    )
    from dotenv import load_dotenv

    load_dotenv(env)
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.attributes["database_url"] = os.environ["DATABASE_URL"]
    command.upgrade(cfg, "head")
    ensure_company_identity()
    _ensure_local_token_locked(token_path)
    return root


def ensure_company_identity():
    """Initialize the existing session identity before either native entry point.

    Token-only companies may never have opened a browser session. Serialize
    first creation so two local launchers cannot assign competing identities.
    Existing companies retain their exact identity and all other settings.
    """
    from sqlalchemy import text
    from app.database import SessionLocal
    from app.models.settings import Settings
    from app.services.auth import COMPANY_SESSION_SETTING

    # A second desktop or MCP process normally only needs the existing identity.
    # A concurrent import may own SQLite's writer slot for several seconds.
    with SessionLocal() as reader:
        existing = (
            reader.query(Settings.value).filter_by(key=COMPANY_SESSION_SETTING).scalar()
        )
        if existing:
            return existing
    with SessionLocal() as db:
        db.execute(text("BEGIN IMMEDIATE"))
        row = db.query(Settings).filter_by(key=COMPANY_SESSION_SETTING).first()
        if row is None:
            row = Settings(key=COMPANY_SESSION_SETTING, value=secrets.token_hex(16))
            db.add(row)
        elif not row.value:
            row.value = secrets.token_hex(16)
        identity = row.value
        db.commit()
        return identity


def ensure_local_token(path):
    """Authorize the same macOS user's local Codex adapter without exposing a secret."""
    path = Path(path)
    data_dir = path.parent.parent if path.parent.name == "companies" else path.parent
    with _startup_lock(data_dir):
        _ensure_local_token_locked(path)


def _pending_secret(path):
    try:
        pending = json.loads(_private_text(path))
        secret = pending["secret"]
        if pending["version"] != 1 or not re.fullmatch(
            r"sbp_[A-Za-z0-9_-]{43}", secret
        ):
            raise ValueError("Invalid issuance record")
        return secret
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError(
            "Interrupted native credential issuance is invalid; restore or review its pending file. No token was replaced."
        ) from error


def _remove_pending(path):
    path.unlink()
    _sync_directory(path.parent)


def _ensure_local_token_locked(path):
    from app.database import SessionLocal
    from app.models.api_tokens import ApiToken
    from app.services.api_token_service import generate_token, hash_token
    from app.services.audit import register_audit_hooks

    pending = path.with_name(path.name + ".pending")
    if path.exists():
        secret = _private_text(path).strip()
        if not re.fullmatch(r"sbp_[A-Za-z0-9_-]{43}", secret):
            raise RuntimeError(
                "Existing native credential is incomplete; restore its backup. No token was replaced."
            )
        if pending.exists():
            if _pending_secret(pending) != secret:
                raise RuntimeError(
                    "Pending issuance conflicts with the existing native credential. No token was replaced."
                )
            _remove_pending(pending)
        # An existing secret is never rotated or reactivated, including after
        # revocation. Preserve its exact bytes (even a trailing newline).
        return
    register_audit_hooks(SessionLocal)
    with SessionLocal() as db:
        label = "BalancedBooksRE local Codex"
        row = db.query(ApiToken).filter_by(label=label).first()
        if not pending.exists():
            if row is not None:
                raise RuntimeError(
                    "The native token exists in this company's database but its secret is missing. Restore the credential backup or rotate it explicitly; startup will not replace it."
                )
            # Durable intent precedes the database commit. A crash at either
            # side of commit can resume only this exact newly generated secret.
            _atomic_create(
                pending, json.dumps({"version": 1, "secret": generate_token()})
            )
        secret = _pending_secret(pending)
        token_hash = hash_token(secret)
        matching_hash = db.query(ApiToken).filter_by(token_hash=token_hash).first()
        if row is not None:
            if row.token_hash != token_hash or not row.is_active:
                raise RuntimeError(
                    "Pending native issuance conflicts with an existing or revoked token. No token was changed."
                )
            # A lost commit acknowledgment is recoverable. Preserve all current
            # role/metadata; an administrator may have changed them since commit.
        elif matching_hash is not None:
            raise RuntimeError(
                "Pending native issuance belongs to another token. No token was changed."
            )
        else:
            db.add(
                ApiToken(
                    label=label,
                    token_hash=token_hash,
                    token_hint=secret[:10],
                    role="bookkeeper",
                    is_active=True,
                    created_by="local-mac-setup",
                )
            )
            db.commit()
        _atomic_create(path, secret)
        _remove_pending(pending)


def _binary_revision():
    # Save this before handling requests. An old stdio adapter must not open
    # a new database listener after an in-place desktop upgrade.
    info = os.stat(sys.executable if getattr(sys, "frozen", False) else __file__)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _receipt(token_path, port):
    return token_path.with_name(f".{token_path.name}.{port}.listener")


def _instance_tag(token_path, instance):
    # No credential is in the receipt or in the public liveness response.
    # Binding to the resolved location also distinguishes copies of one book.
    return hashlib.sha256(
        json.dumps([str(token_path.resolve()), _binary_revision(), instance]).encode()
    ).hexdigest()


def _listener_proof(secret, tag, challenge):
    """Keyed proof of this startup, bound to the book, build and fresh nonce."""
    return hmac.digest(
        secret, f"BBRE-native-v1:{tag}:{challenge}".encode("ascii"), "sha256"
    ).hex()


def _verify_listener(connection, token_path):
    from app import __version__
    from app.portfolio.private_files import private_text

    challenge = secrets.token_hex(32)
    connection.request("GET", "/health", headers={"X-BBRE-Challenge": challenge})
    response = connection.getresponse()
    if response.status == 200:
        data = response.read(1025)
        health = json.loads(data) if len(data) <= 1024 else None
        if (
            isinstance(health, dict)
            and health.get("status") == "ok"
            and health.get("version") == __version__
            and isinstance(health.get("native_listener"), str)
            and re.fullmatch("[0-9a-f]{32}", health["native_listener"])
            and isinstance(health.get("native_proof"), str)
            and re.fullmatch("[0-9a-f]{64}", health["native_proof"])
            and connection.sock is not None
        ):
            receipt = _receipt(token_path, connection.port)
            try:
                marker = private_text(receipt, limit=64)
            except ValueError:
                marker = ""
            if re.fullmatch("[0-9a-f]{64}", marker):
                tag = _instance_tag(token_path, health["native_listener"])
                expected = _listener_proof(bytes.fromhex(marker), tag, challenge)
                if hmac.compare_digest(health["native_proof"], expected):
                    # Pin the same verified socket for the authenticated request.
                    connection.auto_open = False
                    return
    raise RuntimeError(
        "The local port belongs to a different company or build. Reconnect BalancedBooksRE."
    )


def _listener_present(port, token_path, timeout=5):
    """Only an explicit refusal means this port is available for a new owner."""
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        _verify_listener(connection, token_path)
        return True
    except ConnectionRefusedError:
        return False
    finally:
        connection.close()


def matching_server(port, token_path):
    """Check native listener identity before offering a company credential."""
    import http.client

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        _verify_listener(connection, token_path)
        connection.request(
            "GET",
            "/api/portfolio/context?projection=identity",
            headers={"Authorization": "Bearer " + _private_text(token_path).strip()},
        )
        response = connection.getresponse()
        expected = (
            "portfolio.db"
            if token_path.name == "ai-connection.token"
            else token_path.name.removesuffix(".token")
        )
        data = json.loads(response.read()) if response.status == 200 else {}
        return (
            data.get("product") == "BalancedBooksRE"
            and data.get("connection", {}).get("company_file") == expected
        )
    except (http.client.HTTPException, OSError, ValueError, RuntimeError):
        return False
    finally:
        connection.close()


class NativeListener:
    """One verified HTTP service per book, shared by desktop and stdio clients."""

    def __init__(self, data_dir, filename, port):
        self.data_dir = data_dir
        self.filename = filename
        _, self.credential, self.port = company_paths(data_dir, filename)
        self.port = port or self.port
        self.revision = _binary_revision()
        self.server = self.thread = None
        self.lock = threading.Lock()
        self.closed = False

    def _current(self):
        if self.closed or self.revision != _binary_revision():
            raise RuntimeError(
                "The application changed. Start a new BalancedBooksRE session."
            )

    def ensure(self):
        self.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.data_dir, 0o700)
        # Serialize the probe through readiness, never the listener lifetime.
        with self.lock, _startup_lock(self.data_dir):
            self._current()
            if _listener_present(self.port, self.credential):
                return
            if self.thread and self.thread.is_alive():
                raise RuntimeError(
                    "The local accounting service is still shutting down."
                )
            _prepare_locked(self.data_dir, self.filename)
            os.environ["APP_PORT"] = str(self.port)
            import uvicorn
            from app.main import app

            instance = secrets.token_hex(16)
            # A separate, short-lived key per listener. No API token, local
            # path or stable secret is needed on the public health endpoint.
            proof_key = secrets.token_bytes(32)
            tag = _instance_tag(self.credential, instance)
            app.state.native_listener = instance
            app.state.native_proof = lambda nonce: _listener_proof(
                proof_key, tag, nonce
            )
            self.server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=self.port,
                    log_level="info",
                    access_log=False,
                )
            )
            self.thread = threading.Thread(target=self.server.run, daemon=True)
            self.thread.start()
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    if not self.thread.is_alive():
                        raise RuntimeError(
                            "The local accounting service could not start."
                        )
                    if self.server.started:
                        marker = _receipt(self.credential, self.port)
                        temporary = marker.with_name(".listener-" + instance)
                        _atomic_create(temporary, proof_key.hex())
                        try:
                            temporary.replace(marker)
                        finally:
                            temporary.unlink(missing_ok=True)
                        return
                    self.thread.join(timeout=0.01)
                raise RuntimeError("The local accounting service did not become ready.")
            except BaseException:
                self.server.should_exit = True
                self.thread.join(timeout=15)
                raise

    def connect(self, connection):
        """Only a failed preflight can elect a new owner. Never replay a tool."""
        import http.client

        self._current()
        if connection.host != "127.0.0.1" or connection.port != self.port:
            raise RuntimeError("Unexpected local service address")
        # Readiness is a small local probe, independent of multi-minute
        # accounting reads. Restore the tool timeout on the *same* socket.
        timeout = getattr(connection, "timeout", None)
        if isinstance(timeout, (int, float)):
            connection.timeout = min(timeout, 5)
        try:
            _verify_listener(connection, self.credential)
        except (ConnectionError, http.client.HTTPException, RuntimeError, ValueError):
            connection.close()
            self.ensure()
            _verify_listener(connection, self.credential)
        self._current()
        if isinstance(timeout, (int, float)):
            connection.timeout = timeout
            connection.sock.settimeout(timeout)

    def close(self):
        with self.lock:
            self.closed = True
            if self.thread:
                self.server.should_exit = True
                self.thread.join(timeout=15)


class _DesktopServices:
    """Keep the visible company's service available after its MCP owner exits.

    The desktop may already have imported the application for another book.
    A replacement always runs in its own process, with the normal startup lock
    and company selection. No browser navigation or request is replayed.
    """

    def __init__(self, listener, desktop):
        self.listener = listener
        self.desktop = desktop
        self.data_dir = listener.data_dir
        self.active = listener.filename
        self.children = {}
        self.lock = threading.Lock()
        self.stopped = threading.Event()
        self.watcher = threading.Thread(target=self._watch, daemon=True)

    def _paths(self, filename):
        database, credential, port = company_paths(self.data_dir, filename)
        if filename == self.listener.filename:
            port = self.listener.port  # Preserve an explicit --port on return.
        return database, credential, port

    def _start(self, filename, port):
        self.listener._current()
        command = [sys.executable]
        if not getattr(sys, "frozen", False):
            command.append(str(Path(__file__).resolve()))
        command += [
            "--data-dir",
            str(self.data_dir),
            "--company-file",
            filename,
            "--port",
            str(port),
            "--no-window",
        ]
        with _private_log(self.data_dir / "company-server.log", append=True) as log:
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        self.children[filename] = child
        return child

    def _ready(self, child, port, credential):
        import http.client

        # Uvicorn can answer /health just before its receipt is published.
        # A concurrent MCP client may also win startup and our child will
        # exit. In either case wait for verified readiness before using a key.
        deadline = time.monotonic() + 30
        while not self.stopped.is_set():
            finished = child.poll() is not None
            try:
                if _listener_present(port, credential, timeout=2):
                    return matching_server(port, credential)
            except (OSError, RuntimeError, ValueError, http.client.HTTPException):
                pass
            if finished or time.monotonic() >= deadline:
                break
            self.stopped.wait(0.1)
        return False

    def open_company(self, filename):
        with self.lock:
            if self.stopped.is_set():
                raise RuntimeError("The desktop is closing.")
            self.listener._current()
            _, credential, port = self._paths(filename)
            if not matching_server(port, credential):
                child = self.children.get(filename)
                starting = child is None or child.poll() is not None
                if starting:
                    if _listener_present(port, credential):
                        raise RuntimeError(
                            "Another service uses this company's port. No books were switched."
                        )
                    child = self._start(filename, port)
                if not self._ready(child, port, credential):
                    if starting:
                        self.desktop.stop_server(child)
                    raise RuntimeError(
                        "The company could not open. See company-server.log."
                    )
            marker = self.data_dir / "active-company.json"
            pending = marker.with_name(".selection-" + secrets.token_hex(16))
            _atomic_create(pending, json.dumps({"file": filename}))
            try:
                pending.replace(marker)
                _sync_directory(marker.parent)
            finally:
                pending.unlink(missing_ok=True)
            self.active = filename
            return {"success": True, "url": f"http://127.0.0.1:{port}"}

    def _check(self):
        filename = self.active
        if not filename:
            return  # The picker is open, with no company on screen.
        if filename == self.listener.filename and self.listener.thread:
            return  # The primary server belongs to this desktop.
        child = self.children.get(filename)
        if child is not None:
            status = child.poll()
            if status != 0:
                # Our child is running, or startup failed. Do not repeatedly
                # launch migrations against a book that needs attention.
                return
            del self.children[filename]  # A concurrent owner won startup.
        self.listener._current()
        database, credential, port = self._paths(filename)
        if _listener_present(port, credential, timeout=2):
            return  # No authentication, writes or setup lock on idle polls.
        # A disappearing company or settings file is not a new installation.
        if (
            not self.stopped.is_set()
            and database.is_file()
            and credential.is_file()
            and (self.data_dir / "settings.env").is_file()
        ):
            self._start(filename, port)

    def _watch(self):
        import http.client

        while not self.stopped.wait(1):
            with self.lock:
                if self.stopped.is_set():
                    return
                try:
                    self._check()
                except (OSError, RuntimeError, ValueError, http.client.HTTPException):
                    # Timeouts, stale binaries and foreign listeners are never
                    # permission to take ownership. A later check may succeed.
                    continue

    def close(self):
        self.stopped.set()
        self.watcher.join()
        with self.lock:
            for child in self.children.values():
                self.desktop.stop_server(child)


def _serve_mcp(listener, recovery=None):
    """Allow stdio discovery while the native service opens the company."""
    from concurrent.futures import ThreadPoolExecutor
    from app.portfolio import mcp_server

    def initialize():
        listener.ensure()
        mcp_server.configuration()  # Validate the credential after native setup.

    worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="BBRE-start")
    try:
        startup = worker.submit(initialize)
    finally:
        # No idle setup thread for the lifetime of a chat. The future still
        # owns the outcome, including any failure during migration or setup.
        worker.shutdown(wait=False)
    mcp_server.native_startup = startup
    mcp_server.native_preflight = listener.connect
    mcp_server.native_recovery = recovery
    try:
        mcp_server.mcp.run(transport="stdio")
    finally:
        # Even an immediate EOF must finish setup before listener.close().
        startup.result()


def main():
    parser = argparse.ArgumentParser(
        description="BalancedBooksRE - private portfolio books"
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path.home() / "Library/Application Support/BalancedBooksRE",
    )
    parser.add_argument("--port", type=int)
    parser.add_argument("--company-file")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--mcp", action="store_true")
    parser.add_argument(
        "--export-reviews",
        action="store_true",
        help="Read the selected local book and save a review workbook without an HTTP connection",
    )
    parser.add_argument(
        "--review-code", action="append", help="Review type to export (repeatable)"
    )
    parser.add_argument(
        "--preview-bank-file",
        type=Path,
        help="Preview a local bank export as paged JSON without opening a company",
    )
    parser.add_argument(
        "--column-mapping",
        default="{}",
        help="JSON field-to-column mapping for CSV (comma or semicolon), TSV, XLS and XLSX",
    )
    parser.add_argument("--date-format", default="%Y-%m-%d")
    parser.add_argument("--sheet")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument(
        "--expected-preview-digest", help="First page's preview digest for continuation"
    )
    parser.add_argument(
        "--payee-tax-id",
        choices=("set", "show", "clear"),
        help="Manage an encrypted US tax ID in a private terminal",
    )
    parser.add_argument("--payee-id", type=int)
    parser.add_argument(
        "--compact-company-copy",
        type=Path,
        metavar="NEW_FILE.db",
        help="Save a verified compact copy of --company-file without replacing the source",
    )
    args = parser.parse_args()
    if args.compact_company_copy is not None:
        if (
            not args.company_file
            or args.mcp
            or args.no_window
            or args.export_reviews
            or args.preview_bank_file
            or args.payee_tax_id
        ):
            parser.error("Use --compact-company-copy separately with --company-file")
        import sqlite3
        from app.portfolio.compact_copy import compact_copy

        try:
            source, _, _ = company_paths(args.data_dir.resolve(), args.company_file)
            print(
                json.dumps(compact_copy(source, args.compact_company_copy.absolute()))
            )
        except (OSError, sqlite3.Error, ValueError) as exc:
            parser.exit(
                2,
                f"Could not verify a compact copy ({type(exc).__name__}). "
                "Check file selection, available space and company integrity. The source was not replaced.\n",
            )
        return 0
    if args.payee_tax_id and (
        args.mcp
        or args.no_window
        or args.export_reviews
        or args.preview_bank_file
        or not args.company_file
    ):
        parser.error("Use --payee-tax-id separately with --company-file and --payee-id")
    if args.preview_bank_file is not None:
        os.environ["DATABASE_URL"] = "sqlite://"
        from app.portfolio.imports import preview_bank_file
        from app.portfolio.service import Problem

        try:
            page = preview_bank_file(
                args.preview_bank_file,
                json.loads(args.column_mapping),
                args.date_format,
                args.sheet,
                args.offset,
                args.limit,
                args.expected_preview_digest,
            )
        except (OSError, ValueError, Problem) as exc:
            parser.exit(2, f"{exc}\n")
        print(json.dumps(page))
        return 0
    args.data_dir = args.data_dir.resolve()
    filename = args.company_file or selected_company(args.data_dir)
    database, token_path, default_port = company_paths(args.data_dir, filename)
    if args.payee_tax_id:
        os.environ["DATABASE_URL"] = "sqlite://"
        from app.portfolio.payee_tax import terminal

        try:
            terminal(database, args.payee_id, args.payee_tax_id)
        except (ValueError, EOFError, KeyboardInterrupt) as exc:
            parser.exit(2, f"{exc}\n")
        return 0
    if args.export_reviews:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        import sqlite3

        os.environ["DATABASE_URL"] = "sqlite://"
        from app.portfolio.transaction_register import save_register

        engine = create_engine(
            "sqlite://",
            creator=lambda: sqlite3.connect(database.as_uri() + "?mode=ro", uri=True),
        )
        with Session(engine) as db:
            print(
                json.dumps(
                    save_register(db, args.data_dir / "Exports", args.review_code)
                )
            )
        return 0
    args.port = args.port or default_port
    os.environ["SLOWBOOKS_DATA_DIR"] = str(args.data_dir)
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        # Install the bundle's reporting configuration before the HTTP
        # listener starts, including when a stdio client owns the service.
        import desktop_launcher  # noqa: F401

    listener = NativeListener(args.data_dir, filename, args.port)
    if args.mcp:
        os.environ["BALANCEDBOOKS_URL"] = f"http://127.0.0.1:{args.port}"
        os.environ["BALANCEDBOOKS_TOKEN_FILE"] = str(token_path)
        try:
            recovery = None
            if sys.platform == "darwin" and getattr(sys, "frozen", False):
                from app.portfolio.recovery import NativeRecovery

                recovery = NativeRecovery(
                    args.data_dir, database, token_path, Path(sys.executable)
                )
            _serve_mcp(listener, recovery)
        finally:
            listener.close()
        return 0
    listener.ensure()
    if args.no_window:
        try:
            if listener.thread:
                # Uvicorn runs outside the main thread, so relay a desktop
                # shutdown to its normal graceful exit path.
                import signal

                def stop_server(*_):
                    listener.server.should_exit = True

                previous = signal.signal(signal.SIGTERM, stop_server)
                try:
                    listener.thread.join()
                finally:
                    signal.signal(signal.SIGTERM, previous)
        finally:
            listener.close()
        return 0
    try:
        import webview
        import desktop_launcher as desktop

        # The picker hooks close over this window's private export paths.
        # Restore them even if creating the window or starting Cocoa fails.
        hooks = {
            key: getattr(desktop, key)
            for key in (
                "get_data_dir",
                "_save_report",
                "_saved_document_roots",
                "PICKER_HTML",
            )
        }
        missing = object()
        downloads = webview.settings.get("ALLOW_DOWNLOADS", missing)
        try:
            return _open_desktop(args, listener, desktop, webview)
        finally:
            for key, value in hooks.items():
                setattr(desktop, key, value)
            if downloads is missing:
                webview.settings.pop("ALLOW_DOWNLOADS", None)
            else:
                webview.settings["ALLOW_DOWNLOADS"] = downloads
    finally:
        listener.close()


def _open_desktop(args, listener, desktop, webview):
    desktop.get_data_dir = lambda: args.data_dir.resolve()
    desktop._save_report = lambda name, data, folder="Reports": (
        desktop._write_unique(args.data_dir / "Exports" / folder, name, data),
        None,
    )
    desktop._saved_document_roots = lambda: ((args.data_dir / "Exports").resolve(),)
    desktop.PICKER_HTML = desktop.PICKER_HTML.replace(
        "SlowBooks Pro 2026", "BalancedBooksRE"
    )

    class CompanyPicker(desktop.PickerApi):
        def list_companies(self):
            result = super().list_companies()
            original = (
                [{"name": "Original portfolio", "file": "portfolio.db"}]
                if (args.data_dir / "portfolio.db").is_file()
                else []
            )
            result["companies"] = original + [
                company
                for company in result["companies"]
                if (args.data_dir / "companies" / company["file"]).is_file()
            ]
            result["last_opened"] = selected_company(args.data_dir)
            return result

        def show_picker(self):
            with services.lock:
                result = super().show_picker()
                if result.get("success"):
                    services.active = None
                return result

        def open_company(self, filename):
            try:
                return services.open_company(filename)
            except Exception as exc:
                return {"success": False, "error": str(exc)}

    services = _DesktopServices(listener, desktop)
    bridge = CompanyPicker(args.port)
    webview.settings["ALLOW_DOWNLOADS"] = True
    bridge._window = webview.create_window(
        "BalancedBooksRE",
        f"http://127.0.0.1:{args.port}",
        js_api=bridge,
        width=1180,
        height=800,
        min_size=(960, 680),
    )
    services.watcher.start()
    try:
        webview.start(private_mode=False, storage_path=str(args.data_dir / "webview"))
    finally:
        services.close()
    return 0


if __name__ == "__main__":
    # Set before opening any database, sidecar or web service thread.
    os.umask(0o077)
    try:
        raise SystemExit(main())
    except Exception:
        import traceback

        log = (
            Path(
                os.environ.get(
                    "SLOWBOOKS_DATA_DIR",
                    str(Path.home() / "Library/Application Support/BalancedBooksRE"),
                )
            )
            / "startup-error.log"
        )
        try:
            log.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with _private_log(log) as stream:
                stream.write(traceback.format_exc())
        except (OSError, RuntimeError):
            pass  # Preserve the original startup error if logging fails.
        raise
