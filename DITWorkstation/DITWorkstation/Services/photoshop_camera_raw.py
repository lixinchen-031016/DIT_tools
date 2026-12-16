"""通过 Photoshop 脚本接口渲染 RAW，避免操作 Camera Raw 窗口和按键。"""

import json
import platform
import shutil
import threading
import time
from pathlib import Path

from DITWorkstation.Services.ps_skill_bridge import (
    PsSkillError,
    find_photoshop,
    run_command,
    summarize_process_error,
)

_PHOTOSHOP_LOCK = threading.Lock()


_WINDOWS_SCRIPT = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
try {
    $app = New-Object -ComObject Photoshop.Application
    $code = [IO.File]::ReadAllText($env:DIT_ACR_SCRIPT, [Text.Encoding]::UTF8)
    $result = $app.DoJavaScript($code)
    [Console]::WriteLine($result)
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""


def _execute_script(script_path: Path):
    system = platform.system()
    if system == "Windows":
        shell = shutil.which("powershell.exe")
        if not shell:
            raise PsSkillError("未找到 Windows PowerShell，无法调用 Photoshop COM。")
        proc = run_command(
            [
                shell,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-STA",
                "-Command",
                _WINDOWS_SCRIPT,
            ],
            timeout=190,
            script_path=script_path,
        )
        if proc.returncode:
            raise PsSkillError(
                "Photoshop COM 调用失败，请确认已安装并启动桌面版 Photoshop，且两款程序运行权限一致。"
                + summarize_process_error(proc)
            )
        return proc
    if system != "Darwin":
        raise PsSkillError("Photoshop 自动调整仅支持 macOS 和 Windows。")
    photoshop = find_photoshop()
    if photoshop is None:
        raise PsSkillError("未找到 Photoshop，无法执行 ACR 自动调整。")
    apple_script = (
        "on run argv\n"
        "set scriptFile to POSIX file (item 1 of argv) as alias\n"
        "set sourceCode to read scriptFile as «class utf8»\n"
        "with timeout of 180 seconds\n"
        f"tell application {json.dumps(str(photoshop), ensure_ascii=False)}\n"
        "return do javascript sourceCode\n"
        "end tell\nend timeout\nend run"
    )
    return run_command(
        ["/usr/bin/osascript", "-e", apple_script, str(script_path)], timeout=190
    )


def render_camera_raw(raw_path: Path, output: Path | None = None) -> str:
    """读取临时 RAW 和 XMP，返回渲染后的元数据，可同时导出 sRGB TIFF。"""
    metadata = raw_path.parent / "rendered.xml"
    script_path = raw_path.parent / "render.jsx"
    script = r"""
(function (DEADLINE, RAW_PATH, METADATA_PATH, OUTPUT_PATH) {
    var beforeCount = app.documents.length;
    var previousDialogs = app.displayDialogs;
    var previousDocument = app.documents.length ? app.activeDocument : null;
    var document = null;
    try {
        if (new Date().getTime() > DEADLINE) {
            throw new Error("请求已超时，请关闭 Photoshop 对话框后重试");
        }
        app.displayDialogs = DialogModes.NO;
        var descriptor = new ActionDescriptor();
        descriptor.putPath(charIDToTypeID("null"), new File(RAW_PATH));
        executeAction(charIDToTypeID("Opn "), descriptor, DialogModes.NO);
        if (app.documents.length <= beforeCount) {
            throw new Error("未打开新的 RAW 文档");
        }
        document = app.activeDocument;
        var metadataFile = new File(METADATA_PATH);
        metadataFile.encoding = "UTF8";
        if (!metadataFile.open("w")) {
            throw new Error("无法保存 ACR 计算结果");
        }
        metadataFile.write(document.xmpMetadata.rawData);
        metadataFile.close();
        if (OUTPUT_PATH) {
            document.flatten();
            document.convertProfile("sRGB IEC61966-2.1", Intent.RELATIVECOLORIMETRIC, true, true);
            document.bitsPerChannel = BitsPerChannelType.EIGHT;
            var options = new TiffSaveOptions();
            options.imageCompression = TIFFEncoding.TIFFLZW;
            options.embedColorProfile = true;
            document.saveAs(new File(OUTPUT_PATH), options, true, Extension.LOWERCASE);
        }
        return "DIT_CAMERA_RAW_SUCCESS";
    } catch (error) {
        throw new Error("Camera Raw 脚本第 " + error.line + " 行失败: " + error.message);
    } finally {
        if (document) {
            document.close(SaveOptions.DONOTSAVECHANGES);
        }
        app.displayDialogs = previousDialogs;
        if (previousDocument) {
            app.activeDocument = previousDocument;
        }
    }
}).apply(null,
"""
    with _PHOTOSHOP_LOCK:
        # 将路径作为 JS 参数一次性传入，避免文件名中的占位符被二次替换。
        args = [
            int((time.time() + 180) * 1000),
            raw_path.as_posix(),
            metadata.as_posix(),
            output.as_posix() if output else None,
        ]
        script_path.write_text(
            script.rstrip() + json.dumps(args) + ");", encoding="utf-8"
        )
        metadata.unlink(missing_ok=True)
        proc = _execute_script(script_path)
    if proc.returncode or "DIT_CAMERA_RAW_SUCCESS" not in proc.stdout:
        raise PsSkillError(
            (proc.stderr or proc.stdout).strip() or summarize_process_error(proc)
        )
    if output is not None and not output.is_file():
        raise PsSkillError("Photoshop 未生成预期的渲染文件。")
    if not metadata.is_file():
        raise PsSkillError("Photoshop 未返回 ACR 计算结果。")
    return metadata.read_text(encoding="utf-8-sig")
