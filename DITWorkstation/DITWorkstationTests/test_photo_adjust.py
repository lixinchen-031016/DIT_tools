"""RAW 转 JPG 服务与页面设置验证。"""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from DITWorkstation.Services import photoshop_camera_raw as acr
from DITWorkstation.Services import ps_skill_bridge
from DITWorkstation.Views.photo_adjust_view import PhotoAdjustView
from PIL import Image


class FakeRaw:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def postprocess(self, **_kwargs):
        return np.full((12, 16, 3), 128, dtype=np.uint8)


def test_raw_to_jpg_fallback_applies_adjustments_and_quality(tmp_path, monkeypatch):
    raw_file = tmp_path / "sample.cr2"
    raw_file.write_bytes(b"fixture")
    output_dir = tmp_path / "jpg"
    monkeypatch.setattr(ps_skill_bridge, "resolve_ps_skill_dir", lambda **_kwargs: None)
    monkeypatch.setattr(ps_skill_bridge, "find_photoshop", lambda: None)
    postprocess_options = []

    class RecordingRaw(FakeRaw):
        def postprocess(self, **kwargs):
            postprocess_options.append(kwargs)
            return super().postprocess(**kwargs)

    monkeypatch.setitem(
        sys.modules, "rawpy", SimpleNamespace(imread=lambda _path: RecordingRaw())
    )

    result = ps_skill_bridge.RawToJpgService().convert(
        raw_file,
        output_dir,
        adjustments={"exposure": 0.5, "highlights": -20, "shadows": 30},
        quality=76,
    )

    output = output_dir / "sample.jpg"
    assert result["status"] == "success"
    assert result["output"] == str(output)
    assert result["backend"] == "rawpy"
    assert result["automatic_per_photo"] is True
    assert "ps-skill 或 Photoshop 不可用" in result["fallback_reason"]
    assert output.is_file()
    with Image.open(output) as image:
        assert image.format == "JPEG"
        assert image.size == (16, 12)
    assert postprocess_options[0]["no_auto_bright"] is False


def test_raw_to_jpg_refuses_existing_output_by_default(tmp_path):
    raw_file = tmp_path / "sample.cr2"
    raw_file.write_bytes(b"fixture")
    output_dir = tmp_path / "jpg"
    output_dir.mkdir()
    output = output_dir / "sample.jpg"
    output.write_bytes(b"keep")

    with pytest.raises(ps_skill_bridge.PsSkillError, match="输出文件已存在"):
        ps_skill_bridge.RawToJpgService().convert(raw_file, output_dir)

    assert output.read_bytes() == b"keep"


def test_convert_many_uses_shared_settings_and_reports_partial_results(
    tmp_path, monkeypatch
):
    first = tmp_path / "first.cr2"
    second = tmp_path / "second.nef"
    third = tmp_path / "third.arw"
    for path in (first, second, third):
        path.write_bytes(b"fixture")
    output = tmp_path / "jpg"
    output.mkdir()
    (output / "second.jpg").write_bytes(b"keep")
    calls = []

    def convert(_self, raw_file, _output_dir, **kwargs):
        calls.append((Path(raw_file), kwargs))
        if Path(raw_file) == third:
            raise ps_skill_bridge.PsSkillError("解码失败")
        return {
            "status": "success",
            "output": str(output / f"{Path(raw_file).stem}.jpg"),
        }

    monkeypatch.setattr(ps_skill_bridge.RawToJpgService, "convert", convert)
    progress = []
    result = ps_skill_bridge.RawToJpgService().convert_many(
        [first, second, third],
        output,
        adjustments={"exposure": 0.5},
        auto_tone=True,
        quality=83,
        progress_callback=lambda *values: progress.append(values),
    )

    assert result["succeeded"] == 1
    assert result["skipped"] == 1
    assert result["failed"] == 1
    assert len(calls) == 2
    assert calls[0][1]["adjustments"] == {"exposure": 0.5}
    assert calls[0][1]["auto_tone"] is True
    assert calls[0][1]["quality"] == 83
    assert [item[1] for item in progress] == [0, 1 / 3, 1 / 3, 2 / 3, 2 / 3, 1]


@pytest.mark.parametrize(
    ("system", "backend"),
    [("Darwin", "photoshop"), ("Windows", "photoshop"), ("Linux", "rawpy")],
)
def test_dng_backend_by_platform(tmp_path, monkeypatch, system, backend):
    monkeypatch.setattr(ps_skill_bridge.platform, "system", lambda: system)
    raw_file = tmp_path / "sample.dng"
    raw_file.write_bytes(b"fixture")
    output_dir = tmp_path / "jpg"
    monkeypatch.setattr(
        ps_skill_bridge, "resolve_ps_skill_dir", lambda **_kwargs: tmp_path
    )
    monkeypatch.setattr(ps_skill_bridge, "resolve_ps_python", lambda: "/python")
    monkeypatch.setattr(ps_skill_bridge, "find_photoshop", lambda: "/Photoshop.app")
    monkeypatch.setitem(
        sys.modules, "rawpy", SimpleNamespace(imread=lambda _path: FakeRaw())
    )
    monkeypatch.setattr(
        ps_skill_bridge.RawToJpgService,
        "_export_with_skill",
        lambda *_args, **_kwargs: {"exposure": 0.25},
    )

    result = ps_skill_bridge.RawToJpgService().convert(
        raw_file, output_dir, adjustments={"exposure": 0.5}
    )

    assert result["backend"] == backend
    if backend == "photoshop":
        assert result["applied_adjustments"] == {"exposure": 0.25}
    else:
        assert "ps-skill 或 Photoshop 不可用" in result["fallback_reason"]
        assert (output_dir / "sample.jpg").is_file()


def test_publish_jpeg_keeps_no_overwrite_atomic(tmp_path):
    temporary = tmp_path / "rendered.jpg"
    temporary.write_bytes(b"new")
    output = tmp_path / "existing.jpg"
    output.write_bytes(b"old")

    with pytest.raises(FileExistsError):
        ps_skill_bridge.publish_jpeg(temporary, output, overwrite=False)

    assert output.read_bytes() == b"old"


def test_read_acr_values_from_xmp():
    metadata = """<x:xmpmeta xmlns:x="adobe:ns:meta/" xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
        xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"><rdf:RDF><rdf:Description
        crs:Exposure2012="+0.40" crs:Highlights2012="-66" crs:Temperature="5050"/></rdf:RDF></x:xmpmeta>"""

    assert ps_skill_bridge.RawToJpgService._read_acr_values(metadata) == {
        "exposure": 0.4,
        "highlights": -66.0,
        "temperature": 5050.0,
    }


def test_photo_adjust_view_exposes_quality_and_camera_raw_ranges():
    view = PhotoAdjustView()
    try:
        assert view.quality_spin.minimum() == 1
        assert view.quality_spin.maximum() == 100
        assert view.quality_spin.value() == 90
        assert view.auto_tone_check.isChecked()
        assert not view.auto_tone_check.isEnabled()
        assert view.adjustment_controls["exposure"].minimum() == -5
        assert view.adjustment_controls["exposure"].maximum() == 5
        assert view.adjustment_controls["highlights"].minimum() == -100
        assert view.adjustment_controls["highlights"].maximum() == 100
    finally:
        view.deleteLater()


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_photoshop_batch_platforms(system, tmp_path, monkeypatch):
    monkeypatch.setattr(acr.platform, "system", lambda: system)
    monkeypatch.setattr(acr.shutil, "which", lambda _: "powershell.exe")
    for module in (acr, ps_skill_bridge):
        monkeypatch.setattr(
            module, "find_photoshop", lambda: Path("/Applications/Adobe Photoshop.app")
        )
    monkeypatch.setattr(
        ps_skill_bridge,
        "resolve_ps_python",
        lambda: pytest.fail("系统 Python 不应参与内置插件处理"),
    )
    monkeypatch.delenv("PS_SKILL_DIR", raising=False)
    monkeypatch.setattr(ps_skill_bridge.config, "ps_skill_dir", "")
    files = [tmp_path / "中文 A.ARW", tmp_path / "中文 B.NEF"]
    for path in files:
        path.write_bytes(b"RAW")
    calls = []

    def run(command, **kwargs):
        if system == "Windows":
            assert command[0] == "powershell.exe"
            assert (
                "Photoshop.Application" in command[-1] and "DoJavaScript" in command[-1]
            )
            script = kwargs["script_path"]
        else:
            assert command[0] == "/usr/bin/osascript"
            script = Path(command[-1])
        assert "TIFFLZW" in script.read_text(encoding="utf-8")
        folder = script.parent
        xmp = (folder / "input.xmp").read_text(encoding="utf-8")
        calls.append(xmp)
        exposure = 0.65 if len(calls) == 1 else -0.5
        contrast = 22 if len(calls) == 3 else 3
        (folder / "rendered.xml").write_text(
            f'<x xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:Exposure2012="{exposure}" crs:Contrast2012="{contrast}"/>',
            encoding="utf-8",
        )
        if len(calls) != 2:
            Image.new("RGB", (16, 12)).save(folder / "render.tif")
        return subprocess.CompletedProcess(command, 0, "DIT_CAMERA_RAW_SUCCESS", "")

    monkeypatch.setattr(acr, "run_command", run)
    result = ps_skill_bridge.RawToJpgService().convert_many(
        files, tmp_path, per_photo={str(files[1]): {"contrast": 22}}
    )
    assert result["succeeded"] == 2, result
    assert [item["applied_adjustments"]["exposure"] for item in result["results"]] == [
        0.65,
        -0.5,
    ]
    assert len(calls) == 3
    assert all('crs:AutoTone="True"' in text for text in calls[:2])
    assert 'crs:AutoTone="False"' in calls[2]
    assert ps_skill_bridge.RawToJpgService._read_acr_values(calls[2])["contrast"] == 22
    assert not list(tmp_path.glob("*.xmp"))


def test_windows_com_failure_falls_back(tmp_path, monkeypatch):
    raw = tmp_path / "A.NEF"
    raw.touch()
    monkeypatch.setattr(acr.platform, "system", lambda: "Windows")
    monkeypatch.setattr(acr.shutil, "which", lambda _: "powershell.exe")
    monkeypatch.setattr(
        acr,
        "run_command",
        lambda *a, **kw: subprocess.CompletedProcess([], 1, "", "COM unavailable"),
    )
    monkeypatch.setitem(
        sys.modules, "rawpy", SimpleNamespace(imread=lambda _: FakeRaw())
    )
    result = ps_skill_bridge.RawToJpgService().convert(raw, tmp_path)
    assert result["backend"] == "rawpy"
    assert "COM unavailable" in result["fallback_reason"]


def test_per_photo_controls(tmp_path):
    view = PhotoAdjustView()
    try:
        view.raw_files = [tmp_path / "a.ARW", tmp_path / "b.ARW"]
        view._refresh_file_list()
        view.adjustment_controls["exposure"].setValue(0.55)
        view.custom_wb_check.setChecked(True)
        view.temperature_spin.setValue(4800)
        view.file_list.setCurrentRow(1)
        assert not view.custom_wb_check.isChecked()
        assert view.adjustment_controls["exposure"].value() == 0
        view.adjustment_controls["contrast"].setValue(20)
        view.file_list.setCurrentRow(0)
        assert view.temperature_spin.value() == 4800
        assert view.adjustment_controls["exposure"].value() == 0.55
        assert view._settings[view.raw_files[1]] == {"contrast": 20}
        view._reset_current()
        assert view.raw_files[0] not in view._settings
        view._remove_current()
        assert view.adjustment_controls["contrast"].value() == 20
    finally:
        view.deleteLater()


@pytest.mark.skipif(sys.platform != "win32", reason="需要 Windows PowerShell")
def test_windows_powershell_utf8_transport(tmp_path, monkeypatch):
    """在 Windows 构建机运行真实 PowerShell，仅替代 Photoshop COM 对象。"""
    script = tmp_path / "照片 'A' & B.jsx"
    script.write_text("中文路径", encoding="utf-8")
    fake = """
function New-Object([string]$ComObject) {
    if ($ComObject -ne 'Photoshop.Application') { throw 'Unexpected COM class' }
    $obj = [pscustomobject]@{}
    $obj | Add-Member -MemberType ScriptMethod -Name DoJavaScript -Value {
        param($code)
        return $code
    }
    return $obj
}
"""
    monkeypatch.setattr(acr, "_WINDOWS_SCRIPT", fake + acr._WINDOWS_SCRIPT)
    assert acr._execute_script(script).stdout.strip() == "中文路径"
