"""轻量内建插件注册表。

插件以稳定 id、版本、入口和资源目录描述。注册表只管理发现与元数据，
业务服务仍由应用服务层调用，避免插件管理器耦合 UI 或外部进程。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PluginSpec:
    plugin_id: str
    name: str
    version: str
    entry_module: str
    resource_package: str
    description: str = ""


_PLUGINS: dict[str, PluginSpec] = {}


def register_plugin(spec: PluginSpec) -> PluginSpec:
    if not spec.plugin_id or not spec.entry_module:
        raise ValueError("插件必须声明 plugin_id 和 entry_module")
    existing = _PLUGINS.get(spec.plugin_id)
    if existing is not None and existing != spec:
        raise ValueError(f"插件 id 已注册：{spec.plugin_id}")
    _PLUGINS[spec.plugin_id] = spec
    return spec


def get_plugin(plugin_id: str) -> PluginSpec | None:
    return _PLUGINS.get(plugin_id)


def get_plugins() -> tuple[PluginSpec, ...]:
    return tuple(_PLUGINS.values())
