"""ASC MHL（Media Hash List）清单服务。

支持 ASC MHL 规范（https://github.com/ascmitc/mhl-specification）：

- 生成：``generate_asc_mhl`` 产出 ``<ascmhl version="2.0">`` 结构的 XML，
  兼容 Silverstack / OffShoot(Hedge) / YoYotta 等行业标准工具读取；
- 写入：``write_mhl_to_folder`` 按 ASC MHL 目录约定写入
  ``<目标>/.ascmhl/<名称>-<代数>-ascmhl.xml``；
- 解析：``parse_mhl`` 宽容读取 ASC MHL（``<ascmhl>`` 根）与
  原始 MHL（``<hashlist>`` 根）两种格式；
- 校验：``verify_against_mhl`` 依据清单逐文件核对哈希，
  支持取消与进度回调。

哈希格式名映射遵循 ASC MHL 规范命名（``xxh64``/``md5``）。
"""

import getpass
import os
import socket
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from DITWorkstation.Models import ChecksumAlgorithm
from DITWorkstation.Utils import logger
from DITWorkstation.Utils.common import (
    normalize_name_key,
    portable_relative_path,
)

TOOL_NAME = "DIT工作站"
TOOL_VERSION = "1.0"

# ASC MHL 规范哈希格式名 <-> 本项目算法
ASC_TO_ALGORITHM = {
    "xxh64": ChecksumAlgorithm.XXHASH64,
    "xxhash64": ChecksumAlgorithm.XXHASH64,  # 历史自产清单的写法
    "md5": ChecksumAlgorithm.MD5,
}
ALGORITHM_TO_ASC = {
    ChecksumAlgorithm.XXHASH64: "xxh64",
    ChecksumAlgorithm.MD5: "md5",
}

MHL_DIR_NAME = ".ascmhl"


@dataclass
class MHLFileEntry:
    """MHL 清单中的单文件哈希记录。"""

    path: str  # 相对路径（POSIX 分隔符）
    size: int | None = None
    last_modification_date: str | None = None
    hash_format: str = ""
    hash_value: str = ""


@dataclass
class MHLVerifyResult:
    """按清单校验的结果汇总。"""

    verified: int = 0
    mismatched: int = 0
    missing: int = 0
    skipped: int = 0
    cancelled: bool = False
    details: list[dict] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"校验通过 {self.verified} 个"]
        if self.mismatched:
            parts.append(f"哈希不匹配 {self.mismatched} 个")
        if self.missing:
            parts.append(f"文件缺失 {self.missing} 个")
        if self.skipped:
            parts.append(f"跳过 {self.skipped} 个")
        if self.cancelled:
            parts.append("已取消")
        return "，".join(parts)


def _now_iso() -> str:
    """ASC MHL 要求带时区的 ISO8601 时间。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def generate_asc_mhl(
    files: list[dict],
    algorithm: ChecksumAlgorithm,
    source_root: str = "",
) -> str:
    """生成 ASC MHL v2 XML 字符串。

    Args:
        files: 文件列表，每项需含 ``path``（绝对或相对）、``size``；
            可选 ``checksum``（已有哈希值）与 ``relative``（相对路径）。
            缺 ``checksum`` 的项由调用方保证已计算——本函数不做 IO。
        algorithm: 生成清单时使用的哈希算法
        source_root: 源根目录（仅写入备注用途，可为空）
    """
    asc_format = ALGORITHM_TO_ASC.get(algorithm, algorithm.value)
    root = ET.Element("ascmhl", {"version": "2.0"})

    creator = ET.SubElement(root, "creatorinfo")
    try:
        ET.SubElement(creator, "hostname").text = socket.gethostname()
        ET.SubElement(creator, "username").text = getpass.getuser()
    except Exception as e:  # 主机信息非关键，失败不阻断清单生成
        logger.debug(f"读取主机信息失败（已跳过）: {e}")
    ET.SubElement(creator, "toolname").text = TOOL_NAME
    ET.SubElement(creator, "toolversion").text = TOOL_VERSION
    ET.SubElement(creator, "creationdate").text = _now_iso()

    process = ET.SubElement(root, "processinfo")
    ET.SubElement(process, "process").text = "generation"
    ET.SubElement(process, "hashformat").text = asc_format
    if source_root:
        ET.SubElement(process, "source").text = source_root

    for info in files:
        rel = info.get("relative") or Path(info["path"]).name
        entry = ET.SubElement(root, "hash")
        normalized_rel = unicodedata.normalize("NFC", str(rel))
        ET.SubElement(entry, "path").text = portable_relative_path(
            normalized_rel
        ).as_posix()
        ET.SubElement(entry, "size").text = str(info.get("size", ""))
        mtime = info.get("last_modification_date")
        if mtime:
            ET.SubElement(entry, "lastmodificationdate").text = mtime
        ET.SubElement(entry, "hashformat").text = asc_format
        ET.SubElement(entry, "hashvalue").text = info["checksum"]

    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(
        root, encoding="unicode"
    )


def next_mhl_generation(target_dir: Path, source_name: str) -> int:
    """返回目标目录 .ascmhl 内指定源名称的下一个清单代数（从 1 开始）。"""
    source_name = unicodedata.normalize("NFC", source_name)
    mhl_dir = Path(target_dir) / MHL_DIR_NAME
    if not mhl_dir.is_dir():
        return 1
    max_gen = 0
    prefix = f"{source_name}-"
    suffix = "-ascmhl.xml"
    for xml in mhl_dir.iterdir():
        if not xml.is_file():
            continue
        normalized_name = unicodedata.normalize("NFC", xml.name)
        if not (
            normalized_name.startswith(prefix) and normalized_name.endswith(suffix)
        ):
            continue
        stem = normalized_name[len(prefix) : -len(suffix)]
        if stem.isdigit():
            max_gen = max(max_gen, int(stem))
    return max_gen + 1


def write_mhl_to_folder(mhl_xml: str, target_dir: Path, source_name: str) -> Path:
    """按 ASC MHL 约定把清单写入 ``<target>/.ascmhl/<name>-<gen>-ascmhl.xml``。

    Returns:
        写入的清单文件路径。
    """
    source_name = unicodedata.normalize("NFC", source_name)
    mhl_dir = Path(target_dir) / MHL_DIR_NAME
    mhl_dir.mkdir(parents=True, exist_ok=True)
    generation = next_mhl_generation(mhl_dir.parent, source_name)
    mhl_path = mhl_dir / f"{source_name}-{generation:04d}-ascmhl.xml"
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=mhl_dir,
            prefix=".dit-mhl-",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(mhl_xml)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, mhl_path)
        if os.name != "nt":
            directory_fd = os.open(mhl_dir, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except Exception:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    logger.info(f"ASC MHL 清单已写入: {mhl_path}")
    return mhl_path


def parse_mhl(mhl_path: str | Path) -> tuple[str, list[MHLFileEntry]]:
    """解析 MHL 清单文件，返回 (根目录备注, 条目列表)。

    兼容 ASC MHL（``<ascmhl>``）与原始 MHL（``<hashlist>``）两种格式；
    单条目 ``hashformat`` 缺失时回退到 processinfo 声明的全局算法。
    Raises:
        ValueError: 不是合法 MHL 结构时抛出。
    """
    tree = ET.parse(str(mhl_path))
    root = tree.getroot()
    if root.tag == "ascmhl":
        default_format = ""
        process = root.find("processinfo")
        if process is not None:
            hf = process.find("hashformat")
            if hf is not None and hf.text:
                default_format = hf.text.strip().lower()
    elif root.tag == "hashlist":
        default_format = ""
    else:
        raise ValueError(f"无法识别的 MHL 格式: <{root.tag}>")

    entries: list[MHLFileEntry] = []
    for node in root.findall("hash"):
        path_node = node.find("path")
        if path_node is None or not (path_node.text or "").strip():
            continue
        fmt_node = node.find("hashformat")
        value_node = node.find("hashvalue")
        size_node = node.find("size")
        date_node = node.find("lastmodificationdate") or node.find("hashdate")
        size_text = size_node.text if size_node is not None else None
        fmt_text = (fmt_node.text if fmt_node is not None else "") or default_format
        entries.append(
            MHLFileEntry(
                path=unicodedata.normalize("NFC", path_node.text.strip()),
                size=int(size_text) if size_text and size_text.isdigit() else None,
                last_modification_date=date_node.text
                if date_node is not None
                else None,
                hash_format=(fmt_text or "").strip().lower(),
                hash_value=value_node.text.strip() if value_node is not None else "",
            )
        )
    return "", entries


def _find_mhl_file(root: Path, relative_path: Path) -> Path | None:
    """在 root 下定位清单条目：兼容 NFC/NFD 与大小写差异（macOS 常见）。

    优先按原样/Unicode 归一化变体直接命中；失败时逐段按
    normalize_name_key 匹配目录项（不跟随越界路径）。
    """
    candidates = []
    for form in ("NFC", "NFD"):
        candidate = Path(
            *[unicodedata.normalize(form, part) for part in relative_path.parts]
        )
        if candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        direct = (root / candidate).resolve()
        if direct.is_relative_to(root) and direct.is_file():
            return direct
    current = root
    for part in relative_path.parts:
        try:
            if (current / part).exists():
                next_path = (current / part).resolve()
            else:
                target_key = normalize_name_key(part)
                matches = [
                    child
                    for child in current.iterdir()
                    if normalize_name_key(child.name) == target_key
                ]
                if len(matches) != 1:
                    return None
                next_path = matches[0].resolve()
        except OSError:
            return None
        if not next_path.is_relative_to(root):
            return None
        current = next_path
    return current if current.is_file() else None


def verify_against_mhl(
    mhl_path: str | Path,
    root_dir: str | Path,
    checksum_service,
    cancel_check=None,
    progress_callback=None,
) -> MHLVerifyResult:
    """依据 MHL 清单逐文件核对哈希。

    Args:
        mhl_path: MHL XML 文件路径
        root_dir: 清单内相对路径的基准目录（卡/盘/备份目录）
        checksum_service: ChecksumService 实例
        cancel_check: 取消回调
        progress_callback: (completed, total, message) 进度回调

    Returns:
        MHLVerifyResult，含逐文件明细。
    """
    _, entries = parse_mhl(mhl_path)
    root = Path(root_dir)
    result = MHLVerifyResult()
    total = len(entries)
    root_resolved = root.resolve()

    def verify_entry(entry: MHLFileEntry) -> dict:
        if cancel_check and cancel_check():
            return {"path": entry.path, "status": "cancelled"}
        algorithm = ASC_TO_ALGORITHM.get(entry.hash_format)
        if algorithm is None:
            return {
                "path": entry.path,
                "status": "skipped",
                "reason": f"不支持的算法 {entry.hash_format}",
            }
        try:
            relative_path = portable_relative_path(
                unicodedata.normalize("NFC", entry.path)
            )
        except ValueError:
            return {
                "path": entry.path,
                "status": "skipped",
                "reason": "清单路径必须位于指定根目录内",
            }
        found = _find_mhl_file(root_resolved, relative_path)
        if found is None:
            return {"path": entry.path, "status": "missing"}
        if not found.is_relative_to(root_resolved):
            return {
                "path": entry.path,
                "status": "skipped",
                "reason": "清单路径解析后超出指定根目录",
            }
        if not found.is_file():
            return {"path": entry.path, "status": "missing"}
        try:
            actual = checksum_service.compute_file_checksum_fresh(
                str(found), algorithm, cancel_check=cancel_check
            )
        except InterruptedError:
            return {"path": entry.path, "status": "cancelled"}
        if actual.hash_value.lower() == entry.hash_value.lower():
            return {"path": entry.path, "status": "verified"}
        return {
            "path": entry.path,
            "status": "mismatched",
            "expected": entry.hash_value,
            "actual": actual.hash_value,
        }

    worker_count = min(4, max(1, total))
    batch_size = worker_count * 2
    processed = 0
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        for start in range(0, total, batch_size):
            if cancel_check and cancel_check():
                result.cancelled = True
                break
            batch = entries[start : start + batch_size]
            futures = [executor.submit(verify_entry, entry) for entry in batch]
            batch_results: list[dict | None] = [None] * len(batch)
            future_indexes = {future: offset for offset, future in enumerate(futures)}
            for future in as_completed(futures):
                batch_results[future_indexes[future]] = future.result()
            for detail in batch_results:
                if detail is None:
                    continue
                status = detail["status"]
                if status == "cancelled":
                    result.cancelled = True
                    break
                if status == "verified":
                    result.verified += 1
                elif status == "mismatched":
                    result.mismatched += 1
                elif status == "missing":
                    result.missing += 1
                else:
                    result.skipped += 1
                result.details.append(detail)
                processed += 1
                if progress_callback:
                    progress_callback(processed, total, f"校验: {detail['path']}")
            if result.cancelled:
                break

    if progress_callback and not result.cancelled:
        progress_callback(total, total, "MHL 校验完成")
    logger.info(f"MHL 校验完成: {result.summary()} ({mhl_path})")
    return result
