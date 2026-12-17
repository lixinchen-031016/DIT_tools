"""两种界面模式共享同一数据库、工作区和项目。"""

from dataclasses import dataclass
from enum import Enum

from DITWorkstation.App import config
from DITWorkstation.App.navigation import NAV_ITEMS


class UsageMode(str, Enum):
    PROFESSIONAL = "professional"
    PERSONAL = "personal"


@dataclass(frozen=True)
class UsagePreset:
    label: str
    navigation: dict[str, str] | None = None
    disabled: frozenset[str] = frozenset()


USAGE_PRESETS = {
    UsageMode.PROFESSIONAL: UsagePreset("专业版"),
    UsageMode.PERSONAL: UsagePreset(
        "普通版（个人版）",
        {"dashboard": "首页", "import": "导入", "backup": "备份"},
        frozenset(
            {
                "shooting_log",
                "ratings",
                "report",
                "project_templates",
                "archive_restore",
                "audit_panel",
                "sop_guide",
                "card_automation",
                "kiosk_mode",
                "task_history",
            }
        ),
    ),
}


def get_usage_mode() -> UsageMode:
    """兼容原三版的配置，未知值沿用完整工作流。"""
    raw = getattr(config, "usage_mode", None)
    if raw in ("minimal", "personal"):
        return UsageMode.PERSONAL
    return UsageMode.PROFESSIONAL


def set_usage_mode(mode: UsageMode | str) -> None:
    from DITWorkstation.Utils import save_app_settings

    mode = UsageMode(mode)
    save_app_settings(usage_mode=mode.value)
    config.usage_mode = mode.value


def get_usage_preset(mode: UsageMode | str | None = None) -> UsagePreset:
    return USAGE_PRESETS[get_usage_mode() if mode is None else UsageMode(mode)]


def is_personal_mode() -> bool:
    return get_usage_mode() == UsageMode.PERSONAL


def is_enabled(feature: str) -> bool:
    return feature not in get_usage_preset().disabled


def get_active_nav_items() -> list[tuple[str, str, str]]:
    labels = get_usage_preset().navigation
    if labels is None:
        return list(NAV_ITEMS)
    tips = {"dashboard": "工作区、项目与素材检索", "import": "校验、复制与 RAW 提取"}
    return [(k, labels[k], tips.get(k, tip)) for k, _, tip in NAV_ITEMS if k in labels]


def get_active_nav_index(key: str) -> int | None:
    return next(
        (i for i, item in enumerate(get_active_nav_items()) if item[0] == key), None
    )


def is_nav_enabled(key: str) -> bool:
    return get_active_nav_index(key) is not None
