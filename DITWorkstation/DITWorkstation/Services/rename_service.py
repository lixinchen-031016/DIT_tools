"""文件重命名服务

MetadataService 已拆离到 metadata_service.py（两者零耦合）。
向后兼容：MetadataService 已拆离，请直接导入 metadata_service。
"""

import re
from collections.abc import Callable
from pathlib import Path

from DITWorkstation.Models import OperationResult, OperationStatus, RenameRule
from DITWorkstation.Utils import logger, now_local, sanitize_filename


def _same_file(left: Path, right: Path) -> bool:
    """判断两个路径是否指向同一文件（大小写不敏感文件系统友好）。"""
    try:
        return left.samefile(right)
    except (OSError, ValueError):
        return False


class RenameService:
    """文件重命名服务"""

    def __init__(self):
        self.last_errors: list[str] = []

    def preview_rename(
        self, files: list[str], rule: RenameRule
    ) -> list[tuple[str, str]]:
        """
        预览重命名结果

        Args:
            files: 文件路径列表
            rule: 重命名规则

        Returns:
            [(原路径, 新路径)] 列表
        """
        results = []
        for i, file_path in enumerate(sorted(files)):
            path = Path(file_path)
            new_name = self._generate_name(path, rule, i)
            new_path = str(path.parent / new_name)
            results.append((file_path, new_path))
        return results

    def execute_rename(
        self,
        files: list[str],
        rule: RenameRule,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[tuple[str, str]]:
        """
        执行重命名

        Args:
            files: 文件路径列表
            rule: 重命名规则
            progress_callback: 进度回调 (current, total, filename)，
                current 从1开始，每处理一个文件后调用一次

        Returns:
            [(原路径, 新路径)] 成功重命名的列表
        """
        rename_pairs = self.preview_rename(files, rule)
        results = []
        self.last_errors = []
        total = len(rename_pairs)

        for i, (old_path, new_path) in enumerate(rename_pairs):
            old = Path(old_path)
            new = Path(new_path)

            if not old.exists():
                if progress_callback:
                    progress_callback(i + 1, total, new.name)
                continue

            if old == new:
                if progress_callback:
                    progress_callback(i + 1, total, new.name)
                continue

            # samefile 可准确区分「仅大小写不同但指向同一文件」与
            # 「另一个已存在的同名文件」，无需假设文件系统是否区分大小写。
            same_location = new.exists() and _same_file(old, new)
            # 避免覆盖已有文件；仅大小写变化不算冲突
            if not same_location and new.exists():
                stem = new.stem
                suffix = new.suffix
                counter = 1
                while new.exists():
                    new = new.parent / f"{stem}_{counter}{suffix}"
                    counter += 1

            try:
                if same_location:
                    # 大小写不敏感文件系统上，直接改大小写可能失败；用临时名中转
                    temp = old.with_name(f"{old.name}.dit-case-tmp")
                    counter = 1
                    while temp.exists():
                        temp = old.with_name(f"{old.name}.dit-case-tmp{counter}")
                        counter += 1
                    old.rename(temp)
                    try:
                        temp.rename(new)
                    except OSError:
                        if temp.exists():
                            temp.rename(old)
                        raise
                else:
                    old.rename(new)
            except OSError as exc:
                error = f"{old_path}: {exc}"
                self.last_errors.append(error)
                logger.error(f"批量重命名失败: {error}")
                if progress_callback:
                    progress_callback(i + 1, total, f"失败: {old.name}")
                continue
            results.append((old_path, str(new)))

            if progress_callback:
                progress_callback(i + 1, total, new.name)

        return results

    def _generate_name(self, path: Path, rule: RenameRule, index: int) -> str:
        """根据规则生成新文件名"""
        original_stem = path.stem
        suffix = path.suffix
        number = rule.start_number + index
        padded_number = str(number).zfill(rule.padding)

        # 替换模板变量
        name = rule.pattern
        name = name.replace("{scene}", rule.scene or "S000")
        name = name.replace("{shot}", rule.shot or "000")
        name = name.replace("{take}", rule.take or "00")
        name = name.replace("{original}", original_stem)
        name = name.replace("{number}", padded_number)
        name = name.replace("{prefix}", rule.prefix)
        name = name.replace("{suffix}", rule.suffix)
        name = name.replace("{date}", now_local().strftime("%Y%m%d"))

        # 清理多余分隔符，并按 Windows/跨平台文件名规则净化
        name = re.sub(r"[_\-\s]+", "_", name).strip("_")
        if not name:
            name = original_stem or "file"

        return sanitize_filename(f"{name}{suffix}")

    def batch_rename_with_association(
        self, file_groups: list[list[str]], rule: RenameRule
    ) -> list[tuple[str, str]]:
        """
        批量重命名并保持文件关联（如JPG+RAW对）

        Args:
            file_groups: 文件分组 [[jpg, raw], [jpg, raw], ...]
            rule: 重命名规则

        Returns:
            所有重命名对
        """
        all_results = []
        for i, group in enumerate(file_groups):
            group_rule = RenameRule(
                pattern=rule.pattern,
                scene=rule.scene,
                shot=rule.shot,
                take=rule.take,
                prefix=rule.prefix,
                suffix=rule.suffix,
                start_number=rule.start_number + i,
                padding=rule.padding,
            )
            results = self.execute_rename(group, group_rule)
            all_results.extend(results)
        return all_results

    def sync_asset_paths(self, db_service, results) -> tuple[int, int]:
        """把重命名结果同步到数据库中的素材路径。

        所有「重命名后回写 media_assets」的场景（手动重命名页、相机卡 SOP）
        统一经由本方法，避免同一写路径散落在多个调用方。

        Returns:
            (synced, unmatched)：已入库并更新成功数、磁盘上已重命名但未入库数。
        """
        synced = 0
        unmatched = 0
        for old_path, new_path in results:
            try:
                ok = db_service.update_asset_path_by_old_path(
                    old_path, new_path, Path(new_path).name
                )
            except Exception as e:
                logger.error(f"同步重命名到 DB 失败 {old_path}: {e}")
                continue
            if ok:
                synced += 1
            else:
                unmatched += 1
        return synced, unmatched

    def record_rename_history(self, db_service, results, project_id=None):
        """持久化重命名映射，供后续安全回退。"""
        return db_service.create_rename_history(results, project_id)

    def rollback_rename(
        self,
        db_service,
        rename_id: str,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> OperationResult:
        """回退一次已记录的重命名。

        只有全部新路径仍存在、旧路径仍为空且该记录未回退时才执行，避免覆盖
        用户在此后创建或再次重命名的文件。
        """
        history = db_service.get_rename_history(rename_id)
        if not history:
            return history
        mappings = history.value["mappings"]
        for old_path, new_path in mappings:
            old, new = Path(old_path), Path(new_path)
            if not new.is_file():
                return OperationResult(
                    OperationStatus.CONFLICT, f"无法回退，重命名后的文件已变化: {new}"
                )
            if old.exists():
                return OperationResult(
                    OperationStatus.CONFLICT, f"无法回退，原路径已被占用: {old}"
                )

        reverted = []
        try:
            total = len(mappings)
            for index, (old_path, new_path) in enumerate(mappings, start=1):
                Path(new_path).rename(old_path)
                reverted.append((old_path, new_path))
                if progress_callback:
                    progress_callback(index, total, Path(old_path).name)
        except OSError as exc:
            for old_path, new_path in reversed(reverted):
                try:
                    Path(old_path).rename(new_path)
                except OSError:
                    pass
            return OperationResult(OperationStatus.ERROR, f"文件回退失败: {exc}")

        for old_path, new_path in mappings:
            db_service.update_asset_path_by_old_path(
                new_path, old_path, Path(old_path).name
            )
        marked = db_service.mark_rename_history_reverted(rename_id)
        if not marked:
            return marked
        return OperationResult(
            OperationStatus.SUCCESS, affected_count=len(mappings), recovery_id=rename_id
        )


# 向后兼容：MetadataService 已拆离到 metadata_service.py
# 不再 re-export 以避免命名空间污染。
# 请直接 from DITWorkstation.Services.metadata_service import MetadataService
