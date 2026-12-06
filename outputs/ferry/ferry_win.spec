# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for building the standalone Ferry Windows x86-64 bundle."""
from pathlib import Path

ROOT = Path(SPECPATH)

datas = [
    (str(ROOT / "ferry.png"), "."),
    (str(ROOT / "ferry.svg"), "."),
    (str(ROOT / "使用说明.md"), "."),
    (str(ROOT / "brand"), "brand"),
    (str(ROOT / "rules"), "rules"),
    (str(ROOT / "runtime"), "runtime"),
]
if (ROOT / "ferry.ico").is_file():
    datas.append((str(ROOT / "ferry.ico"), "."))
if (ROOT / "version.txt").is_file():
    datas.append((str(ROOT / "version.txt"), "."))

hiddenimports = [
    "cli",
    "coffee_check",
    "connection_history",
    "control",
    "core_recovery",
    "core_runtime",
    "desktop_routes",
    "model_faults",
    "platform_ops",
    "pool_faults",
    "power",
    "probe",
    "qr_import",
    "qt_app",
    "qt_theme",
    "qt_views",
    "qt_widgets",
    "ranking",
    "route_tool",
    "singbox",
    "storage",
    "subscription",
    "subscription_parser",
    "subscription_stats",
    "targets",
    "win_proxy",
    "win_supervisor",
    "win_updater",
    "yaml",
]

a = Analysis(
    [str(ROOT / "ferry_win.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["gi", "cairo", "tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Ferry",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=str(ROOT / "ferry.ico") if (ROOT / "ferry.ico").is_file() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="Ferry",
)
