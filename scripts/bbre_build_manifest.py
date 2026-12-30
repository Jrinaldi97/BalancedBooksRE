#!/usr/bin/env python3
"""Bind a local BalancedBooksRE package to clean, tracked release inputs."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import tempfile

_DATA = (
    "index.html",
    "LICENSE",
    "alembic.ini",
    ".env.example",
    "packaging/macos/bbre-fonts.conf",
)
_FOLDERS = ("app/static/", "app/templates/", "migrations/")
_REPORT_LIBS = (
    "libgobject-2.0.0.dylib",
    "libpango-1.0.dylib",
    "libpangoft2-1.0.dylib",
    "libharfbuzz.0.dylib",
    "libharfbuzz-subset.0.dylib",
    "libfontconfig.1.dylib",
)


def report_binaries():
    """Include the libraries loaded at render time, outside Python imports."""
    directory = Path(os.environ.get("BBRE_PDF_LIBDIR", "/opt/homebrew/lib"))
    if not directory.is_absolute():
        raise ValueError("BBRE_PDF_LIBDIR must be an absolute directory")
    paths = [directory / name for name in _REPORT_LIBS]
    missing = [path.name for path in paths if not path.is_file()]
    if missing:
        raise ValueError(
            "The Mac PDF renderer requires Pango, GLib, HarfBuzz and Fontconfig. "
            "Set BBRE_PDF_LIBDIR to their library directory. Missing "
            + ", ".join(missing)
        )
    return [(str(path), ".") for path in paths]


def _git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def _inputs(root):
    tracked = _git(root, "ls-files", "-z").rstrip("\0").split("\0")
    files = []
    for entry in tracked:
        if entry in _DATA or entry.startswith(_FOLDERS):
            if entry.startswith("app/static/uploads/"):
                raise ValueError("Company uploads cannot be packaged")
            files.append(entry)
    if not set(_DATA).issubset(files):
        raise ValueError("Required release files are missing")
    return files, set(tracked)


def _hash_files(root, paths):
    digest = sha256()
    for entry in sorted(paths):
        path = root / entry
        if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
            raise ValueError("Release inputs must be regular files in the checkout")
        digest.update(entry.encode() + b"\0")
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def manifest(root, expected_sha=None):
    root = root.resolve()
    commit = _git(root, "rev-parse", "HEAD")
    if expected_sha and commit != expected_sha:
        raise ValueError("The checkout does not match the expected commit")
    if _git(root, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("Commit or remove build inputs before packaging a release")
    files, tracked = _inputs(root)
    app = root / "app"
    modules = [path.relative_to(app).as_posix() for path in app.rglob("*.py")]
    if not modules or {"app/" + path for path in modules} != {
        path for path in tracked if path.startswith("app/") and path.endswith(".py")
    }:
        raise ValueError("Application Python modules must match the checkout")
    # Preserve the original application-Python fingerprint. Cover the native
    # entry points, packaged data and public plugin separately as well.
    return {
        "source_commit": commit,
        "repository_tree": _git(root, "rev-parse", "HEAD^{tree}"),
        "source_tree_sha256": _hash_files(app, modules),
        "bundle_inputs_sha256": _hash_files(
            root,
            [
                *files,
                "balancedbooks_launcher.py",
                "desktop_launcher.py",
                "packaging/macos/BalancedBooksRE.spec",
            ],
        ),
        "public_plugin_sha256": _hash_files(
            root, [item for item in tracked if item.startswith("plugins/bbre/")]
        ),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "dirty": False,
    }


def verified_data(root):
    """PyInstaller data list. Never recurse through an operator's local uploads."""
    target = root / "app/portfolio/build_manifest.json"
    if not target.is_file() or target.is_symlink() or target.stat().st_size > 16384:
        raise ValueError("Run scripts/bbre_build_manifest.py in a clean checkout")
    actual = json.loads(target.read_text())
    expected = manifest(root, actual["source_commit"])
    if actual != {**expected, "built_at": actual["built_at"]}:
        raise ValueError("Release inputs changed after generating the manifest")
    names, _ = _inputs(root)
    return [(str(root / name), str(Path(name).parent)) for name in names] + [
        (str(target), "app/portfolio")
    ]


def release_source(root, work):
    """Ship exactly the clean commit, independent of a checkout at backup time."""
    metadata = json.loads((root / "app/portfolio/build_manifest.json").read_text())
    commit = metadata["source_commit"]
    if _git(root, "rev-parse", "HEAD") != commit or metadata["dirty"]:
        raise ValueError("Recovery source must match the release manifest")
    target = work / "Source.zip"
    subprocess.run(
        ["git", "-C", str(root), "archive", "--format=zip", "-o", str(target), commit],
        check=True,
    )
    return str(target), "recovery"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--expected-sha")
    args = parser.parse_args()
    result = manifest(args.root, args.expected_sha)
    target = args.root / "app/portfolio/build_manifest.json"
    fd, path = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(json.dumps(result, sort_keys=True, indent=2) + "\n")
        os.replace(path, target)
    finally:
        Path(path).unlink(missing_ok=True)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
