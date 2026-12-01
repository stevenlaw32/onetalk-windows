# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_all

project_root = os.path.abspath(os.path.join(SPECPATH, ".."))
source_root = os.path.join(project_root, "src")

datas = []
binaries = []
hiddenimports = []
webview_bundle = collect_all("webview")
datas += webview_bundle[0]
binaries += webview_bundle[1]
hiddenimports += webview_bundle[2]

analysis = Analysis(
    [os.path.join(source_root, "onetalk", "diagnostics", "native_probe.py")],
    pathex=[source_root],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    analysis.binaries,
    analysis.datas,
    [],
    name="OneTalkNativeProbe",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
)
