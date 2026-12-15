# Adobe Camera Raw / ps-skill 插件

此目录随 DIT 工作站分发上游 `ps-skill` 的脚本、参数目录、参考文档和可选导出扩展。
应用侧统一通过 `Services.ps_skill_bridge` 调用，并在 Camera Raw 不可用时回退到
`rawpy`。上游技能说明保存在 `SKILL.md`。

插件元数据由 `DITWorkstation.Plugins.registry` 管理。新增内建插件时，加入独立资源包
并注册 `PluginSpec`，将 UI、服务实现与通用应用壳层保持分离。
