#!/usr/bin/env python3
"""psraw 流程的无第三方依赖自测。"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import psraw


class PsrawTests(unittest.TestCase):
    def test_default_sidecar_has_requested_profile_and_upright(self) -> None:
        text = psraw.build_sidecar_text(None, psraw.default_settings())
        ET.fromstring(text)
        self.assertEqual(psraw._attribute(text, "crs:CameraProfile"), "Adobe Standard")
        self.assertEqual(psraw._attribute(text, "crs:PerspectiveUpright"), "0")
        self.assertEqual(psraw._attribute(text, "crs:AutoTone"), "True")
        self.assertEqual(psraw._attribute(text, "crs:WhiteBalance"), "As Shot")
        self.assertEqual(psraw._attribute(text, "crs:LuminanceSmoothing"), "50")
        self.assertIn("0, 5", psraw._curve_points(text))
        self.assertIn("255, 242", psraw._curve_points(text))

    def test_apply_and_inspect_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "sample.ARW"
            raw.touch()
            text = psraw.build_sidecar_text(None, psraw.default_settings())
            psraw.write_atomic(psraw.sidecar_path(raw), text)

            result = psraw.inspect_sidecar(psraw.sidecar_path(raw))
            self.assertTrue(result["valid"], result["issues"])
            self.assertEqual(result["camera_profile"], "Adobe Standard")
            self.assertEqual(result["upright"], "0")

    def test_version_native_template_preserves_version_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            template = Path(temporary) / "camera-raw-12-zeroed.xmp"
            template.write_text(
                psraw.BASE_XMP.replace(
                    'crs:Version="16.0"',
                    'crs:Version="12.4"',
                ),
                encoding="utf-8",
            )
            text = psraw.build_sidecar_text(
                None,
                psraw.default_settings(),
                template_path=template,
            )
            self.assertEqual(psraw._attribute(text, "crs:Version"), "12.4")
            self.assertEqual(psraw._attribute(text, "crs:ProcessVersion"), "11.0")
            self.assertEqual(
                psraw._attribute(text, "crs:CameraProfile"), "Adobe Standard"
            )
            self.assertEqual(psraw._attribute(text, "crs:PerspectiveUpright"), "0")

    def test_preset_alias_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            preset_dir = root / "Premium" / "Adaptive - Portrait"
            preset_dir.mkdir(parents=True)
            preset = preset_dir / "Polished Portrait.xmp"
            preset.write_text(
                psraw.BASE_XMP.replace(
                    "Adobe Standard Neutral Upright", "Polished Portrait"
                ),
                encoding="utf-8",
            )

            previous = os.environ.get("CAMERA_RAW_SETTINGS_ROOTS")
            os.environ["CAMERA_RAW_SETTINGS_ROOTS"] = str(root)
            try:
                resolved, state = psraw.resolve_preset("精美人像")
            finally:
                if previous is None:
                    os.environ.pop("CAMERA_RAW_SETTINGS_ROOTS", None)
                else:
                    os.environ["CAMERA_RAW_SETTINGS_ROOTS"] = previous

            self.assertEqual(state, "found")
            self.assertEqual(resolved, preset.resolve())

    def test_parameter_catalog_contains_high_frequency_adjustments(self) -> None:
        catalog = psraw.load_parameter_catalog()
        self.assertGreaterEqual(len(catalog["parameters"]), 90)
        exposure = psraw.resolve_parameter("曝光")
        self.assertEqual(exposure["xmp"], "crs:Exposure2012")
        self.assertEqual(exposure["min"], -5)
        self.assertEqual(exposure["max"], 5)
        for parameter in catalog["parameters"]:
            self.assertTrue(parameter["key"])
            self.assertTrue(parameter["xmp"].startswith("crs:"))
            self.assertIn(
                parameter["type"], {"number", "integer", "boolean", "enum", "string"}
            )

    def test_adjust_only_changes_requested_fields(self) -> None:
        text = psraw.build_sidecar_text(
            None,
            psraw.default_settings(protect_detail=False),
        )
        requests = [
            (psraw.resolve_parameter("曝光"), "0.5", "absolute"),
            (psraw.resolve_parameter("对比度"), "15", "relative"),
        ]
        adjusted, changes = psraw.apply_adjustment_requests(text, requests, clamp=False)
        self.assertEqual(psraw._attribute(adjusted, "crs:Exposure2012"), "+0.50")
        self.assertEqual(psraw._attribute(adjusted, "crs:Contrast2012"), "+15")
        self.assertEqual(
            psraw._attribute(adjusted, "crs:CameraProfile"), "Adobe Standard"
        )
        self.assertEqual(len(changes), 2)

    def test_chinese_instruction_direction(self) -> None:
        parsed = psraw.parse_instruction("曝光提高0.5档，高光降低20，对比度设为15")
        values = {item[0]["key"]: item for item in parsed}
        self.assertEqual(values["exposure"][1:], ("0.5", "relative"))
        self.assertEqual(values["highlights"][1:], ("-20", "relative"))
        self.assertEqual(values["contrast"][1:], ("15", "absolute"))

    def test_target_normalization_and_cloud_lightroom_rejected(self) -> None:
        self.assertEqual(psraw.normalize_target("auto"), "auto")
        self.assertEqual(psraw.normalize_target("ACR"), "camera-raw")
        self.assertEqual(psraw.normalize_target("camera_raw"), "camera-raw")
        self.assertEqual(
            psraw.normalize_target("Lightroom Classic"), "lightroom-classic"
        )
        self.assertEqual(psraw.normalize_target("lrc"), "lightroom-classic")
        with self.assertRaises(psraw.WorkflowError):
            psraw.normalize_target("lightroom-cloud")
        with self.assertRaises(psraw.WorkflowError):
            psraw.normalize_target("unknown-app")
        profile = psraw.target_profile("lightroom-classic")
        self.assertEqual(profile["dng_sidecar"], "unsupported")

    def test_dng_is_skipped_by_default_and_forced_only_when_asked(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "a.ARW").touch()
            (root / "b.dng").touch()
            default_files = psraw.iter_raw_files(root)
            self.assertEqual([path.name for path in default_files], ["a.ARW"])
            self.assertEqual(
                [path.name for path in psraw.iter_dng_files(root)],
                ["b.dng"],
            )
            forced_files = psraw.iter_raw_files(root, include_dng=True)
            self.assertEqual(
                [path.name for path in forced_files],
                ["a.ARW", "b.dng"],
            )

    def test_lightroom_chinese_terminology_is_parsed_to_shared_keys(self) -> None:
        parsed = psraw.parse_instruction(
            "曝光度提高0.3，去除朦胧20，白色色阶设为-10，黑色色阶加5，裁剪后暗角设为-15，颗粒粗糙度设为40"
        )
        values = {item[0]["key"]: item[1:] for item in parsed}
        self.assertEqual(values["exposure"], ("0.3", "relative"))
        self.assertEqual(values["dehaze"], ("-20", "relative"))
        self.assertEqual(values["whites"], ("-10", "absolute"))
        self.assertEqual(values["blacks"], ("5", "relative"))
        self.assertEqual(values["post_crop_vignette_amount"], ("-15", "absolute"))
        self.assertEqual(values["grain_frequency"], ("40", "absolute"))

    def test_lightroom_legacy_preset_root_is_searched_for_lightroom_target(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            preset_dir = root / "User Presets"
            preset_dir.mkdir()
            preset = preset_dir / "Dual Target Test Preset.xmp"
            preset.write_text(
                psraw.BASE_XMP.replace(
                    "Adobe Standard Neutral Upright", "Dual Target Test Preset"
                ),
                encoding="utf-8",
            )
            previous = os.environ.get("LIGHTROOM_PRESET_ROOTS")
            os.environ["LIGHTROOM_PRESET_ROOTS"] = str(root)
            try:
                resolved, state = psraw.resolve_preset(
                    "Dual Target Test Preset", target="lightroom-classic"
                )
            finally:
                if previous is None:
                    os.environ.pop("LIGHTROOM_PRESET_ROOTS", None)
                else:
                    os.environ["LIGHTROOM_PRESET_ROOTS"] = previous
            self.assertEqual(state, "found")
            self.assertEqual(resolved, preset.resolve())
            # Camera Raw 目标不扫描 Lightroom 旧目录，找不到时按显式名称报错。
            with self.assertRaises(psraw.WorkflowError):
                psraw.resolve_preset("Dual Target Test Preset", target="camera-raw")

    def test_targets_catalog_exposes_dual_target_matrix(self) -> None:
        catalog = psraw.load_parameter_catalog()
        self.assertIn("camera-raw", catalog["targets"])
        self.assertIn("lightroom-classic", catalog["targets"])
        self.assertIn("lightroom-cloud", catalog["targets"])
        self.assertIn("auto_tone", catalog["compat_overrides"])
        self.assertTrue(catalog.get("target_differences"))
        self.assertIn("shared_engine", catalog)

    def test_export_is_an_optional_extension(self) -> None:
        parser = psraw.build_parser()
        subparsers = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        self.assertNotIn("export", subparsers.choices)
        self.assertEqual(
            set(subparsers.choices),
            {"plan", "apply", "inspect", "open", "parameters", "adjust", "targets"},
        )
        extension = (
            Path(__file__).resolve().parents[1]
            / "extensions"
            / "export"
            / "psraw_export.py"
        )
        self.assertTrue(extension.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
