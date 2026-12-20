# -*- mode: python ; coding: utf-8 -*-
# 构建：python -m PyInstaller AIVideoInterpolator.spec --noconfirm --clean
#
# 说明：
#   1. bin/ 下的 ffmpeg / ffprobe / rife-ncnn-vulkan / rife-v4.6 不进仓库，
#      构建前先跑 scripts/fetch_bins.ps1 下载到 bin/
#   2. customtkinter 的数据文件用 collect_data_files 收集，不写死本机路径
#   3. 产物名用 ASCII：AIVideoInterpolator.exe（Release 里会再改名为
#      AIVideoInterpolator-v<tag>.exe，例如 AIVideoInterpolator-v1.7.0.exe）
from PyInstaller.utils.hooks import collect_data_files

a = Analysis(
    ['AIVideoInterpolator.py'],
    pathex=[],
    binaries=[],
    datas=[('bin', 'bin'), ('favicon.ico', '.')] + collect_data_files('customtkinter'),
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['numpy', 'numpy.*', 'setuptools', 'pkg_resources', 'pytest', 'pip', 'matplotlib'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='AIVideoInterpolator',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['favicon.ico'],
    version='version_info.txt',
)
