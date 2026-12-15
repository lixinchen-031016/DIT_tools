"""通过 Photoshop 脚本接口渲染 RAW，避免操作 Camera Raw 窗口和按键。"""

import json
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


def render_camera_raw(raw_path: Path, output: Path | None = None) -> str:
    """读取临时 RAW 和 XMP，返回渲染后的元数据，可同时导出 sRGB TIFF。"""
    photoshop = find_photoshop()
    if photoshop is None:
        raise PsSkillError("未找到 Photoshop，无法执行 ACR 自动调整。")
    metadata = raw_path.parent / "rendered.xmp"
    script_path = raw_path.parent / "render.jsx"
    script = r"""
(function () {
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
}());
"""
    apple_script = (
        f"set scriptFile to POSIX file {json.dumps(str(script_path))} as alias\n"
        "set sourceCode to read scriptFile as «class utf8»\n"
        "with timeout of 180 seconds\n"
        f"tell application {json.dumps(str(photoshop))}\n"
        "do javascript sourceCode\n"
        "end tell\nend timeout"
    )
    with _PHOTOSHOP_LOCK:
        script = script.replace("DEADLINE", str(int((time.time() + 180) * 1000)))
        script = script.replace("RAW_PATH", json.dumps(str(raw_path)))
        script = script.replace("METADATA_PATH", json.dumps(str(metadata)))
        script = script.replace(
            "OUTPUT_PATH", json.dumps(str(output)) if output else "null"
        )
        script_path.write_text(script, encoding="utf-8")
        proc = run_command(["/usr/bin/osascript", "-e", apple_script], timeout=190)
    if proc.returncode or "DIT_CAMERA_RAW_SUCCESS" not in proc.stdout:
        raise PsSkillError(
            (proc.stderr or proc.stdout).strip() or summarize_process_error(proc)
        )
    if output is not None and not output.is_file():
        raise PsSkillError("Photoshop 未生成预期的渲染文件。")
    if not metadata.is_file():
        raise PsSkillError("Photoshop 未返回 ACR 计算结果。")
    return metadata.read_text(encoding="utf-8-sig")
