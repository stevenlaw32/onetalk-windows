# -*- mode: python ; coding: utf-8 -*-
import os

from PyInstaller.utils.hooks import collect_all, collect_submodules


project_root = os.path.abspath(os.path.join(SPECPATH, ".."))
source_root = os.path.join(project_root, "src")
package_root = os.path.join(source_root, "onetalk")

datas = [
    (os.path.join(package_root, "web"), os.path.join("onetalk", "web")),
    (os.path.join(package_root, "resources"), os.path.join("onetalk", "resources")),
]
binaries = []
hiddenimports = [
    "engineio.async_drivers.threading",
    "engineio.async_drivers.eventlet",
    "onetalk.core.asr_providers.aliyun",
    "onetalk.core.asr_providers.tencent",
    "dashscope.audio.qwen_omni",
]

for package in ("webview", "sounddevice", "pystray", "eventlet"):
    package_datas, package_binaries, package_hidden = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

hiddenimports += collect_submodules("dashscope.audio")

analysis = Analysis(
    [os.path.join(package_root, "desktop.py")],
    pathex=[source_root],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "AppKit",
        "Foundation",
        "Quartz",
        "PyObjCTools",
        "tkinter",
        "matplotlib",
        "pandas",
        "IPython",
        "jupyter",
    ],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="OneTalk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=os.path.join(package_root, "web", "static", "icon.ico"),
)

collect = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=False,
    name="OneTalk",
)
