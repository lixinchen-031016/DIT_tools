"""CSV 导出统一入口。

所有 CSV 导出都走 ``utf-8-sig``（带 BOM），保证 Excel 在 Windows/macOS
直接打开中文不乱码；取消与进度回调语义也在本模块统一，避免各导出点
各自实现一套写文件循环。
"""

import codecs
import csv
import io
from pathlib import Path

#: CSV 读取时的候选编码（按优先级）；覆盖 Excel 在中文 Windows/macOS 导出的常见编码
CSV_READ_ENCODINGS = (
    "utf-8-sig",
    "utf-8",
    "gb18030",
    "gbk",
    "big5",
    "cp1252",
)


def write_csv_rows(
    path: str | Path,
    headers: list[str],
    rows,
    *,
    encoding: str = "utf-8-sig",
    cancel_check=None,
    progress_callback=None,
) -> int:
    """把可迭代行写入 CSV，返回写入的数据行数。

    Args:
        path: 输出文件路径；父目录不存在时自动创建。
        headers: 表头列名。
        rows: 任意可迭代对象，每行是一个可写序列。
        encoding: 文本编码，默认 utf-8-sig。
        cancel_check: 可选取消检查；返回 True 时抛出 InterruptedError。
        progress_callback: 可选回调 ``(count, row)``，用于进度展示。

    Returns:
        实际写入的数据行数（不含表头）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    count = 0
    with open(target, "w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        for row in rows:
            if cancel_check and cancel_check():
                raise InterruptedError("CSV 导出已取消")
            writer.writerow(row)
            count += 1
            if progress_callback:
                progress_callback(count, row)
    return count


def _candidate_encodings(
    raw: bytes, encodings: tuple[str, ...] | None = None
) -> tuple[str, ...]:
    """根据 BOM 调整候选编码顺序，避免 UTF-16/UTF-32 被误判为 UTF-8。"""
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        detected = ("utf-32",)
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        detected = ("utf-16",)
    elif raw.startswith(codecs.BOM_UTF8):
        detected = ("utf-8-sig",)
    else:
        detected = ()
    base = encodings or CSV_READ_ENCODINGS
    return tuple(dict.fromkeys((*detected, *base)))


def read_csv_rows(
    path: str | Path, *, encodings: tuple[str, ...] | None = None
) -> tuple[list[dict], str | None]:
    """自动识别多种编码读取 CSV（DictReader），返回 ``(rows, error)``。

    优先依据 BOM 识别 UTF-8-SIG / UTF-16 / UTF-32，其余依次尝试
    UTF-8、GB18030、GBK、Big5 与 CP1252，兼容 Windows Excel 与 macOS
    导出的场记单/清单。
    """
    source = Path(path)
    try:
        raw = source.read_bytes()
    except OSError as exc:
        return [], str(exc)
    last_error: str | None = None
    for encoding in _candidate_encodings(raw, encodings):
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            last_error = f"{encoding}: {exc}"
            continue
        try:
            rows = list(csv.DictReader(io.StringIO(text, newline="")))
            return rows, None
        except (csv.Error, TypeError, ValueError) as exc:
            last_error = f"{encoding}: {exc}"
            continue
    return [], last_error or "无法解析 CSV"
