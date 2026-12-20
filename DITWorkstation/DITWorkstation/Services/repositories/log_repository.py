"""Shooting-log and audit-log persistence operations."""

import sqlite3
import uuid
from datetime import datetime

from DITWorkstation.Models import OperationStatus, ShootingLog
from DITWorkstation.Utils import logger, now_local

from .base_repository import BaseRepository


class LogRepository(BaseRepository):
    """Owns shooting logs and operation-audit log queries."""

    def create_shooting(self, log: ShootingLog) -> ShootingLog:
        with self._transaction() as conn:
            shot_id = self._database.get_or_create_shot(
                conn, log.project_id, log.scene, log.shot, log.take
            )
            conn.execute(
                "INSERT INTO shooting_logs "
                "(log_id, project_id, shot_id, scene, shot, take, description, camera, "
                "lens, iso, aperture, shutter_speed, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    log.log_id,
                    log.project_id,
                    shot_id,
                    log.scene,
                    log.shot,
                    log.take,
                    log.description,
                    log.camera,
                    log.lens,
                    log.iso,
                    log.aperture,
                    log.shutter_speed,
                    log.notes,
                    log.created_at.isoformat(),
                ),
            )
            log.shot_id = shot_id
            logger.info(
                f"创建拍摄日志: {log.log_id} - {log.scene}/{log.shot}/{log.take}"
            )
        return log

    def list_shooting(self, project_id: str) -> list[ShootingLog]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM shooting_logs WHERE project_id = ? ORDER BY created_at DESC",
                (project_id,),
            ).fetchall()
        return [self._row_to_shooting(row) for row in rows]

    def get_shooting(self, log_id: str) -> ShootingLog | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM shooting_logs WHERE log_id = ?", (log_id,)
            ).fetchone()
        return self._row_to_shooting(row) if row else None

    def update_shooting(self, log: ShootingLog) -> None:
        with self._transaction() as conn:
            shot_id = self._database.get_or_create_shot(
                conn, log.project_id, log.scene, log.shot, log.take
            )
            conn.execute(
                "UPDATE shooting_logs SET shot_id=?, scene=?, shot=?, take=?, description=?, "
                "camera=?, lens=?, iso=?, aperture=?, shutter_speed=?, notes=? WHERE log_id=?",
                (
                    shot_id,
                    log.scene,
                    log.shot,
                    log.take,
                    log.description,
                    log.camera,
                    log.lens,
                    log.iso,
                    log.aperture,
                    log.shutter_speed,
                    log.notes,
                    log.log_id,
                ),
            )
            # 日志三元组变化时同步关联素材，避免镜像字段漂移
            conn.execute(
                "UPDATE media_assets SET scene=?, shot=?, take=?, shot_id=? WHERE log_id=?",
                (log.scene, log.shot, log.take, shot_id, log.log_id),
            )
            self._database.delete_orphan_shots(conn, log.project_id)
            log.shot_id = shot_id
            logger.info(f"更新拍摄日志: {log.log_id}")

    def delete_shooting(self, log_id: str) -> None:
        try:
            with self._transaction() as conn:
                row = conn.execute(
                    "SELECT project_id FROM shooting_logs WHERE log_id = ?", (log_id,)
                ).fetchone()
                conn.execute(
                    "UPDATE media_assets SET log_id = NULL, shot_id = NULL, "
                    "scene = '', shot = '', take = '' WHERE log_id = ?",
                    (log_id,),
                )
                conn.execute("DELETE FROM shooting_logs WHERE log_id = ?", (log_id,))
                if row is not None:
                    self._database.delete_orphan_shots(conn, row["project_id"])
                logger.info(f"删除拍摄日志: {log_id}（已级联清空关联素材的场记字段）")
        except sqlite3.Error as exc:
            logger.error(f"删除拍摄日志失败 {log_id}: {exc}")
            raise

    def link_assets(self, log_id: str, asset_ids: list[str]) -> int:
        """把素材关联到日志，并同步日志的 scene/shot/take。

        所有「后续关联素材」都必须走本方法，避免只写 log_id 造成字段漂移。
        """
        if not asset_ids:
            return 0
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT project_id, shot_id, scene, shot, take FROM shooting_logs "
                "WHERE log_id = ?",
                (log_id,),
            ).fetchone()
            if row is None:
                return 0
            shot_id = row["shot_id"] or self._database.get_or_create_shot(
                conn, row["project_id"], row["scene"], row["shot"], row["take"]
            )
            updated = 0
            for asset_id in asset_ids:
                cursor = conn.execute(
                    "UPDATE media_assets SET log_id = ?, shot_id = ?, "
                    "scene = ?, shot = ?, take = ? WHERE asset_id = ?",
                    (log_id, shot_id, row["scene"], row["shot"], row["take"], asset_id),
                )
                updated += cursor.rowcount
            logger.info(
                f"关联素材到日志: {log_id} - {updated} 个素材（已同步场记字段）"
            )
            return updated

    def create_shooting_with_assets(
        self, log: ShootingLog, asset_ids: list[str], sync_scene_shot: bool = False
    ) -> ShootingLog:
        try:
            with self._transaction() as conn:
                shot_id = self._database.get_or_create_shot(
                    conn, log.project_id, log.scene, log.shot, log.take
                )
                conn.execute(
                    "INSERT INTO shooting_logs "
                    "(log_id, project_id, shot_id, scene, shot, take, description, camera, "
                    "lens, iso, aperture, shutter_speed, notes, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        log.log_id,
                        log.project_id,
                        shot_id,
                        log.scene,
                        log.shot,
                        log.take,
                        log.description,
                        log.camera,
                        log.lens,
                        log.iso,
                        log.aperture,
                        log.shutter_speed,
                        log.notes,
                        log.created_at.isoformat(),
                    ),
                )
                log.shot_id = shot_id
                for asset_id in asset_ids:
                    if sync_scene_shot:
                        conn.execute(
                            "UPDATE media_assets SET log_id = ?, shot_id = ?, "
                            "scene = ?, shot = ?, take = ? WHERE asset_id = ?",
                            (
                                log.log_id,
                                shot_id,
                                log.scene,
                                log.shot,
                                log.take,
                                asset_id,
                            ),
                        )
                    else:
                        conn.execute(
                            "UPDATE media_assets SET log_id = ? WHERE asset_id = ?",
                            (log.log_id, asset_id),
                        )
                logger.info(
                    f"创建日志并关联素材: {log.log_id} - {len(asset_ids)} 个素材"
                )
        except sqlite3.Error as exc:
            logger.error(f"create_log_with_assets 失败: {exc}")
            raise
        return log

    @staticmethod
    def record_in_transaction(
        conn,
        event: str,
        detail: str = "",
        project_id: str | None = None,
        status: str = OperationStatus.SUCCESS.value,
        object_type: str = "",
        object_id: str = "",
        recovery_id: str = "",
    ) -> str:
        log_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO operation_logs "
            "(log_id, project_id, event, detail, result_status, object_type, object_id, recovery_id, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                log_id,
                project_id,
                event,
                detail,
                status,
                object_type,
                object_id,
                recovery_id,
                now_local().isoformat(),
            ),
        )
        return log_id

    def record(
        self,
        event: str,
        detail: str = "",
        project_id: str | None = None,
        status: str = OperationStatus.SUCCESS.value,
        object_type: str = "",
        object_id: str = "",
        recovery_id: str = "",
    ) -> bool:
        try:
            with self._transaction() as conn:
                self.record_in_transaction(
                    conn,
                    event,
                    detail,
                    project_id,
                    status,
                    object_type,
                    object_id,
                    recovery_id,
                )
            return True
        except sqlite3.Error as exc:
            logger.error(f"记录操作日志失败: {exc}")
            return False

    def list_recent(
        self,
        limit: int = 10,
        project_id: str | None = None,
        event: str = "",
        status: str = "",
        object_type: str = "",
        date_from: datetime | None = None,
        date_to: datetime | None = None,
    ) -> list[dict]:
        limit = max(1, min(int(limit), 5000))
        clauses, values = [], []
        if project_id:
            clauses.append("project_id = ?")
            values.append(project_id)
        if event:
            clauses.append("event LIKE ?")
            values.append(f"%{event}%")
        if status:
            clauses.append("result_status = ?")
            values.append(status)
        if object_type:
            clauses.append("object_type = ?")
            values.append(object_type)
        if date_from:
            clauses.append("created_at >= ?")
            values.append(date_from.isoformat())
        if date_to:
            clauses.append("created_at <= ?")
            values.append(date_to.isoformat())
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM operation_logs{where} ORDER BY created_at DESC LIMIT ?",
                (*values, limit),
            ).fetchall()
        results = []
        for row in rows:
            try:
                created_at = datetime.fromisoformat(row["created_at"])
            except ValueError:
                created_at = None
            results.append(
                {
                    "log_id": row["log_id"],
                    "project_id": row["project_id"],
                    "event": row["event"],
                    "detail": row["detail"],
                    "status": row["result_status"]
                    if "result_status" in row.keys()
                    else "success",
                    "object_type": row["object_type"]
                    if "object_type" in row.keys()
                    else "",
                    "object_id": row["object_id"] if "object_id" in row.keys() else "",
                    "recovery_id": row["recovery_id"]
                    if "recovery_id" in row.keys()
                    else "",
                    "created_at": created_at,
                }
            )
        return results

    def delete_older_than(self, cutoff: datetime) -> int:
        """删除早于 cutoff 的操作审计日志并返回删除条数。"""
        with self._transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM operation_logs WHERE log_id IN ("
                "SELECT log_id FROM operation_logs WHERE created_at < ? "
                "ORDER BY created_at LIMIT 1000)",
                (cutoff.isoformat(),),
            )
            return cursor.rowcount

    @staticmethod
    def _row_to_shooting(row: sqlite3.Row) -> ShootingLog:
        return ShootingLog(
            log_id=row["log_id"],
            project_id=row["project_id"],
            scene=row["scene"],
            shot=row["shot"],
            take=row["take"],
            description=row["description"],
            camera=row["camera"],
            lens=row["lens"],
            iso=row["iso"],
            aperture=row["aperture"],
            shutter_speed=row["shutter_speed"],
            notes=row["notes"],
            shot_id=row["shot_id"] if "shot_id" in row.keys() else None,
            created_at=datetime.fromisoformat(row["created_at"]),
        )
