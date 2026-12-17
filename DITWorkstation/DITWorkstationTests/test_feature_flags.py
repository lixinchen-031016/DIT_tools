"""专业版与普通版模式切换和入口策略测试。"""

import pytest
from DITWorkstation.App import config
from DITWorkstation.App.feature_flags import (
    USAGE_PRESETS,
    UsageMode,
    get_active_nav_index,
    get_active_nav_items,
    get_usage_mode,
    get_usage_preset,
    is_enabled,
    is_nav_enabled,
    is_personal_mode,
    set_usage_mode,
)
from DITWorkstation.App.navigation import NAV_ITEMS
from DITWorkstation.Utils import common


@pytest.fixture(autouse=True)
def _isolate_usage_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(
        common, "_get_settings_path", lambda: tmp_path / "settings.json"
    )
    monkeypatch.setattr(config, "usage_mode", "professional")


def test_missing_usage_mode_defaults_to_professional():
    assert get_usage_mode() == UsageMode.PROFESSIONAL
    assert not is_personal_mode()


@pytest.mark.parametrize("legacy", ["minimal", "personal"])
def test_legacy_modes_migrate_to_personal(legacy, monkeypatch):
    monkeypatch.setattr(config, "usage_mode", legacy)
    assert get_usage_mode() == UsageMode.PERSONAL
    assert is_personal_mode()


def test_invalid_usage_mode_falls_back_to_professional(monkeypatch):
    monkeypatch.setattr(config, "usage_mode", "unknown")
    assert get_usage_mode() == UsageMode.PROFESSIONAL


def test_set_usage_mode_persists_and_restores(monkeypatch):
    set_usage_mode(UsageMode.PERSONAL)
    assert common.load_app_settings()["usage_mode"] == "personal"
    monkeypatch.setattr(config, "usage_mode", "professional")
    common.apply_saved_config()
    assert get_usage_mode() == UsageMode.PERSONAL


def test_set_usage_mode_rejects_unknown_value():
    with pytest.raises(ValueError):
        set_usage_mode("unknown")


def test_professional_mode_has_all_supported_navigation():
    assert [key for key, _, _ in get_active_nav_items()] == [
        key for key, _, _ in NAV_ITEMS
    ]


def test_personal_mode_has_only_home_import_backup(monkeypatch):
    monkeypatch.setattr(config, "usage_mode", "personal")
    assert [key for key, _, _ in get_active_nav_items()] == [
        "dashboard",
        "import",
        "backup",
    ]
    assert [get_active_nav_index(key) for key in ("dashboard", "import", "backup")] == [
        0,
        1,
        2,
    ]
    assert not is_nav_enabled("library")
    assert not is_nav_enabled("raw")
    assert is_enabled("workspace_selector")


def test_professional_and_personal_presets_have_two_modes():
    assert set(USAGE_PRESETS) == set(UsageMode)
    assert get_usage_preset(UsageMode.PROFESSIONAL).navigation is None
    assert get_usage_preset(UsageMode.PERSONAL).navigation == {
        "dashboard": "首页",
        "import": "导入",
        "backup": "备份",
    }
