"""扩展插件包。新功能按 PluginSpec 注册，避免插件实现散落到应用壳层。"""

from .registry import PluginSpec, get_plugin, get_plugins, register_plugin

__all__ = ["PluginSpec", "get_plugin", "get_plugins", "register_plugin"]
