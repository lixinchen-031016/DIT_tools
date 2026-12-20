"""工具模块。

UI 线程工具（workers）与文件扫描器（scanner）按需惰性导出：
Services / App / Models 只需 logger、路径与单例获取函数时，不会因为
`import DITWorkstation.Utils` 而连带加载 PySide6，避免业务层隐式依赖 UI 框架。
"""

from typing import TYPE_CHECKING

from .common import (
    Logger,
    add_recent_path,
    apply_macos_storage_exclusions,
    apply_saved_config,
    calculate_speed,
    clear_recent_paths,
    copy_file_metadata,
    count_recent_paths,
    delete_log_files,
    ensure_directory,
    ensure_user_writable,
    export_settings,
    file_created_timestamp,
    find_overwrite_conflicts,
    format_exception_message,
    format_size,
    generate_log_message,
    generate_timestamp,
    get_asset_relink_service,
    get_checksum_service,
    get_db_service,
    get_file_extension,
    get_file_stem,
    get_last_settings_warnings,
    get_metadata_service,
    get_mount_source,
    get_recent_paths,
    get_relative_path,
    get_report_service,
    get_thumbnail_service,
    import_settings,
    is_directory,
    is_file,
    is_network_or_synced_path,
    is_writable_directory,
    list_subdirectories,
    load_app_settings,
    log_files_summary,
    logger,
    normalize_name_key,
    normalize_path,
    now_local,
    now_local_iso,
    open_in_file_manager,
    open_macos_privacy_settings,
    parse_iso_datetime,
    path_exists,
    path_is_within,
    path_key,
    pick_directory,
    pick_open_file,
    pick_save_file,
    reset_singletons,
    resolve_project_directory,
    safe_slot,
    sanitize_filename,
    save_app_settings,
    volume_is_case_sensitive,
)

#: 惰性导出：名称 → 所在子模块。首次访问时才导入，避免拉起 PySide6。
_LAZY_EXPORTS = {
    "SimpleWorkerThread": "workers",
    "WorkerSignals": "workers",
    "WorkerThread": "workers",
    "iter_scan_files": "scanner",
    "scan_files": "scanner",
}

if TYPE_CHECKING:  # 仅为类型检查器声明惰性导出的符号
    from .scanner import iter_scan_files, scan_files
    from .workers import SimpleWorkerThread, WorkerSignals, WorkerThread


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    module = import_module(f".{module_name}", __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "Logger",
    "SimpleWorkerThread",
    "WorkerSignals",
    "WorkerThread",
    "add_recent_path",
    "apply_macos_storage_exclusions",
    "apply_saved_config",
    "calculate_speed",
    "clear_recent_paths",
    "copy_file_metadata",
    "count_recent_paths",
    "delete_log_files",
    "ensure_directory",
    "ensure_user_writable",
    "export_settings",
    "file_created_timestamp",
    "find_overwrite_conflicts",
    "format_exception_message",
    "format_size",
    "generate_log_message",
    "generate_timestamp",
    "get_asset_relink_service",
    "get_checksum_service",
    "get_db_service",
    "get_file_extension",
    "get_file_stem",
    "get_last_settings_warnings",
    "get_metadata_service",
    "get_mount_source",
    "get_recent_paths",
    "get_relative_path",
    "get_report_service",
    "get_thumbnail_service",
    "import_settings",
    "is_directory",
    "is_file",
    "is_network_or_synced_path",
    "is_writable_directory",
    "iter_scan_files",
    "list_subdirectories",
    "load_app_settings",
    "log_files_summary",
    "logger",
    "normalize_name_key",
    "normalize_path",
    "now_local",
    "now_local_iso",
    "open_in_file_manager",
    "open_macos_privacy_settings",
    "parse_iso_datetime",
    "path_exists",
    "path_is_within",
    "path_key",
    "pick_directory",
    "pick_open_file",
    "pick_save_file",
    "reset_singletons",
    "resolve_project_directory",
    "safe_slot",
    "sanitize_filename",
    "save_app_settings",
    "scan_files",
    "volume_is_case_sensitive",
]
