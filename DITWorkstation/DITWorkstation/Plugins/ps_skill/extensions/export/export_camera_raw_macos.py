#!/usr/bin/env python3
"""macOS Camera Raw 图形界面导出适配器。

Camera Raw 的批量存储属于应用级界面流程，因此与跨平台 XMP 写入器分离。
适配器使用用户现有的 Camera Raw“存储选项”默认值，选择当前批次中的全部文件，
调用存储，接受选项对话框，并在确认所有预期 JPEG 都存在后才报告成功。
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CORE_SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(CORE_SCRIPTS))
from psraw import (  # type: ignore[reportMissingImports]
    ChineseArgumentParser,
    WorkflowError,
    find_photoshop,
    iter_raw_files,
    resolve_folder,
    sidecar_path,
)


def _run(args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=False,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def _capture_datetime(raw_path: Path) -> dt.datetime:
    exiftool = shutil.which("exiftool")
    if exiftool:
        proc = _run([exiftool, "-s3", "-DateTimeOriginal", str(raw_path)], timeout=30)
        value = proc.stdout.strip()
        if proc.returncode == 0 and value:
            try:
                return dt.datetime.strptime(value[:19], "%Y:%m:%d %H:%M:%S")
            except ValueError:
                value = ""

    if sys.platform == "darwin":
        proc = _run(
            ["mdls", "-raw", "-name", "kMDItemContentCreationDate", str(raw_path)],
            timeout=30,
        )
        value = proc.stdout.strip().strip('"')
        if proc.returncode == 0 and value and value != "(null)":
            try:
                return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))  # noqa: FURB162
            except ValueError:
                value = ""

    try:
        from PIL import Image  # type: ignore

        with Image.open(raw_path) as image:
            exif = image.getexif()
            for tag in (36867, 36868, 306):
                value = exif.get(tag)
                if value:
                    if isinstance(value, bytes):
                        value = value.decode("ascii", errors="ignore")
                    try:
                        return dt.datetime.strptime(
                            str(value)[:19], "%Y:%m:%d %H:%M:%S"
                        )
                    except ValueError:
                        continue
    except (ImportError, OSError, ValueError):
        return dt.datetime.fromtimestamp(raw_path.stat().st_mtime)

    return dt.datetime.fromtimestamp(raw_path.stat().st_mtime)


def expected_export_name(
    raw_path: Path,
    *,
    template: str = "{date}{stem}.jpg",
) -> str:
    date = _capture_datetime(raw_path).strftime("%Y%m%d")
    return template.format(
        date=date, stem=raw_path.stem, name=raw_path.name, ext=".jpg"
    )


def _osa(script: str, *, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return _run(["osascript", "-e", script], timeout=timeout)


def _process_name(app: Path, override: str | None) -> str:
    if override:
        return override
    return app.stem


def _window_names(process_name: str) -> list[str]:
    script = f"""
tell application "System Events"
  if not (exists application process {json.dumps(process_name, ensure_ascii=False)}) then return ""
  tell application process {json.dumps(process_name, ensure_ascii=False)}
    get name of every window
  end tell
end tell
"""
    proc = _osa(script)
    if proc.returncode != 0:
        raise WorkflowError(
            "无法读取 Photoshop 窗口。请为终端或 Codex 开启辅助功能和自动化权限。"
            f" {proc.stderr.strip()}"
        )
    return [item.strip() for item in proc.stdout.strip().split(",") if item.strip()]


def _wait_windows(
    predicate, timeout: float, description: str, process_name: str
) -> list[str]:
    deadline = time.time() + timeout
    last: list[str] = []
    while time.time() < deadline:
        last = _window_names(process_name)
        if predicate(last):
            return last
        time.sleep(0.5)
    raise WorkflowError(f"等待“{description}”超时；窗口列表={last!r}")


def _camera_raw_open(windows: list[str]) -> bool:
    return any(name.startswith("Camera Raw") for name in windows)


def _send_keys(process_name: str, commands: str) -> None:
    script = f"""
tell application "System Events"
  tell application process {json.dumps(process_name, ensure_ascii=False)}
    set frontmost to true
{commands}
  end tell
end tell
"""
    proc = _osa(script)
    if proc.returncode != 0:
        raise WorkflowError(proc.stderr.strip() or "无法向 Photoshop 发送按键")


def _close_camera_raw(process_name: str) -> None:
    for _ in range(4):
        if not _camera_raw_open(_window_names(process_name)):
            return
        _send_keys(process_name, "    key code 53")
        try:
            _wait_windows(
                lambda windows: not _camera_raw_open(windows),
                8,
                "关闭 Camera Raw",
                process_name,
            )
            return
        except WorkflowError as exc:
            if "超时" not in str(exc):
                raise
            time.sleep(2)
    raise WorkflowError(
        f"无法关闭 Camera Raw；窗口列表={_window_names(process_name)!r}"
    )


def _wait_for_save_dialog(
    process_name: str,
    *,
    before: set[str],
    timeout: float,
) -> str:
    deadline = time.time() + timeout
    known = {"Save Options", "存储选项", "保存选项"}
    last: list[str] = []
    while time.time() < deadline:
        last = _window_names(process_name)
        candidates = [
            name
            for name in last
            if name and name not in before and not name.startswith("Camera Raw")
        ]
        if candidates:
            return candidates[0]
        for name in last:
            if name in known:
                return name
        time.sleep(0.5)
    raise WorkflowError(f"等待 Camera Raw 存储选项对话框超时；窗口列表={last!r}")


def _wait_for_outputs(paths: list[Path], timeout: float) -> list[Path]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        missing = [
            path
            for path in paths
            if not path.is_file() or path.stat().st_size <= 100_000
        ]
        if not missing:
            return []
        time.sleep(1)
    return [
        path for path in paths if not path.is_file() or path.stat().st_size <= 100_000
    ]


def main(argv: list[str] | None = None) -> int:
    parser = ChineseArgumentParser(description=__doc__)
    parser.add_argument("--folder", required=True, help="RAW 文件所在目录。")
    parser.add_argument("--output", required=True, help="导出目录。")
    parser.add_argument(
        "--batch-size", type=int, default=20, help="每批打开的文件数量。"
    )
    parser.add_argument("--start", type=int, default=0, help="跳过前 N 个文件。")
    parser.add_argument("--limit", type=int, default=0, help="最多处理的文件数量。")
    parser.add_argument("--recursive", action="store_true", help="递归处理子目录。")
    parser.add_argument("--photoshop-app", default=None, help="Photoshop 应用路径。")
    parser.add_argument(
        "--photoshop-process", default=None, help="Photoshop 进程名称。"
    )
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖已有输出。")
    parser.add_argument(
        "--allow-missing-sidecars", action="store_true", help="允许缺少 sidecar。"
    )
    parser.add_argument("--dry-run", action="store_true", help="只预览，不导出。")
    parser.add_argument(
        "--save-dialog-timeout", type=float, default=90, help="等待存储对话框的秒数。"
    )
    parser.add_argument(
        "--export-timeout", type=float, default=240, help="等待输出完成的秒数。"
    )
    args = parser.parse_args(argv)

    folder = resolve_folder(args.folder)
    output = Path(args.output).expanduser().resolve()
    app = find_photoshop(args.photoshop_app)
    if not app:
        raise WorkflowError("未找到 Adobe Photoshop，请显式传入 --photoshop-app")
    process_name = _process_name(app, args.photoshop_process)

    files = iter_raw_files(folder, recursive=args.recursive)
    if args.start > 0:
        files = files[args.start :]
    if args.limit > 0:
        files = files[: args.limit]
    if not files:
        raise WorkflowError("未找到 RAW 文件")

    missing_sidecars = [raw for raw in files if not sidecar_path(raw).is_file()]
    if missing_sidecars and not args.allow_missing_sidecars:
        raise WorkflowError(
            f"{len(missing_sidecars)} 个所选 RAW 文件缺少 sidecar。"
            "请先运行 psraw.py apply，或传入 --allow-missing-sidecars。"
        )

    expected = [output / expected_export_name(raw) for raw in files]
    conflicts = [path for path in expected if path.exists()]
    if conflicts and not args.overwrite:
        sample = "\n".join(str(path) for path in conflicts[:10])
        raise WorkflowError(
            f"已有 {len(conflicts)} 个输出文件存在。请移动它们，或传入 --overwrite。\n{sample}"
        )

    batch_size = max(1, min(int(args.batch_size), 50))
    batches = [
        files[index : index + batch_size] for index in range(0, len(files), batch_size)
    ]

    if args.dry_run:
        print(
            json.dumps(
                {
                    "platform": "macOS",
                    "photoshop": str(app),
                    "process": process_name,
                    "output": str(output),
                    "raw_count": len(files),
                    "batches": len(batches),
                    "expected_files": [str(path) for path in expected],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    output.mkdir(parents=True, exist_ok=True)
    if conflicts and args.overwrite:
        for path in conflicts:
            path.unlink()

    if _camera_raw_open(_window_names(process_name)):
        _close_camera_raw(process_name)

    started = time.time()
    done = 0
    total = len(files)
    for offset in range(0, total, batch_size):
        batch = files[offset : offset + batch_size]
        batch_expected = expected[offset : offset + batch_size]
        for path in batch_expected:
            if path.exists() and args.overwrite:
                path.unlink()

        print(
            f"[{offset + 1:03d}-{offset + len(batch):03d}/{total}] 正在打开", flush=True
        )
        proc = _run(
            ["open", "-a", str(app), *[str(path) for path in batch]], timeout=60
        )
        if proc.returncode != 0:
            raise WorkflowError(
                proc.stderr.strip() or "无法在 Photoshop 中打开当前批次"
            )

        _wait_windows(_camera_raw_open, 180, "Camera Raw 窗口", process_name)
        time.sleep(max(6, min(18, len(batch) * 0.8)))

        before = set(_window_names(process_name))
        _send_keys(
            process_name,
            '    keystroke "a" using command down\n    delay 0.4\n    keystroke "s" using command down',
        )
        dialog = _wait_for_save_dialog(
            process_name,
            before=before,
            timeout=args.save_dialog_timeout,
        )
        _send_keys(process_name, "    key code 36")
        _wait_windows(
            lambda windows, dialog=dialog: dialog not in windows,
            30,
            "存储选项对话框关闭",
            process_name,
        )

        missing = _wait_for_outputs(batch_expected, args.export_timeout)
        if missing:
            raise WorkflowError(
                "存储后未生成以下文件：" + ", ".join(str(path) for path in missing)
            )

        time.sleep(4)
        _close_camera_raw(process_name)
        done += len(batch)
        elapsed = time.time() - started
        rate = done / elapsed if elapsed else 0.0
        print(f"[{done:03d}/{total}] 已导出；{rate:.2f} 个文件/秒", flush=True)

    print(f"已完成 {done} 个文件，用时 {time.time() - started:.1f} 秒")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (WorkflowError, OSError, subprocess.SubprocessError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
