"""RAW 转 JPG 服务与页面设置验证。"""

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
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
    assert len(progress) == 5


def test_dng_uses_rawpy_instead_of_unsupported_sidecar_adjustment(
    tmp_path, monkeypatch
):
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
        lambda *_args, **_kwargs: pytest.fail("DNG must not use sidecar export"),
    )

    result = ps_skill_bridge.RawToJpgService().convert(
        raw_file, output_dir, adjustments={"exposure": 0.5}
    )

    assert result["backend"] == "rawpy"
    assert "不通过 XMP sidecar 调整 DNG" in result["fallback_reason"]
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
