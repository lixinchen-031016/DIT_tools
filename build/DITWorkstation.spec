# -*- mode: python ; coding: utf-8 -*-
"""
DITWorkstation PyInstaller 打包配置

用法：
    cd DIT_tools/
    pyinstaller build/DITWorkstation.spec --noconfirm

产物（单应用程序）：
    macOS:   dist/DITWorkstation.app  （onedir 模式，依赖放入 Contents/Frameworks）
    Windows: dist/DITWorkstation.exe   （单文件可执行）
"""
import os
import sys
import platform
import shutil
import subprocess
from datetime import date
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

block_cipher = None
BUILD_NUMBER = f"{date.today():%Y%m%d}"
APP_VERSION = f"alpha.{BUILD_NUMBER}"

# 项目根目录（spec 文件位于 build/ 下，所以根目录是上一层）
PROJECT_ROOT = Path(SPECPATH).parent
ENTRY_SCRIPT = str(PROJECT_ROOT / "DITWorkstation" / "DITWorkstation" / "main.py")


def _collect_mediainfo_binaries():
    """按平台收集 libmediainfo 动态库，随包分发"""
    binaries = []
    system = platform.system()
    candidates = []
    if system == "Darwin":
        candidates = [
            "/opt/homebrew/lib/libmediainfo.0.dylib",
            "/opt/homebrew/lib/libmediainfo.dylib",
            "/usr/local/lib/libmediainfo.0.dylib",
            "/usr/local/lib/libmediainfo.dylib",
        ]
    elif system == "Windows":
        configured = os.environ.get("MEDIAINFO_DLL")
        if configured:
            candidates.append(configured)
        pf64 = os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles")
        pf32 = os.environ.get("ProgramFiles(x86)")
        if pf64:
            candidates.append(os.path.join(pf64, "MediaInfo", "MediaInfo.dll"))
        if pf32:
            candidates.append(os.path.join(pf32, "MediaInfo", "MediaInfo.dll"))
        candidates.extend([
            r"C:\Program Files\MediaInfo\MediaInfo.dll",
            r"C:\Program Files (x86)\MediaInfo\MediaInfo.dll",
        ])
    for c in candidates:
        if os.path.exists(c):
            binaries.append((c, "."))
            print(f"[spec] bundled MediaInfo lib: {c}")
            # Homebrew 的 libmediainfo 依赖 libzen 等非系统 dylib。明确交给
            # PyInstaller 分析，令其在 .app 中重写加载路径并一起签名。
            if system == "Darwin":
                pending, seen = [Path(c)], set()
                while pending:
                    library = pending.pop()
                    if library in seen:
                        continue
                    seen.add(library)
                    try:
                        output = subprocess.check_output(
                            ["otool", "-L", str(library)], text=True, stderr=subprocess.DEVNULL,
                        )
                    except (OSError, subprocess.CalledProcessError):
                        continue
                    for line in output.splitlines()[1:]:
                        dependency = line.strip().split(" ", 1)[0]
                        dep_path = Path(dependency)
                        if not dep_path.is_absolute() or not dep_path.exists():
                            continue
                        if not str(dep_path).startswith(("/opt/homebrew/", "/usr/local/")):
                            continue
                        if dep_path not in seen:
                            binaries.append((str(dep_path), "."))
                            pending.append(dep_path)
                            print(f"[spec] bundled MediaInfo dependency: {dep_path}")
            break
    else:
        if system in ("Darwin", "Windows"):
            raise SystemExit(
                "MediaInfo 动态库缺失：正式 macOS/Windows 构建必须提供视频元数据依赖"
            )
        print("[spec] warning: MediaInfo lib not found")
    return binaries


def _collect_ffmpeg_binaries():
    """Bundle available ffmpeg tools and Homebrew dylibs for clean macOS hosts."""
    binaries = []
    tools = [shutil.which(name) for name in ("ffmpeg", "ffprobe")]
    tools = [tool for tool in tools if tool]
    if not tools:
        print("[spec] warning: ffmpeg/ffprobe unavailable, video thumbnails use fallbacks")
        return binaries
    if platform.system() != "Darwin":
        # Windows/Linux：ffmpeg 可能是动态链接构建，需一并收集同目录 DLL，
        # 否则打包后的 exe 在干净机器上会因缺少 libav* 等 DLL 启动失败。
        collected = []
        seen = set()
        for tool in tools:
            resolved = str(Path(tool).resolve())
            if resolved not in seen:
                collected.append((resolved, "."))
                seen.add(resolved)
            if platform.system() == "Windows":
                for dll in Path(resolved).parent.glob("*.dll"):
                    dll_path = str(dll.resolve())
                    if dll_path not in seen:
                        collected.append((dll_path, "."))
                        seen.add(dll_path)
        print(f"[spec] bundled ffmpeg tools: {len(collected)} files")
        return collected

    pending = [Path(tool).resolve() for tool in tools]
    seen = set()
    while pending:
        binary = pending.pop()
        if binary in seen:
            continue
        seen.add(binary)
        binaries.append((str(binary), "."))
        try:
            output = subprocess.check_output(
                ["otool", "-L", str(binary)], text=True, stderr=subprocess.DEVNULL
            )
        except (OSError, subprocess.CalledProcessError):
            continue
        for line in output.splitlines()[1:]:
            dependency = line.strip().split(" ", 1)[0]
            dependency_path = Path(dependency)
            if not dependency_path.is_absolute() or not dependency_path.exists():
                continue
            if str(dependency_path).startswith(("/opt/homebrew/", "/usr/local/")):
                pending.append(dependency_path.resolve())
    print(f"[spec] bundled ffmpeg tools and dylibs: {len(binaries)} files")
    return binaries


hiddenimports = [
    # PySide6 模块
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    # 第三方依赖
    "exifread",
    "PIL",
    "PIL._tkinter_finder",
    "pymediainfo",
    "xxhash",
    "reportlab",
    # 缩略图服务内部动态导入；正式构建必须随包提供。
    "rawpy",
    "av",
]
# reportlab 的标准 14 字体宽度表与编码表是按需动态 import 的子模块
# （reportlab 5.0 起模块名变化，逐个列举易失效），整体收集最稳妥
hiddenimports += collect_submodules("reportlab.pdfbase")


a = Analysis(
    [ENTRY_SCRIPT],
    pathex=[str(PROJECT_ROOT / "DITWorkstation")],
    binaries=_collect_mediainfo_binaries() + _collect_ffmpeg_binaries(),
    # 随包分发用户手册（帮助菜单「用户手册...」在应用内渲染）
    datas=[
        (str(PROJECT_ROOT / "DITWorkstation" / "docs"), "docs"),
    ],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "unittest",
        "pydoc",
        "doctest",
        "pytest",
    ],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

if sys.platform == "darwin":
    # macOS: onedir 模式（PyInstaller 6.x 推荐，onefile+.app 已被弃用）
    # 可执行文件在 Contents/MacOS，依赖与数据在 Contents/Frameworks；
    # 运行时 sys._MEIPASS 指向 Contents/Frameworks（MediaInfo 查找依赖此路径）
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="DITWorkstation",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,  # GUI 应用，不显示终端
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity="-",  # adhoc 签名 + entitlements
        entitlements_file=str(Path(SPECPATH) / "DITWorkstation.entitlements.plist"),
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.zipfiles,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="DITWorkstation",
    )
    app = BUNDLE(
        coll,
        name="DITWorkstation.app",
        icon=None,  # TODO: 提供 icon.icns 后填入路径
        bundle_identifier="com.ditworkstation.app",
        info_plist={
            "CFBundleName": "DIT工作站",
            "CFBundleDisplayName": "DIT工作站",
            "CFBundleShortVersionString": APP_VERSION,
            "CFBundleVersion": BUILD_NUMBER,
            "NSHighResolutionCapable": True,
            "NSPhotoLibraryUsageDescription": "DIT工作站需要访问照片库以管理摄影素材。",
            "NSDesktopFolderUsageDescription": "DIT工作站需要读取桌面中由用户选择的摄影素材。",
            "NSDocumentsFolderUsageDescription": "DIT工作站需要读取文稿中由用户选择的项目和摄影素材。",
            "NSDownloadsFolderUsageDescription": "DIT工作站需要读取下载目录中由用户选择的摄影素材。",
            "NSRemovableVolumesUsageDescription": "DIT工作站需要读取用户选择的相机存储卡和外置素材盘。",
            "NSNetworkVolumesUsageDescription": "DIT工作站需要读取用户选择的网络素材卷。",
        },
    )
elif sys.platform == "win32":
    # Windows: 生成单文件可执行程序，带 longPathAware manifest（支持 >260 字符路径）
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="DITWorkstation",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,  # GUI 应用
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        manifest=str(Path(SPECPATH) / "DITWorkstation.manifest"),
    )
else:
    # 其他平台（Linux 等）：生成单文件可执行程序
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.zipfiles,
        a.datas,
        [],
        name="DITWorkstation",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,  # GUI 应用
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
