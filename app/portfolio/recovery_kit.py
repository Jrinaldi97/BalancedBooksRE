"""Native Mac disaster recovery. All inputs are fixed by the launcher and build.

No network, arbitrary paths, caller-supplied passwords, or changes to the book.
Temporary plaintext lives only in a private local workspace.
"""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from io import StringIO
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import zipfile

from dotenv import dotenv_values

from app import __version__
from app.portfolio.private_files import private_text


class BackupError(Exception):
    """Only fixed diagnostics from this module are safe to show to an operator."""


def require(ok, message):
    if not ok:
        raise BackupError(message)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def private_folder(path, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.geteuid()
        and not info.st_mode & 0o077,
        "Use an owner-only local folder without symbolic links.",
    )


def _metadata(root, book, credential, data):
    # Retain the original registry. An explicit plugin selection can be different
    # from last_opened, so pin the restore marker to the actual authenticated book.
    settings = private_text(root / "settings.env", limit=1024 * 1024)
    values = dotenv_values(stream=StringIO(settings), interpolate=False)
    require(
        values.get("SESSION_SECRET_KEY") and values.get("PAYROLL_ENCRYPTION_SECRET"),
        "Restore the complete native settings file before making a recovery kit.",
    )
    for name in (
        "SETTINGS_ENCRYPTION_KEY",
        "PAYROLL_ENCRYPTION_SECRET",
        "PAYROLL_ENCRYPTION_SECRET_PREV",
    ):
        require(
            not os.environ.get(name) or os.environ[name] == values.get(name),
            "External encryption settings differ from the local settings file.",
        )
    token = private_text(credential)
    require(
        re.fullmatch(r"sbp_[A-Za-z0-9_-]{43}", token.strip()),
        "Invalid native credential.",
    )
    registry = root / "companies.json"
    if registry.exists() or registry.is_symlink():
        companies = private_text(registry, limit=1024 * 1024)
        require(
            isinstance(json.loads(companies).get("companies"), list),
            "Check the local company registry.",
        )
    else:
        companies = json.dumps(
            {"companies": [{"name": book[:-3], "file": book}], "last_opened": book}
        )
    for name, value in {
        "settings.env": settings,
        "company.token": token,
        "companies.json": companies,
        "active-company.json": json.dumps({"file": book}),
    }.items():
        (data / name).write_bytes(value.encode("utf-8"))


def _check_book(connection, session, secret):
    versions = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    require(
        versions == [("bb0012",)],
        "Unsupported company schema. Check the installed BBRE version.",
    )
    require(
        connection.execute(
            "SELECT value FROM settings WHERE key='company_session_id'"
        ).fetchone()
        == (session,),
        "Company changed. Reconnect and confirm the selected book.",
    )
    require(
        connection.execute(
            "SELECT token_hash FROM api_tokens WHERE label='BalancedBooksRE local Codex' AND is_active=1 AND role IN ('bookkeeper','admin')"
        ).fetchone()
        == (sha256(secret.strip().encode()).hexdigest(),),
        "The native credential is inactive or does not match this company.",
    )
    require(
        not connection.execute(
            "SELECT 1 FROM re_agent_operations WHERE status IN ('accepted','running') LIMIT 1"
        ).fetchone(),
        "Resolve outstanding BBRE operations before starting a new backup.",
    )
    return connection.execute("SELECT count(*) FROM transactions").fetchone()[0]


def snapshot(database, data, session):
    """Pin one committed SQLite view (including WAL) and promptly release it."""
    token = (data / "company.token").read_text()
    target = data / "Company.db"
    deadline = time.monotonic() + 600

    def progress(status, remaining, total):
        require(
            time.monotonic() < deadline,
            "SQLite snapshot timed out. Check for a busy company.",
        )

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as src:
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("BEGIN")
        count = _check_book(src, session, token)
        instant = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with closing(sqlite3.connect(target)) as dest:
            src.backup(dest, pages=1024, progress=progress)
    with closing(
        sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as copy:
        require(
            copy.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",),
            "SQLite integrity check failed.",
        )
        require(
            copy.execute("PRAGMA foreign_key_check").fetchone() is None,
            "SQLite foreign key check failed.",
        )
        require(
            _check_book(copy, session, token) == count,
            "Snapshot transaction count changed.",
        )
    return dict(
        snapshot_utc=instant, transactions=count, database_bytes=target.stat().st_size
    )


def _software(kit, source, commit, book, snapshot_info):
    """Copy only tracked BBRE code. Regenerate the portable plugin binding."""
    require(re.fullmatch("[a-f0-9]{40}", commit), "Missing release commit.")
    require(re.fullmatch(r"[A-Za-z0-9_-]+\.db", book), "Invalid company filename.")
    substitutions = {
        "@BOOK@": book,
        "@VERSION@": __version__,
        "@COMMIT@": commit,
        "@SCHEMA@": "bb0012",
        "@COUNT@": str(snapshot_info["transactions"]),
        "@SNAPSHOT@": snapshot_info["snapshot_utc"],
    }
    shutil.copyfile(source, kit / "Source.zip")
    with zipfile.ZipFile(kit / "Source.zip") as archive:
        require(
            archive.comment == commit.encode() and archive.testzip() is None,
            "Bundled source does not match this release.",
        )
        folder = "packaging/macos/recovery/"
        for name in ("restore.sh", "RESTORE.txt"):
            template = archive.read(folder + name).decode()
            for field, value in substitutions.items():
                template = template.replace(field, value)
            (kit / name).write_text(template, encoding="utf-8")
        market = kit / "BBRE-Local"
        registration = market / ".agents/plugins/marketplace.json"
        registration.parent.mkdir(parents=True)
        registration.write_bytes(archive.read(folder + "marketplace.json"))
        for member in archive.infolist():
            path = member.filename
            if not path.startswith("plugins/bbre/") or member.is_dir():
                continue
            require(
                re.fullmatch(r"[a-zA-Z0-9._/-]+", path)
                and ".." not in Path(path).parts,
                "Unexpected plugin source path.",
            )
            dest = market / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.read(member))
    plugin = market / "plugins/bbre"
    for name in ("mcp.json", ".mcp.json"):
        config = json.loads((plugin / name).read_text())
        config["mcpServers"]["bbre"]["args"] = ["--company-file", book]
        (plugin / name).write_text(json.dumps(config, indent=2) + "\n")
    for name in ("plugin.json", ".codex-plugin/plugin.json"):
        path = plugin / name
        manifest = json.loads(path.read_text())
        require(manifest["version"] == __version__, "Plugin version mismatch.")
        # Preserve local publisher labels without copying other plugins,
        # arbitrary launch commands or the user's host configuration.
        installed = (
            Path.home() / ".codex/plugins/cache/bbre-local/bbre" / __version__ / name
        )
        if installed.is_file() and not installed.is_symlink():
            local = json.loads(private_text(installed, limit=65536))
            if local.get("name") == "bbre" and local.get("version") == __version__:
                manifest["author"]["name"] = local["author"]["name"]
                interface = "interface" in manifest
                target = manifest if interface else manifest["extensions"]["com.openai"]
                origin = local if interface else local["extensions"]["com.openai"]
                target["interface"]["developerName"] = origin["interface"][
                    "developerName"
                ]
                path.write_text(
                    json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
                )
    require(
        (plugin / "scripts/start-bbre").is_file(), "Missing native plugin launcher."
    )


def _hashes(root):
    return {
        p.relative_to(root).as_posix(): digest(p)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def encrypt(kit, output, password):
    import pyzipper

    checks = _hashes(kit)
    manifest = kit / "SHA256SUMS"
    manifest.write_text("".join(f"{value}  {name}\n" for name, value in checks.items()))
    checks[manifest.name] = digest(manifest)
    with pyzipper.AESZipFile(
        output,
        "w",
        compression=pyzipper.ZIP_DEFLATED,
        encryption=pyzipper.WZ_AES,
        allowZip64=True,
    ) as archive:
        archive.setpassword(password)
        archive.setencryption(pyzipper.WZ_AES, nbits=256)
        for name in checks:
            method = (
                pyzipper.ZIP_STORED if name.endswith(".zip") else pyzipper.ZIP_DEFLATED
            )
            archive.write(kit / name, name, compress_type=method)
    return checks


def decrypt_and_check(output, password, checks, restored):
    import pyzipper

    with pyzipper.AESZipFile(output) as archive:
        require(
            archive.namelist() == list(checks)
            and all(
                entry.flag_bits & 1 and entry.wz_aes_strength == 3
                for entry in archive.infolist()
            ),
            "Archive contents or encryption mismatch.",
        )
        try:
            archive.read("RESTORE.txt", pwd=b"incorrect")
        except RuntimeError:
            pass
        else:
            raise BackupError("Archive accepted the wrong password.")
        for name in checks:
            archive.extract(name, restored, pwd=password)
    require(_hashes(restored) == checks, "Extracted file checksums do not match.")


def _run(home, cwd, *command):
    # Never let the test app pick up a live company, .env, port or PyInstaller
    # runtime inherited from its parent. No command takes a secret.
    env = dict(
        PATH="/usr/bin:/bin:/usr/sbin:/sbin",
        HOME=str(home),
        TMPDIR=str(home),
        PYINSTALLER_RESET_ENVIRONMENT="1",
    )
    subprocess.run(
        command,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=900,
        check=True,
    )


def restore_drill(restored, home, executable_hash):
    home.mkdir(mode=0o700)
    _run(home, restored, "/bin/bash", "restore.sh")
    app = home / "Applications/BalancedBooksRE.app"
    executable = app / "Contents/MacOS/BalancedBooksRE"
    require(
        digest(executable) == executable_hash, "Restored application identity changed."
    )
    data = home / "Library/Application Support/BalancedBooksRE"
    _run(home, home, executable, "--data-dir", data, "--export-reviews")
    reports = list((data / "Exports").glob("*.xlsx"))
    require(
        len(reports) == 1, "The restored app did not produce its verification report."
    )
    with zipfile.ZipFile(reports[0]) as report:
        require(
            "xl/workbook.xml" in report.namelist() and report.testzip() is None,
            "The restored app produced an unreadable report.",
        )


def build(job, session, binding, commit, output, password, progress):
    progress("snapshot")
    database = job.database
    private_folder(database.parent)
    require(
        stat.S_ISREG(database.lstat().st_mode)
        and database.stat().st_uid == os.geteuid(),
        "Choose a locally owned company file without symbolic links.",
    )
    executable = job.executable
    app = executable.parents[2]
    require(
        app.name == "BalancedBooksRE.app" and digest(executable) == binding,
        "Reconnect to the matching native BBRE build.",
    )
    with tempfile.TemporaryDirectory(prefix="BBRE-recovery-") as tmp:
        work = Path(tmp).resolve()
        # Peak space includes encrypted output and two simultaneous plaintext copies.
        require(
            shutil.disk_usage(work).free > 4 * database.stat().st_size + 1024**3,
            "Free space for four company files plus 1 GiB before retrying.",
        )
        kit = work / "kit"
        data = kit / "Data"
        data.mkdir(parents=True)
        _metadata(job.root, database.name, job.credential, data)
        result = snapshot(database, data, session)
        progress("packaging")
        _run(work, work, "/usr/bin/codesign", "--verify", "--deep", "--strict", app)
        _software(
            kit,
            app / "Contents/Resources/recovery/Source.zip",
            commit,
            database.name,
            result,
        )
        _run(
            work,
            work,
            "/usr/bin/ditto",
            "-c",
            "-k",
            "--keepParent",
            "--norsrc",
            "--noextattr",
            app,
            kit / "Mac-App.zip",
        )
        progress("encrypting")
        checks = encrypt(kit, output, password)
        shutil.rmtree(kit)
        progress("verifying")
        restored = work / "check"
        decrypt_and_check(output, password, checks, restored)
        progress("restoring")
        restore_drill(restored, work / "home", binding)
        require(
            private_text(job.credential).strip()
            == (restored / "Data/company.token").read_text().strip()
            and private_text(job.root / "settings.env", limit=1024 * 1024)
            == (restored / "Data/settings.env").read_bytes().decode("utf-8"),
            "Native credentials or settings changed during backup. Reconnect and retry.",
        )
        require(
            digest(executable) == binding,
            "Application changed during backup. Reconnect.",
        )
        return dict(
            **result,
            commit=commit,
            version=__version__,
            archive_bytes=output.stat().st_size,
            sha256=digest(output),
            database_sha256=checks["Data/Company.db"],
            encryption="AES-256",
            restore_verified=True,
            checks=[
                "sqlite_integrity",
                "foreign_keys",
                "credential",
                "aes256_all_entries",
                "wrong_password_rejected",
                "file_hashes",
                "restore_script",
                "app_signature",
                "executable_identity",
                "review_workbook",
            ],
        )
