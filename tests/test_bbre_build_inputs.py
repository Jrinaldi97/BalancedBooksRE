"""An ignored or stale local artifact is never an input to a BBRE package."""

import json
import os
from pathlib import Path
import subprocess

import pytest

from scripts.bbre_build_manifest import manifest, verified_data


def test_packaged_plugin_and_release_notes_match_the_native_app():
    from app import __version__

    root = Path(__file__).resolve().parents[1]
    plugin = root / "plugins/bbre"
    classic = json.loads((plugin / ".codex-plugin/plugin.json").read_text())
    public = json.loads((plugin / "plugin.json").read_text())
    assert classic["version"] == public["version"] == __version__
    assert classic["interface"] == public["extensions"]["com.openai"]["interface"]
    assert (
        next(iter(json.loads((root / "app/static/whats-new.json").read_text())))
        == __version__
    )
    assert (root / "docs/releases" / f"{__version__}.md").is_file()
    for name in (".mcp.json", "mcp.json"):
        server = json.loads((plugin / name).read_text())["mcpServers"]["bbre"]
        assert server == {
            "type": "stdio",
            "command": "./scripts/start-bbre",
            "args": [],
        }
        assert (plugin / server["command"]).is_file()


def _repo(tmp_path):
    def git(*args):
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init")
    for name in (
        "index.html",
        "LICENSE",
        "alembic.ini",
        ".env.example",
        "balancedbooks_launcher.py",
        "desktop_launcher.py",
        "packaging/macos/BalancedBooksRE.spec",
        "packaging/macos/bbre-fonts.conf",
        "app/portfolio/core.py",
        "app/static/main.js",
        "app/templates/report.html",
        "migrations/versions/initial.py",
        "plugins/bbre/plugin.json",
    ):
        item = tmp_path / name
        item.parent.mkdir(exist_ok=True, parents=True)
        item.write_text("Example")
    (tmp_path / ".gitignore").write_text(
        "app/static/uploads/\napp/portfolio/build_manifest.json\nlocal*.py\n"
    )
    git("add", ".")
    git(
        "-c",
        "user.name=Example",
        "-c",
        "user.email=example@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Synthetic package",
    )
    return tmp_path


def test_build_metadata_excludes_ignored_uploads_and_pins_provenance(tmp_path):
    root = _repo(tmp_path)
    uploads = root / "app/static/uploads"
    uploads.mkdir()
    (uploads / "private.pdf").write_text("must stay local")
    data = manifest(root)
    target = root / "app/portfolio/build_manifest.json"
    target.write_text(json.dumps(data))
    files = verified_data(root)
    assert all("uploads" not in name for name, _ in files)
    assert (
        str(root / "migrations/versions/initial.py"),
        "migrations/versions",
    ) in files
    assert (str(target), "app/portfolio") in files
    assert (str(root / "packaging/macos/bbre-fonts.conf"), "packaging/macos") in files
    assert data["dirty"] is False
    assert len(data["public_plugin_sha256"]) == 64
    assert len(data["bundle_inputs_sha256"]) == 64
    with pytest.raises(ValueError, match="expected commit"):
        manifest(root, "not-a-commit")
    target.write_text(json.dumps({**data, "source_tree_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="changed"):
        verified_data(root)


def test_build_refuses_untracked_python_or_modified_launcher(tmp_path):
    root = _repo(tmp_path)
    extra = root / "app/portfolio/local_ignored.py"
    extra.write_text("pass")
    with pytest.raises(ValueError, match="Python modules"):
        manifest(root)
    extra.unlink()
    (root / "balancedbooks_launcher.py").write_text("changed")
    with pytest.raises(ValueError, match="Commit or remove"):
        manifest(root)


def test_report_engine_uses_an_explicit_complete_library_set(tmp_path, monkeypatch):
    from scripts.bbre_build_manifest import report_binaries, _REPORT_LIBS

    monkeypatch.setenv("BBRE_PDF_LIBDIR", "local")
    with pytest.raises(ValueError, match="absolute"):
        report_binaries()
    monkeypatch.setenv("BBRE_PDF_LIBDIR", str(tmp_path))
    with pytest.raises(ValueError, match="libpango"):
        report_binaries()
    for name in _REPORT_LIBS:
        (tmp_path / name).touch()
    (tmp_path / "unrelated.dylib").touch()
    assert report_binaries() == [(str(tmp_path / name), ".") for name in _REPORT_LIBS]


def test_mac_report_fonts_are_selected_from_the_running_bundle(tmp_path, monkeypatch):
    import desktop_launcher as desktop

    contents = tmp_path / "BalancedBooksRE.app" / "Contents"
    executable = contents / "MacOS" / "BalancedBooksRE"
    fonts = contents / "Resources/packaging/macos/bbre-fonts.conf"
    fonts.parent.mkdir(parents=True)
    fonts.write_text("<fontconfig/>")
    config = tmp_path / "private"
    monkeypatch.setattr(desktop.sys, "executable", str(executable))
    monkeypatch.setattr(desktop, "ROOT", tmp_path / "another-checkout")
    monkeypatch.setattr(desktop, "_config_dir", lambda: config)
    monkeypatch.setenv("FONTCONFIG_FILE", "outside.conf")
    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "")
    desktop._bootstrap_frozen_macos_runtime()
    assert os.environ["DYLD_FALLBACK_LIBRARY_PATH"] == str(contents / "Frameworks")
    assert os.environ["FONTCONFIG_FILE"] == str(fonts)
    assert not config.exists()
    assert fonts.read_text() == "<fontconfig/>"


def test_recovery_archive_is_only_the_pinned_release(tmp_path):
    from zipfile import ZipFile
    from scripts.bbre_build_manifest import release_source

    root = _repo(tmp_path)
    metadata = manifest(root)
    target = root / "app/portfolio/build_manifest.json"
    target.write_text(json.dumps(metadata))
    (root / "local_private.py").write_text("ignored")
    (root / "app/static/main.js").write_text("later edit")
    name, destination = release_source(root, tmp_path)
    assert destination == "recovery"
    with ZipFile(name) as z:
        assert z.comment.decode() == metadata["source_commit"]
        assert z.read("app/static/main.js") == b"Example"
        assert "local_private.py" not in z.namelist()
        assert "app/portfolio/build_manifest.json" not in z.namelist()
    target.write_text(json.dumps({**metadata, "source_commit": "0" * 40}))
    with pytest.raises(ValueError, match="release manifest"):
        release_source(root, tmp_path)
