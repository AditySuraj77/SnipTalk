# -*- mode: python ; coding: utf-8 -*-

from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

_sd_datas, _sd_bins, _sd_hidden = collect_all("_sounddevice_data")
_pyd_datas, _pyd_bins, _pyd_hidden = collect_all("pydantic_core")
_ddgs_datas, _ddgs_bins, _ddgs_hidden = collect_all("ddgs")

datas = (
    [
        ("assets/sniptalk.ico", "assets"),
        ("assets/sniptalk.png", "assets"),
    ]
    + collect_data_files("certifi")
    + _sd_datas
    + _pyd_datas
    + _ddgs_datas
)

binaries = (
    collect_dynamic_libs("primp")
    + _sd_bins
    + _pyd_bins
    + _ddgs_bins
)

_genai_hidden = [
    m for m in collect_submodules("google.genai")
    if "local_tokenizer" not in m
]

hiddenimports = (
    [
        "_sounddevice",
        "primp",
        "certifi",
        "lxml.etree",
        "lxml._elementpath",
        "anyio._backends._asyncio",
        "PyQt6.QtNetwork",
        "PyQt6.sip",
    ]
    + _sd_hidden
    + _pyd_hidden
    + _ddgs_hidden
    + _genai_hidden
    + collect_submodules("websockets")
    + collect_submodules("pynput")
)

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "PIL",
        "tkinter",
        "transformers",
        "torch",
        "scipy",
        "huggingface_hub",
        "tokenizers",
        "google.genai._local_tokenizer_loader",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="SnipTalk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets/sniptalk.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="SnipTalk",
)
