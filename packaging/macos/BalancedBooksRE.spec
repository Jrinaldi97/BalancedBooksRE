# Local internal-use Mac bundle. LICENSE and upstream attribution retained.
from pathlib import Path
import runpy
from PyInstaller.utils.hooks import collect_submodules, collect_data_files

root = Path(SPECPATH).resolve().parents[1]
checks = runpy.run_path(str(root / "scripts/bbre_build_manifest.py"))
datas = checks["verified_data"](root) + collect_data_files("certifi")
datas.append(checks["release_source"](root, Path(workpath)))
version = runpy.run_path(str(root / "app/__init__.py"))["__version__"]
a = Analysis(
    [str(root / "balancedbooks_launcher.py")],
    pathex=[str(root)],
    binaries=checks["report_binaries"](),
    datas=datas,
    hiddenimports=(
        collect_submodules("app")
        + collect_submodules("uvicorn")
        + collect_submodules("alembic")
        + collect_submodules("xlrd")
        + [
            "webview.platforms.cocoa",
            "sqlalchemy.dialects.sqlite",
            "logging.config",
            "weasyprint",
        ]
    ),
    excludes=[
        "psycopg2",
        "watchfiles",
        "pytest",
        "tkinter",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        # BBRE does not evaluate image arithmetic or use Pillow to shape
        # text. Pango must resolve its own matching HarfBuzz libraries.
        "PIL.ImageMath",
        "PIL._imagingmath",
        "PIL._imagingft",
        "PIL.ImageFont",
    ],
)
if [name for name, _, _ in a.binaries if Path(name).name == "libharfbuzz.0.dylib"] != [
    "libharfbuzz.0.dylib"
]:
    raise SystemExit("Expected a single native HarfBuzz for reporting")
p = PYZ(a.pure)
e = EXE(p, a.scripts, exclude_binaries=True, name="BalancedBooksRE", console=False)
c = COLLECT(e, a.binaries, a.datas, strip=True, name="BalancedBooksRE")
app = BUNDLE(
    c,
    name="BalancedBooksRE.app",
    bundle_identifier="com.balancedbooksre.desktop",
    info_plist={
        "CFBundleShortVersionString": version,
        "CFBundleVersion": "20261230.3",
        "LSMinimumSystemVersion": "14.0",
        "NSHighResolutionCapable": True,
        "NSDocumentsFolderUsageDescription": "Save accounting statements and exports you request.",
    },
)
