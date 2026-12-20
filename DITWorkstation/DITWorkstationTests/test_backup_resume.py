"""备份断点续传与失败重试测试"""

import os
import sqlite3
from datetime import UTC, datetime

from DITWorkstation.Models import BackupJob, BackupStatus, BackupTarget, CopyStatus
from DITWorkstation.Services.backup_service import BackupService
from DITWorkstation.Services.checksum_service import ChecksumService
from DITWorkstation.Services.database_service import DatabaseService


def _make_sources(tmp_path, count=3, size=10000):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(count):
        (src / f"f{i}.dat").write_bytes(os.urandom(size))
    return src


def test_running_snapshot_persistence_is_batched(monkeypatch):
    """运行中进度按批次保存，避免逐文件重写完整快照。"""
    svc = BackupService()
    saves = []
    monkeypatch.setattr(
        svc,
        "_persist_snapshot",
        lambda job, project_id, updates=None, force=False: saves.append(updates),
    )
    persist = svc._throttled_persist_callback(
        BackupJob(job_id="job", source_path="/source"),
        None,
        max_interval=60,
        batch_size=3,
    )
    for _ in range(2):
        persist({"state": "pending"})
    assert saves == []
    persist({"state": "pending"})
    assert len(saves) == 1
    for _ in range(6):
        persist({"state": "pending"})
    assert len(saves) == 3


def test_progress_notifications_are_throttled_but_completion_is_emitted():
    emitted = []
    callback = BackupService._throttled_progress_callback(
        lambda target, progress, message: emitted.append((target, progress, message)),
        interval=60,
    )
    assert callback is not None

    callback("target", 0.1, "copy")
    callback("target", 0.2, "copy")
    callback("target", 1.0, "complete")

    assert emitted == [("target", 0.1, "copy"), ("target", 1.0, "complete")]


def test_resume_skips_existing_files(tmp_path):
    """目标已存在且校验一致的文件在重新备份时跳过（mtime 不变）"""
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    svc = BackupService(checksum_service=ChecksumService())

    job = svc.create_backup_job(str(src), [str(dst)])
    result = svc.execute_backup(job)
    assert result.status == BackupStatus.COMPLETED

    mtimes = {p.name: p.stat().st_mtime_ns for p in dst.iterdir() if p.is_file()}
    assert len(mtimes) == 3

    # 再次执行同一备份：文件应被跳过而非重拷
    job2 = svc.create_backup_job(str(src), [str(dst)])
    result2 = svc.execute_backup(job2)
    assert result2.status == BackupStatus.COMPLETED
    for p in dst.iterdir():
        if p.is_file():
            assert p.stat().st_mtime_ns == mtimes[p.name]


def test_incremental_existing_files_are_independently_verified(tmp_path):
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "incremental.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())

    first = svc.execute_backup(svc.create_backup_job(str(src), [str(dst)]))
    assert first.targets[0].verified
    incremental = svc.create_incremental_backup_job(str(src), [str(dst)])

    result = svc.execute_backup(incremental)

    assert result.status == BackupStatus.COMPLETED
    assert result.targets[0].verified
    manifest = db.get_backup_manifest(result.job_id)
    assert manifest is not None
    assert manifest["strict_ready"]
    assert manifest["state"] == "committed"
    assert len(manifest["document"]["files"]) == 3
    db.close_all()


def test_unverified_copy_cannot_commit_strict_delivery_manifest(tmp_path):
    src = _make_sources(tmp_path, count=1)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "unverified.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])

    result = svc.execute_backup(job, verify=False)

    manifest = db.get_backup_manifest(result.job_id)
    assert manifest is not None
    assert not manifest["strict_ready"]
    assert manifest["state"] == "incomplete"
    assert result.__dict__["strict_ready"] is False
    db.close_all()


def test_manifest_commit_rechecks_published_file_identity(tmp_path):
    src = _make_sources(tmp_path, count=1)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "manifest-identity.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    result = svc.execute_backup(job)
    manifest = db.get_backup_manifest(result.job_id)
    assert manifest is not None
    assert manifest["strict_ready"]

    delivered = dst / "f0.dat"
    delivered.write_bytes(b"X" * delivered.stat().st_size)

    assert not db.commit_backup_manifest(result.job_id)
    manifest = db.get_backup_manifest(result.job_id)
    assert manifest is not None
    assert not manifest["strict_ready"]
    assert manifest["state"] == "incomplete"
    db.close_all()


def test_incremental_copy_ledger_persists_each_target_state(tmp_path):
    src = _make_sources(tmp_path, count=2)
    dst_a = tmp_path / "a"
    dst_b = tmp_path / "b"
    dst_a.mkdir()
    dst_b.mkdir()
    db = DatabaseService(db_path=tmp_path / "ledger.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    result = svc.execute_backup(
        svc.create_backup_job(str(src), [str(dst_a), str(dst_b)])
    )

    loaded = svc.load_job(result.job_id)
    assert loaded is not None
    assert all(
        target.copy_states == {"f0.dat": "committed", "f1.dat": "committed"}
        for target in loaded.targets
    )
    with db._connection() as connection:
        assert (
            connection.execute(
                "SELECT count(*) FROM backup_job_files WHERE job_id = ?",
                (result.job_id,),
            ).fetchone()[0]
            == 2
        )
        assert (
            connection.execute(
                "SELECT count(*) FROM backup_job_copies WHERE job_id = ? AND state = 'committed'",
                (result.job_id,),
            ).fetchone()[0]
            == 4
        )
    db.close_all()


def test_progress_updates_do_not_rewrite_full_source_snapshot(tmp_path):
    src = _make_sources(tmp_path, count=2)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "incremental-progress.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    job.status = BackupStatus.RUNNING
    target = job.targets[0]
    target.pending_files = [item["relative"] for item in job.__dict__["_files_cache"]]
    db.save_backup_job(job)
    with db._connection() as connection:
        before = connection.execute(
            "SELECT snapshot_json FROM backup_jobs WHERE job_id = ?", (job.job_id,)
        ).fetchone()[0]

    db.save_backup_progress(
        job,
        None,
        [
            {
                "target_path": str(dst),
                "relative_path": "f0.dat",
                "state": "writing",
                "stage_path": str(dst / ".dit-job-stage"),
                "bytes_written": 512,
            }
        ],
        force=True,
    )
    with db._connection() as connection:
        after = connection.execute(
            "SELECT snapshot_json FROM backup_jobs WHERE job_id = ?", (job.job_id,)
        ).fetchone()[0]
        progress_state = connection.execute(
            """SELECT state, bytes_written FROM backup_job_copies
               WHERE job_id = ? AND target_path = ? AND relative_path = 'f0.dat'""",
            (job.job_id, str(dst)),
        ).fetchone()

    assert before == after
    assert tuple(progress_state) == ("writing", 512)
    db.close_all()


def test_interrupted_ledger_cleans_owned_stage_and_requeues_file(tmp_path):
    src = _make_sources(tmp_path, count=1)
    dst = tmp_path / "dst"
    dst.mkdir()
    db_path = tmp_path / "interrupted-ledger.db"
    db = DatabaseService(db_path=db_path)
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    job.status = BackupStatus.RUNNING
    job.targets[0].pending_files = ["f0.dat"]
    db.save_backup_job(job)
    stage = dst / ".dit-interrupted-stage"
    stage.write_bytes(b"partial")
    db.save_backup_progress(
        job,
        None,
        [
            {
                "target_path": str(dst),
                "relative_path": "f0.dat",
                "state": "writing",
                "stage_path": str(stage),
                "bytes_written": 7,
            }
        ],
        force=True,
    )
    db.close_all()

    reopened = DatabaseService(db_path=db_path)
    recovered = BackupService(db_service=reopened).load_job(job.job_id)

    assert recovered is not None
    assert recovered.status == BackupStatus.FAILED
    assert recovered.targets[0].failed_files == ["f0.dat"]
    assert recovered.targets[0].pending_files == set()
    assert not stage.exists()
    assert recovered.targets[0].copy_states["f0.dat"] == "failed"
    reopened.close_all()


def test_interrupted_recovery_preserves_committed_copies(tmp_path):
    src = _make_sources(tmp_path, count=2)
    dst = tmp_path / "dst"
    db_path = tmp_path / "partial-recovery.db"
    db = DatabaseService(db_path=db_path)
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    job.status = BackupStatus.RUNNING
    target = job.targets[0]
    target.status = CopyStatus.COPYING
    target.pending_files = ["f1.dat"]
    target.copy_states = {"f0.dat": "committed", "f1.dat": "writing"}
    committed = dst / "f0.dat"
    committed.parent.mkdir(parents=True, exist_ok=True)
    committed.write_bytes((src / "f0.dat").read_bytes())
    stat = committed.stat()
    target.copy_identities = {
        "f0.dat": {
            "st_dev": stat.st_dev,
            "st_ino": stat.st_ino,
            "st_size": stat.st_size,
            "st_mtime_ns": stat.st_mtime_ns,
            "st_ctime_ns": stat.st_ctime_ns,
        }
    }
    db.save_backup_job(job)
    stage = dst / ".dit-interrupted-f1"
    stage.write_bytes(b"partial")
    db.save_backup_progress(
        job,
        None,
        [
            {
                "target_path": str(dst),
                "relative_path": "f1.dat",
                "state": "writing",
                "stage_path": str(stage),
                "bytes_written": 7,
            }
        ],
        force=True,
    )
    db.close_all()

    reopened = DatabaseService(db_path=db_path)
    recovered = BackupService(db_service=reopened).load_job(job.job_id)
    assert recovered is not None
    assert recovered.targets[0].failed_files == ["f1.dat"]
    assert recovered.targets[0].copy_states["f0.dat"] == "committed"
    assert recovered.targets[0].completed_files == 1
    assert recovered.targets[0].copied_bytes == committed.stat().st_size
    assert committed.read_bytes() == (src / "f0.dat").read_bytes()
    assert not stage.exists()
    reopened.close_all()


def test_resume_repairs_corrupted_target(tmp_path):
    """目标存在但内容不一致（同大小）时重新拷贝修复"""
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    # 预置一个大小相同但内容全零的损坏文件
    (dst / "f0.dat").write_bytes(b"\x00" * 10000)

    svc = BackupService(checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    result = svc.execute_backup(job)
    assert result.status == BackupStatus.COMPLETED
    assert (dst / "f0.dat").read_bytes() == (src / "f0.dat").read_bytes()


def _backup_with_one_failure(tmp_path, monkeypatch):
    """构造「f1.dat 拷贝失败」的备份并返回 (svc, db, job, dst, original_copy)"""
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "test.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    original = svc.checksum_service.copy_file_with_checksum_to_targets

    def failing_copy(
        src_path,
        destinations,
        algorithm=None,
        progress_callback=None,
        cancel_check=None,
        **kwargs,
    ):
        if "f1.dat" in str(src_path):
            from DITWorkstation.Models import ChecksumAlgorithm

            checksum = svc.checksum_service.compute_file_checksum_fresh(
                src_path, algorithm or ChecksumAlgorithm.XXHASH64
            )
            return checksum, dict.fromkeys(destinations, "模拟拷贝失败")
        from DITWorkstation.Models import ChecksumAlgorithm

        return original(
            src_path,
            destinations,
            algorithm or ChecksumAlgorithm.XXHASH64,
            progress_callback,
            cancel_check,
            **kwargs,
        )

    monkeypatch.setattr(
        svc.checksum_service, "copy_file_with_checksum_to_targets", failing_copy
    )
    job = svc.create_backup_job(str(src), [str(dst)])
    result = svc.execute_backup(job, project_id="proj1")
    assert result.status == BackupStatus.FAILED
    assert result.targets[0].status == CopyStatus.FAILED
    return svc, db, job, dst, original


def test_failed_files_collected_and_persisted(tmp_path, monkeypatch):
    """失败文件写入 BackupTarget.failed_files 并持久化到 DB"""
    svc, db, job, dst, _ = _backup_with_one_failure(tmp_path, monkeypatch)
    target = job.targets[0]
    assert "f1.dat" in target.failed_files
    assert "f0.dat" not in target.failed_files

    # DB 持久化
    raw = db.get_backup_job(job.job_id)
    assert raw is not None
    assert raw is not None
    assert raw["status"] == "failed"
    assert "f1.dat" in raw["targets"][0]["failed_files"]
    assert "f1.dat" in raw["failed_files_by_target"][str(dst)]

    # load_job 恢复
    loaded = svc.load_job(job.job_id)
    assert loaded is not None
    assert loaded.targets[0].failed_files == ["f1.dat"]
    assert loaded.targets[0].status == CopyStatus.FAILED


def test_retry_failed_files_only_retries_failures(tmp_path, monkeypatch):
    """重试只拷贝失败文件，且成功后状态更新为 completed"""
    svc, db, job, dst, original = _backup_with_one_failure(tmp_path, monkeypatch)
    # 解除失败模拟
    monkeypatch.setattr(
        svc.checksum_service,
        "copy_file_with_checksum_to_targets",
        original,
    )

    # 记录成功文件的 mtime，验证重试时不会被重拷
    m0 = (dst / "f0.dat").stat().st_mtime_ns
    m2 = (dst / "f2.dat").stat().st_mtime_ns

    result = svc.retry_failed_files(job.job_id, project_id="proj1")
    assert result is not None
    assert result.status == BackupStatus.COMPLETED
    assert result.targets[0].failed_files == []
    assert (dst / "f1.dat").exists()
    assert (dst / "f0.dat").stat().st_mtime_ns == m0
    assert (dst / "f2.dat").stat().st_mtime_ns == m2

    raw = db.get_backup_job(job.job_id)
    assert raw is not None
    assert raw["status"] == "completed"
    assert raw["targets"][0]["failed_files"] == []


def test_retry_uses_persisted_snapshot_without_rescanning_source(tmp_path, monkeypatch):
    """重试有快照时不扫描整个介质，只检查失败文件当前是否仍可用。"""
    svc, _db, job, _dst, original = _backup_with_one_failure(tmp_path, monkeypatch)
    monkeypatch.setattr(
        svc.checksum_service, "copy_file_with_checksum_to_targets", original
    )
    monkeypatch.setattr(
        svc,
        "scan_source",
        lambda _path: (_ for _ in ()).throw(AssertionError("不应重扫")),
    )

    result = svc.retry_failed_files(job.job_id, project_id="proj1")
    assert result.status == BackupStatus.COMPLETED


def test_incremental_backup_skips_unchanged_files(tmp_path, monkeypatch):
    """增量备份复用已有目标内容，只有变化文件会被重新发布。"""
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "incremental.db")
    project = db.create_project(name="增量")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    svc.execute_backup(
        svc.create_backup_job(str(src), [str(dst)]), project_id=project.project_id
    )

    changed = src / "f1.dat"
    changed.write_bytes(os.urandom(10000))
    calls = []
    original = svc.checksum_service.copy_file_with_checksum_to_targets

    def tracking_copy(src_path, destinations, *args, **kwargs):
        calls.append(os.path.basename(src_path))
        return original(src_path, destinations, *args, **kwargs)

    monkeypatch.setattr(
        svc.checksum_service, "copy_file_with_checksum_to_targets", tracking_copy
    )

    job = svc.create_incremental_backup_job(
        str(src), [str(dst)], project_id=project.project_id
    )
    assert job.__dict__["_unchanged_files"] == 2
    result = svc.execute_backup(job, project_id=project.project_id)
    assert result.status == BackupStatus.COMPLETED
    assert sorted(calls) == ["f0.dat", "f1.dat", "f2.dat"]


def test_retry_missing_job_returns_none(tmp_path):
    """重试不存在的作业返回 None"""
    db = DatabaseService(db_path=tmp_path / "test.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    assert svc.retry_failed_files("nope") is None


def test_retry_without_failures_is_noop(tmp_path):
    """作业无失败文件时重试直接返回原作业"""
    src = _make_sources(tmp_path)
    dst = tmp_path / "dst"
    dst.mkdir()
    db = DatabaseService(db_path=tmp_path / "test.db")
    svc = BackupService(db_service=db, checksum_service=ChecksumService())
    job = svc.create_backup_job(str(src), [str(dst)])
    svc.execute_backup(job, project_id="proj1")
    result = svc.retry_failed_files(job.job_id)
    assert result is not None
    assert result.status == BackupStatus.COMPLETED


def test_migration_adds_failed_files_column(tmp_path):
    """旧数据库自动补齐 failed_files_json 列"""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE backup_jobs (
            job_id TEXT PRIMARY KEY,
            project_id TEXT,
            source_path TEXT NOT NULL,
            algorithm TEXT DEFAULT 'xxhash64',
            total_files INTEGER DEFAULT 0,
            total_bytes INTEGER DEFAULT 0,
            status TEXT DEFAULT 'idle',
            targets_json TEXT DEFAULT '[]',
            created_at TEXT NOT NULL,
            completed_at TEXT
        );
    """)
    conn.commit()
    conn.close()

    db = DatabaseService(db_path=db_path)
    with db._connection() as conn:
        cols = [
            r["name"] for r in conn.execute("PRAGMA table_info(backup_jobs)").fetchall()
        ]
    assert "failed_files_json" in cols


def test_migration_creates_recovery_backup(tmp_path):
    """旧库迁移前生成 SQLite 一致性备份。"""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE marker (value TEXT)")
    conn.execute("INSERT INTO marker VALUES ('before-migration')")
    conn.commit()
    conn.close()

    DatabaseService(db_path=db_path)
    backup = tmp_path / "old.db.pre-migration.bak"
    assert backup.exists()
    backup_conn = sqlite3.connect(str(backup))
    assert (
        backup_conn.execute("SELECT value FROM marker").fetchone()[0]
        == "before-migration"
    )
    backup_conn.close()


def test_running_backup_is_recovered_as_retryable(tmp_path):
    """数据库重新打开时，running 任务转为失败文件待重试状态。"""
    db_path = tmp_path / "test.db"
    db = DatabaseService(db_path=db_path)
    job = BackupJob(
        job_id="running-1",
        source_path=str(tmp_path / "src"),
        status=BackupStatus.RUNNING,
        created_at=datetime.now(UTC),
        targets=[
            BackupTarget(
                path=str(tmp_path / "dst"),
                status=CopyStatus.COPYING,
                pending_files=["unfinished.dat"],
                total_files=2,
            )
        ],
        total_files=2,
    )
    # 以不存在 project_id 验证外键兼容处理，并保证任务仍可恢复。
    assert db.save_backup_job(job, project_id="missing-project")
    db.close_all()

    recovered = DatabaseService(db_path=db_path)
    raw = recovered.get_backup_job("running-1")
    assert raw is not None
    assert raw["status"] == "failed"
    assert raw["targets"][0]["failed_files"] == ["unfinished.dat"]
    assert raw["targets"][0]["pending_files"] == []


def test_backup_history_ui_shows_failed_files(tmp_path, monkeypatch):
    """备份历史表展示失败作业，选中后显示失败文件并启用重试按钮"""
    _, db, _, _, _ = _backup_with_one_failure(tmp_path, monkeypatch)

    from DITWorkstation.Views.backup_view import BackupView

    view = BackupView(db_service=db)
    view.show()
    view._load_backup_history()
    assert view.history_table.rowCount() == 1

    view.history_table.selectRow(0)
    assert "f1.dat" in view.history_failed_label.text()
    assert view.retry_btn.isEnabled()
