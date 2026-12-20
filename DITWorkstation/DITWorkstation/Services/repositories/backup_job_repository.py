"""Backup-job persistence and legacy row deserialization."""

import hashlib
import json
import tempfile
from datetime import datetime
from typing import Any

from DITWorkstation.Utils import logger, now_local
from DITWorkstation.Utils.common import contained_path, local_path

from .base_repository import BaseRepository


class BackupJobRepository(BaseRepository):
    """Owns backup job rows; file-to-asset association remains in AssetRepository."""

    def save(self, job, project_id: str | None = None) -> bool:
        snapshots = list(getattr(job, "_files_cache", []) or [])
        if project_id:
            with self._connection() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM projects WHERE project_id = ?", (project_id,)
                ).fetchone()
            if exists is None:
                logger.warning(f"备份作业关联项目不存在，改为未关联: {project_id}")
                project_id = None
        targets_json = json.dumps(
            [
                self._target_payload(target, include_files=not snapshots)
                for target in job.targets
            ],
            ensure_ascii=False,
        )
        failed_files_json = json.dumps(
            [
                {"path": target.path, "files": list(target.failed_files)}
                for target in job.targets
                if target.failed_files
            ],
            ensure_ascii=False,
        )
        snapshots_json = "[]"
        try:
            with self._database._critical_transaction() as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO backup_jobs
                       (job_id, project_id, source_path, algorithm, total_files, total_bytes,
                        status, targets_json, failed_files_json, snapshot_json, created_at, completed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        job.job_id,
                        project_id,
                        job.source_path,
                        job.algorithm.value,
                        job.total_files,
                        job.total_bytes,
                        job.status.value,
                        targets_json,
                        failed_files_json,
                        snapshots_json,
                        job.created_at.isoformat(),
                        job.completed_at.isoformat() if job.completed_at else None,
                    ),
                )
                conn.executemany(
                    """INSERT INTO backup_job_files
                       (job_id, relative_path, source_path, file_size, mtime_ns,
                        source_dev, source_ino, source_ctime_ns, checksum, algorithm)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            job.job_id,
                            item.get("relative") or item.get("name") or item["path"],
                            item["path"],
                            int(item.get("size", 0)),
                            int(item.get("mtime_ns", 0)),
                            item.get("source_dev"),
                            item.get("source_ino"),
                            item.get("source_ctime_ns"),
                            str(item.get("checksum", "")),
                            job.algorithm.value,
                        )
                        for item in snapshots
                    ],
                )
                copy_rows = []
                for target in job.targets:
                    pending = set(target.pending_files)
                    failed_set = set(target.failed_files)
                    for item in snapshots:
                        relative = (
                            item.get("relative") or item.get("name") or item["path"]
                        )
                        recorded_state = target.copy_states.get(relative)
                        if relative in failed_set:
                            state = "failed"
                        elif relative in pending:
                            state = "pending"
                        elif recorded_state in {
                            "committed",
                            "unverified",
                            "failed",
                            "verified",
                            "written",
                            "writing",
                        }:
                            state = recorded_state
                        elif target.status.value == "completed":
                            state = "committed" if target.verified else "unverified"
                        else:
                            state = "pending"
                        identity = target.copy_identities.get(relative, {})
                        copy_rows.append(
                            (
                                job.job_id,
                                target.path,
                                relative,
                                state,
                                "",
                                int(item.get("size", 0))
                                if state in {"verified", "committed", "unverified"}
                                else 0,
                                str(item.get("checksum", "")),
                                target.error_message if state == "failed" else "",
                                job.completed_at.isoformat()
                                if job.completed_at
                                else job.created_at.isoformat(),
                                identity.get("st_dev"),
                                identity.get("st_ino"),
                                identity.get("st_size"),
                                identity.get("st_mtime_ns"),
                                identity.get("st_ctime_ns"),
                            )
                        )
                conn.executemany(
                    """INSERT INTO backup_job_copies
                       (job_id, target_path, relative_path, state, stage_path,
                        bytes_written, checksum, error, updated_at, destination_dev,
                        destination_ino, destination_size, destination_mtime_ns,
                        destination_ctime_ns)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    copy_rows,
                )
                self._store_manifest(conn, job, snapshots, copy_rows)
                logger.info(f"持久化备份作业: {job.job_id} (project={project_id})")
            return True
        except Exception as exc:
            logger.error(f"持久化备份作业失败 {job.job_id}: {exc}")
            return False

    @staticmethod
    def _target_payload(target, *, include_files: bool) -> dict:
        payload = {
            "path": target.path,
            "name": target.name,
            "status": target.status.value,
            "total_files": target.total_files,
            "completed_files": target.completed_files,
            "total_bytes": target.total_bytes,
            "copied_bytes": target.copied_bytes,
            "verified": target.verified,
            "error_message": target.error_message,
        }
        if include_files:
            payload["failed_files"] = list(target.failed_files)
            payload["pending_files"] = sorted(target.pending_files)
        else:
            payload["failed_files"] = []
            payload["pending_files"] = []
        return payload

    def save_progress(
        self, job, project_id: str | None, updates: list[dict], *, force: bool = False
    ) -> bool:
        """只写目标摘要与发生变化的副本状态，不重序列化全量源清单。"""
        targets_json = json.dumps(
            [
                self._target_payload(target, include_files=False)
                for target in job.targets
            ],
            ensure_ascii=False,
        )
        try:
            with self._database._critical_transaction() as conn:
                if force or not updates:
                    conn.execute(
                        """UPDATE backup_jobs SET status = ?, targets_json = ?,
                           completed_at = ? WHERE job_id = ?""",
                        (
                            job.status.value,
                            targets_json,
                            job.completed_at.isoformat() if job.completed_at else None,
                            job.job_id,
                        ),
                    )
                for update in updates:
                    target_path = update["target_path"]
                    relative = update["relative_path"]
                    state = update["state"]
                    cursor = conn.execute(
                        """UPDATE backup_job_copies SET state = ?, stage_path = ?,
                           bytes_written = ?, checksum = ?, error = ?, updated_at = ?,
                           destination_dev = ?, destination_ino = ?, destination_size = ?,
                           destination_mtime_ns = ?, destination_ctime_ns = ?
                           WHERE job_id = ? AND target_path = ? AND relative_path = ?""",
                        (
                            state,
                            update.get("stage_path", ""),
                            int(update.get("bytes_written", 0)),
                            update.get("checksum", ""),
                            update.get("error", ""),
                            now_local().isoformat(),
                            update.get("destination_dev"),
                            update.get("destination_ino"),
                            update.get("destination_size"),
                            update.get("destination_mtime_ns"),
                            update.get("destination_ctime_ns"),
                            job.job_id,
                            target_path,
                            relative,
                        ),
                    )
                    if cursor.rowcount == 0:
                        conn.execute(
                            """INSERT OR IGNORE INTO backup_job_copies
                               (job_id, target_path, relative_path, state, stage_path,
                                bytes_written, checksum, error, updated_at, destination_dev,
                                destination_ino, destination_size, destination_mtime_ns,
                                destination_ctime_ns)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                job.job_id,
                                target_path,
                                relative,
                                state,
                                update.get("stage_path", ""),
                                int(update.get("bytes_written", 0)),
                                update.get("checksum", ""),
                                update.get("error", ""),
                                now_local().isoformat(),
                                update.get("destination_dev"),
                                update.get("destination_ino"),
                                update.get("destination_size"),
                                update.get("destination_mtime_ns"),
                                update.get("destination_ctime_ns"),
                            ),
                        )
                    checksum = update.get("checksum")
                    if checksum:
                        conn.execute(
                            """UPDATE backup_job_files SET checksum = ?
                               WHERE job_id = ? AND relative_path = ?""",
                            (checksum, job.job_id, relative),
                        )
            return True
        except Exception as exc:
            logger.error(f"增量持久化备份进度失败 {job.job_id}: {exc}")
            return False

    @staticmethod
    def _canonical_entry(value) -> str:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )

    @staticmethod
    def _iter_manifest_chunks(job, snapshots: list[dict], copy_rows: list[tuple]):
        """流式生成 canonical manifest JSON，避免构造完整的 files/copies 中间列表。

        输出与 ``json.dumps(document, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"))`` 完全逐字节一致，确保 commit_manifest 的哈希校验兼容。
        """
        algorithm = job.algorithm.value
        yield '{"algorithm":'
        yield BackupJobRepository._canonical_entry(algorithm)
        yield ',"copies":['
        for index, row in enumerate(copy_rows):
            if index:
                yield ","
            yield BackupJobRepository._canonical_entry(
                {
                    "target_path": row[1],
                    "relative_path": row[2],
                    "state": row[3],
                    "checksum": row[6],
                    "destination_identity": {
                        "device": row[9],
                        "inode": row[10],
                        "size": row[11],
                        "mtime_ns": row[12],
                        "ctime_ns": row[13],
                    },
                }
            )
        yield '],"files":['
        for index, item in enumerate(snapshots):
            if index:
                yield ","
            yield BackupJobRepository._canonical_entry(
                {
                    "relative_path": item.get("relative")
                    or item.get("name")
                    or item["path"],
                    "source_path": item["path"],
                    "size": int(item.get("size", 0)),
                    "mtime_ns": int(item.get("mtime_ns", 0)),
                    "source_identity": {
                        "device": item.get("source_dev"),
                        "inode": item.get("source_ino"),
                        "ctime_ns": item.get("source_ctime_ns"),
                    },
                    "checksum": str(item.get("checksum", "")),
                    "algorithm": algorithm,
                }
            )
        yield '],"job_id":'
        yield BackupJobRepository._canonical_entry(job.job_id)
        yield ',"source_path":'
        yield BackupJobRepository._canonical_entry(job.source_path)
        yield ',"version":1}'

    @staticmethod
    def _store_manifest(
        conn, job, snapshots: list[dict], copy_rows: list[tuple]
    ) -> None:
        strict_ready = (
            job.status.value == "completed"
            and bool(job.targets)
            and all(
                target.status.value == "completed" and target.verified
                for target in job.targets
            )
            and all(item.get("checksum") for item in snapshots)
            and all(row[3] == "committed" for row in copy_rows)
            and all(
                row[9] is not None
                and row[11] is not None
                and row[12] is not None
                and row[13] is not None
                for row in copy_rows
            )
        )
        hasher = hashlib.sha256()
        state = (
            "running"
            if job.status.value == "running"
            else "candidate"
            if strict_ready
            else "incomplete"
        )
        committed_at = (
            job.completed_at.isoformat() if strict_ready and job.completed_at else None
        )
        with tempfile.TemporaryFile(mode="w+b") as spool:
            total_bytes = 0
            for chunk in BackupJobRepository._iter_manifest_chunks(
                job, snapshots, copy_rows
            ):
                data = chunk.encode("utf-8")
                hasher.update(data)
                spool.write(data)
                total_bytes += len(data)
            manifest_hash = hasher.hexdigest()
            blob_open = getattr(conn, "blobopen", None)
            blob_written = False
            if callable(blob_open) and total_bytes > 0:
                # 增量 blob 写入：清单再大也只在 Python 侧保留单个 chunk，
                # 不构造完整 JSON 字符串。旧 SQLite/受限环境失败时回退整列写。
                try:
                    conn.execute(
                        """INSERT OR REPLACE INTO backup_job_manifests
                           (job_id, version, state, strict_ready, manifest_hash,
                            manifest_json, committed_at)
                           VALUES (?, 1, ?, 0, ?, zeroblob(?), ?)""",
                        (
                            job.job_id,
                            state,
                            manifest_hash,
                            total_bytes,
                            committed_at,
                        ),
                    )
                    row = conn.execute(
                        "SELECT rowid FROM backup_job_manifests WHERE job_id = ?",
                        (job.job_id,),
                    ).fetchone()
                    if row is None:
                        raise RuntimeError("写入 manifest 后无法读取 rowid")
                    spool.seek(0)
                    with conn.blobopen(
                        "backup_job_manifests",
                        "manifest_json",
                        row["rowid"],
                        readonly=False,
                    ) as blob:
                        while True:
                            chunk = spool.read(64 * 1024)
                            if not chunk:
                                break
                            blob.write(chunk)
                    blob_written = True
                except Exception as exc:
                    logger.debug(f"manifest 增量 blob 写入失败，回退整列写入: {exc}")
            if blob_written:
                return
            spool.seek(0)
            manifest_json = spool.read().decode("utf-8")
        conn.execute(
            """INSERT OR REPLACE INTO backup_job_manifests
               (job_id, version, state, strict_ready, manifest_hash, manifest_json, committed_at)
               VALUES (?, 1, ?, ?, ?, ?, ?)""",
            (
                job.job_id,
                state,
                0,
                manifest_hash,
                manifest_json,
                committed_at,
            ),
        )

    @staticmethod
    def _manifest_digest(conn, job_id: str, _unused: str | None = None) -> str | None:
        """流式计算 manifest_json 的 SHA-256，避免整份加载进内存。"""
        row = conn.execute(
            "SELECT rowid FROM backup_job_manifests WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            return None
        hasher = hashlib.sha256()
        blob_open = getattr(conn, "blobopen", None)
        if callable(blob_open):
            try:
                with conn.blobopen(
                    "backup_job_manifests",
                    "manifest_json",
                    row["rowid"],
                    readonly=True,
                ) as blob:
                    while True:
                        chunk = blob.read(64 * 1024)
                        if not chunk:
                            break
                        hasher.update(chunk)
                return hasher.hexdigest()
            except Exception as exc:
                logger.debug(f"流式读取 manifest 失败，降级为整列读取: {exc}")
        value = conn.execute(
            "SELECT manifest_json FROM backup_job_manifests WHERE job_id = ?",
            (job_id,),
        ).fetchone()["manifest_json"]
        if isinstance(value, str):
            value = value.encode("utf-8")
        if isinstance(value, (bytes, bytearray)):
            hasher.update(value)
            return hasher.hexdigest()
        return None

    def iter_manifest_json_chunks(self, job_id: str, chunk_size: int = 64 * 1024):
        """按块流式读取 manifest JSON，供外部按需解析/校验。"""
        with self._connection() as conn:
            row = conn.execute(
                "SELECT rowid, length(manifest_json) AS byte_length "
                "FROM backup_job_manifests WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                return
            blob_open = getattr(conn, "blobopen", None)
            if callable(blob_open):
                try:
                    with conn.blobopen(
                        "backup_job_manifests",
                        "manifest_json",
                        row["rowid"],
                        readonly=True,
                    ) as blob:
                        while True:
                            chunk = blob.read(max(1024, int(chunk_size)))
                            if not chunk:
                                return
                            yield bytes(chunk)
                    return
                except Exception as exc:
                    logger.debug(f"流式读取 manifest 失败，降级为整列读取: {exc}")
            value = conn.execute(
                "SELECT manifest_json FROM backup_job_manifests WHERE job_id = ?",
                (job_id,),
            ).fetchone()["manifest_json"]
            if isinstance(value, str):
                value = value.encode("utf-8")
            if isinstance(value, (bytes, bytearray)):
                for offset in range(0, len(value), max(1024, int(chunk_size))):
                    yield bytes(value[offset : offset + max(1024, int(chunk_size))])

    def commit_manifest(self, job_id: str) -> bool:
        """确认清单哈希和全部必需副本后，提交严格交付状态。"""
        try:
            with self._database._critical_transaction() as conn:
                row = conn.execute(
                    """SELECT m.manifest_hash, j.status, j.targets_json
                       FROM backup_job_manifests m JOIN backup_jobs j USING (job_id)
                       WHERE m.job_id = ?""",
                    (job_id,),
                ).fetchone()
                if row is None or row["status"] != "completed":
                    return False
                digest = self._manifest_digest(conn, job_id, row["manifest_hash"])
                targets = json.loads(row["targets_json"] or "[]")
                file_stats = conn.execute(
                    """SELECT COUNT(*) AS file_count,
                              COALESCE(SUM(CASE WHEN checksum IS NULL OR checksum = ''
                                               THEN 1 ELSE 0 END), 0) AS missing_checksum
                       FROM backup_job_files WHERE job_id = ?""",
                    (job_id,),
                ).fetchone()
                copies = conn.execute(
                    """SELECT target_path, relative_path, state, destination_dev,
                              destination_ino, destination_size, destination_mtime_ns,
                              destination_ctime_ns, checksum
                       FROM backup_job_copies WHERE job_id = ?""",
                    (job_id,),
                ).fetchall()
                file_count = int(file_stats["file_count"] or 0)
                required_copies = file_count * len(targets)
                candidate_is_valid = (
                    digest is not None
                    and digest == row["manifest_hash"]
                    and bool(targets)
                    and all(
                        target.get("status") == "completed" and target.get("verified")
                        for target in targets
                    )
                    and file_count > 0
                    and int(file_stats["missing_checksum"] or 0) == 0
                    and len(copies) == required_copies
                    and all(
                        copy["state"] == "committed" and copy["checksum"]
                        for copy in copies
                    )
                )
                if candidate_is_valid:
                    for copy in copies:
                        if any(
                            copy[column] is None
                            for column in (
                                "destination_dev",
                                "destination_ino",
                                "destination_size",
                                "destination_mtime_ns",
                                "destination_ctime_ns",
                            )
                        ):
                            candidate_is_valid = False
                            break
                        try:
                            root = local_path(copy["target_path"]).resolve()
                            destination = contained_path(root, copy["relative_path"])
                            stat = destination.stat()
                        except (OSError, ValueError):
                            candidate_is_valid = False
                            break
                        if (
                            not destination.is_file()
                            or destination.is_symlink()
                            or not destination.resolve().is_relative_to(root)
                            or stat.st_dev != copy["destination_dev"]
                            or stat.st_ino != copy["destination_ino"]
                            or stat.st_size != copy["destination_size"]
                            or stat.st_mtime_ns != copy["destination_mtime_ns"]
                            or stat.st_ctime_ns != copy["destination_ctime_ns"]
                        ):
                            candidate_is_valid = False
                            break
                if not candidate_is_valid:
                    conn.execute(
                        "UPDATE backup_job_manifests SET state = 'incomplete', "
                        "strict_ready = 0, committed_at = NULL WHERE job_id = ?",
                        (job_id,),
                    )
                    return False
                conn.execute(
                    "UPDATE backup_job_manifests SET state = 'committed', strict_ready = 1, "
                    "committed_at = ? WHERE job_id = ?",
                    (now_local().isoformat(), job_id),
                )
                return True
        except Exception as exc:
            logger.error(f"严格交付清单提交失败 {job_id}: {exc}")
            return False

    def get(self, job_id: str) -> dict | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM backup_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return self._deserialize_row(row, conn) if row is not None else None

    def get_manifest(self, job_id: str) -> dict | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM backup_job_manifests WHERE job_id = ?", (job_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            document = json.loads(row["manifest_json"])
        except (json.JSONDecodeError, TypeError):
            document = {}
        return {
            "job_id": row["job_id"],
            "version": row["version"],
            "state": row["state"],
            "strict_ready": bool(row["strict_ready"]),
            "manifest_hash": row["manifest_hash"],
            "committed_at": row["committed_at"],
            "document": document,
        }

    def get_failed_summary(self, job_id: str, limit: int = 200) -> dict | None:
        """按需读取失败文件摘要（只查失败副本行/失败清单，不加载完整作业）。"""
        page_limit = max(1, int(limit))
        with self._connection() as conn:
            job_row = conn.execute(
                """SELECT status, targets_json, failed_files_json
                   FROM backup_jobs WHERE job_id = ?""",
                (job_id,),
            ).fetchone()
            if job_row is None:
                return None
            total_failed = int(
                conn.execute(
                    """SELECT COUNT(*) FROM backup_job_copies
                       WHERE job_id = ? AND state IN ('failed', 'unverified')""",
                    (job_id,),
                ).fetchone()[0]
            )
            ledger_rows = conn.execute(
                """SELECT target_path, relative_path, error
                   FROM backup_job_copies
                   WHERE job_id = ? AND state IN ('failed', 'unverified')
                   ORDER BY target_path, relative_path LIMIT ?""",
                (job_id, page_limit),
            ).fetchall()
        failed_files = [
            {
                "target_path": row["target_path"],
                "relative_path": row["relative_path"],
                "error": row["error"] or "",
            }
            for row in ledger_rows
        ]
        total = total_failed
        if total == 0:
            # 兼容旧作业/直接保存的失败记录（无副本账本行）
            fallback: list[dict] = []
            try:
                failed_payload = json.loads(job_row["failed_files_json"] or "[]")
            except (json.JSONDecodeError, TypeError):
                failed_payload = []
            for entry in failed_payload:
                target_path = entry.get("path", "")
                for relative in entry.get("files", []) or []:
                    fallback.append(
                        {
                            "target_path": target_path,
                            "relative_path": relative,
                            "error": "",
                        }
                    )
            if not fallback:
                try:
                    targets = json.loads(job_row["targets_json"] or "[]")
                except (json.JSONDecodeError, TypeError):
                    targets = []
                for target in targets:
                    for relative in target.get("failed_files", []) or []:
                        fallback.append(
                            {
                                "target_path": target.get("path", ""),
                                "relative_path": relative,
                                "error": "",
                            }
                        )
            total = len(fallback)
            failed_files = fallback[:page_limit]
        return {
            "job_id": job_id,
            "status": job_row["status"],
            "failed_total": total,
            "truncated": total > len(failed_files),
            "failed_files": failed_files,
        }

    def get_manifest_summary(self, job_id: str) -> dict | None:
        """只读取清单元数据/计数，不反序列化完整 manifest_json。"""
        with self._connection() as conn:
            row = conn.execute(
                """SELECT job_id, version, state, strict_ready, manifest_hash,
                          committed_at, length(manifest_json) AS manifest_bytes
                   FROM backup_job_manifests WHERE job_id = ?""",
                (job_id,),
            ).fetchone()
            if row is None:
                return None
            file_count = conn.execute(
                "SELECT COUNT(*) FROM backup_job_files WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
            copy_count = conn.execute(
                "SELECT COUNT(*) FROM backup_job_copies WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        return {
            "job_id": row["job_id"],
            "version": row["version"],
            "state": row["state"],
            "strict_ready": bool(row["strict_ready"]),
            "manifest_hash": row["manifest_hash"],
            "committed_at": row["committed_at"],
            "manifest_bytes": row["manifest_bytes"],
            "file_count": file_count,
            "copy_count": copy_count,
        }

    def get_manifest_page(
        self, job_id: str, *, offset: int = 0, limit: int = 500
    ) -> dict | None:
        """按需分页读取清单文件与副本，避免大作业一次把整份 JSON 载入内存。"""
        with self._connection() as conn:
            manifest = conn.execute(
                "SELECT job_id, version, state, strict_ready, manifest_hash, committed_at "
                "FROM backup_job_manifests WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if manifest is None:
                return None
            total_files = conn.execute(
                "SELECT COUNT(*) FROM backup_job_files WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
            total_copies = conn.execute(
                "SELECT COUNT(*) FROM backup_job_copies WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
            offset = max(0, int(offset))
            limit = max(1, int(limit))
            file_rows = conn.execute(
                """SELECT relative_path, source_path, file_size, mtime_ns,
                          source_dev, source_ino, source_ctime_ns, checksum, algorithm
                   FROM backup_job_files WHERE job_id = ?
                   ORDER BY relative_path LIMIT ? OFFSET ?""",
                (job_id, limit, offset),
            ).fetchall()
            copy_rows = conn.execute(
                """SELECT target_path, relative_path, state, checksum,
                          destination_dev, destination_ino, destination_size,
                          destination_mtime_ns, destination_ctime_ns
                   FROM backup_job_copies WHERE job_id = ?
                   ORDER BY target_path, relative_path LIMIT ? OFFSET ?""",
                (job_id, limit, offset),
            ).fetchall()
        return {
            "job_id": manifest["job_id"],
            "version": manifest["version"],
            "state": manifest["state"],
            "strict_ready": bool(manifest["strict_ready"]),
            "manifest_hash": manifest["manifest_hash"],
            "committed_at": manifest["committed_at"],
            "total_files": total_files,
            "total_copies": total_copies,
            "offset": offset,
            "limit": limit,
            "has_more_files": offset + len(file_rows) < total_files,
            "has_more_copies": offset + len(copy_rows) < total_copies,
            "files": [dict(row) for row in file_rows],
            "copies": [dict(row) for row in copy_rows],
        }

    def iter_manifest_files(self, job_id: str, batch_size: int = 500):
        """流式迭代清单中的文件行（不加载 manifest_json）。"""
        with self._connection() as conn:
            cursor = conn.execute(
                """SELECT relative_path, source_path, file_size, mtime_ns,
                          source_dev, source_ino, source_ctime_ns, checksum, algorithm
                   FROM backup_job_files WHERE job_id = ? ORDER BY relative_path""",
                (job_id,),
            )
            while True:
                rows = cursor.fetchmany(max(1, batch_size))
                if not rows:
                    return
                yield from (dict(row) for row in rows)

    def list_all(self, project_id: str | None = None) -> list[dict]:
        with self._connection() as conn:
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM backup_jobs WHERE project_id = ? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM backup_jobs ORDER BY created_at DESC"
                ).fetchall()
            return [self._deserialize_row(row, conn) for row in rows]

    def list_summary(
        self, project_id: str | None = None, limit: int = 100
    ) -> list[dict]:
        """Return compact backup history rows without loading file snapshots."""
        query = (
            "SELECT job_id, project_id, source_path, algorithm, total_files, "
            "total_bytes, status, created_at, completed_at, "
            "(SELECT COUNT(DISTINCT target_path) FROM backup_job_copies t "
            "WHERE t.job_id = backup_jobs.job_id) AS target_count, "
            "(SELECT COUNT(*) FROM backup_job_copies c "
            "WHERE c.job_id = backup_jobs.job_id AND c.state IN ('failed','unverified')) "
            "AS failed_count, targets_json FROM backup_jobs"
        )
        params: tuple = ()
        if project_id:
            query += " WHERE project_id = ?"
            params = (project_id,)
        query += " ORDER BY created_at DESC LIMIT ?"
        params += (max(1, int(limit)),)
        with self._connection() as conn:
            rows = conn.execute(query, params).fetchall()
        summaries = []
        for row in rows:
            summary = dict(row)
            try:
                summary["target_count"] = len(
                    json.loads(summary.pop("targets_json") or "[]")
                )
            except (json.JSONDecodeError, TypeError):
                summary["target_count"] = 0
            summaries.append(summary)
        return summaries

    def _deserialize_row(self, row, conn=None) -> dict:
        try:
            targets = json.loads(row["targets_json"]) if row["targets_json"] else []
        except (json.JSONDecodeError, TypeError):
            targets = []
        for target in targets:
            target.setdefault("failed_files", [])
            target.setdefault("pending_files", [])
        completed_at = None
        if row["completed_at"]:
            try:
                completed_at = datetime.fromisoformat(row["completed_at"])
            except ValueError:
                pass
        try:
            failed = (
                json.loads(row["failed_files_json"]) if row["failed_files_json"] else []
            )
        except (json.JSONDecodeError, TypeError):
            failed = []
        snapshots = []
        ledger_copies = []
        if conn is not None:
            file_rows = conn.execute(
                """SELECT relative_path, source_path, file_size, mtime_ns,
                          source_dev, source_ino, source_ctime_ns, checksum, algorithm
                   FROM backup_job_files WHERE job_id = ? ORDER BY relative_path""",
                (row["job_id"],),
            ).fetchall()
            if file_rows:
                snapshots = [
                    {
                        "relative": item["relative_path"],
                        "path": item["source_path"],
                        "size": item["file_size"],
                        "mtime_ns": item["mtime_ns"],
                        "source_dev": item["source_dev"],
                        "source_ino": item["source_ino"],
                        "source_ctime_ns": item["source_ctime_ns"],
                        "checksum": item["checksum"] or "",
                        "algorithm": item["algorithm"],
                    }
                    for item in file_rows
                ]
            elif row["snapshot_json"]:
                try:
                    snapshots = json.loads(row["snapshot_json"])
                except (json.JSONDecodeError, TypeError):
                    snapshots = []
            ledger_copies = conn.execute(
                """SELECT target_path, relative_path, state, stage_path, bytes_written,
                          checksum, error, destination_dev, destination_ino,
                          destination_size, destination_mtime_ns, destination_ctime_ns
                   FROM backup_job_copies WHERE job_id = ?""",
                (row["job_id"],),
            ).fetchall()
        if ledger_copies:
            by_target: dict[str, dict[str, Any]] = {}
            for copy in ledger_copies:
                buckets = by_target.setdefault(
                    copy["target_path"],
                    {
                        "pending": [],
                        "failed": [],
                        "states": {},
                        "identities": {},
                        "completed": 0,
                        "bytes": 0,
                    },
                )
                if copy["state"] in {"pending", "writing", "written", "verified"}:
                    buckets["pending"].append(copy["relative_path"])
                elif copy["state"] in {"failed", "unverified"}:
                    buckets["failed"].append(copy["relative_path"])
                buckets["states"][copy["relative_path"]] = copy["state"]
                if copy["destination_size"] is not None:
                    buckets["identities"][copy["relative_path"]] = {
                        "st_dev": copy["destination_dev"],
                        "st_ino": copy["destination_ino"],
                        "st_size": copy["destination_size"],
                        "st_mtime_ns": copy["destination_mtime_ns"],
                        "st_ctime_ns": copy["destination_ctime_ns"],
                    }
                if copy["state"] in {"committed", "unverified"}:
                    buckets["completed"] += 1
                    buckets["bytes"] += int(copy["bytes_written"] or 0)
            for target in targets:
                buckets = by_target.get(target["path"])
                if buckets is not None:
                    target["pending_files"] = buckets["pending"]
                    target["failed_files"] = buckets["failed"]
                    target["copy_states"] = buckets["states"]
                    target["copy_identities"] = buckets["identities"]
                    target["completed_files"] = buckets["completed"]
                    target["copied_bytes"] = buckets["bytes"]
            failed = [
                {"path": path, "files": buckets["failed"]}
                for path, buckets in by_target.items()
                if buckets["failed"]
            ]
        return {
            "job_id": row["job_id"],
            "project_id": row["project_id"],
            "source_path": row["source_path"],
            "algorithm": row["algorithm"],
            "total_files": row["total_files"],
            "total_bytes": row["total_bytes"],
            "status": row["status"],
            "targets": targets,
            "created_at": self._database._parse_datetime(row["created_at"]),
            "completed_at": completed_at,
            "failed_files_by_target": {
                item["path"]: item.get("files", []) for item in failed
            },
            "file_snapshots": snapshots,
        }
