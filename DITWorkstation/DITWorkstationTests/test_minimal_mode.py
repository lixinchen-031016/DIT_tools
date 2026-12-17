"""普通版仍通过工作区和项目两级结构管理素材的集成测试。"""

from pathlib import Path

from DITWorkstation.App import config
from DITWorkstation.Services.media_import_service import MediaImportService


def test_personal_mode_import_preserves_workspace_project_layout(
    tmp_path, db_service, monkeypatch
):
    monkeypatch.setattr(config, "usage_mode", "personal")
    workspace_path = tmp_path / "workspace"
    workspace = db_service.create_workspace(name="个人工作区", path=str(workspace_path))
    project = db_service.create_project(
        name="个人项目", workspace_id=workspace.workspace_id
    )
    source = tmp_path / "source" / "one.jpg"
    source.parent.mkdir()
    source.write_bytes(b"personal-mode-media")

    result = MediaImportService(db_service=db_service).import_assets(
        project.project_id,
        [str(source)],
        compute_checksum=False,
        read_metadata=False,
        copy_to_workspace=True,
        workspace_dir=str(workspace_path / project.name),
    )

    target = workspace_path / project.name / source.name
    assert result["imported"] == 1
    assert target.read_bytes() == source.read_bytes()
    assert source.is_file()
    assert Path(db_service.get_media_assets(project.project_id)[0].file_path) == target
