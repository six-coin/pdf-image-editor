"""标记文件（``.psign``）的读写。

只承载本程序产生的荧光笔与文字，不含 PDF 原内容，也不含图片。格式是 UTF-8
编码的 JSON，方便排查，也方便以后加字段：

```
{
  "format": "sixcoin-psign",
  "version": 1,
  "pages": [
    {"width": 595.0, "height": 842.0, "items": [ ...to_pdf_dict()... ]}
  ]
}
```

每页都记录页面尺寸（pt）；没有标记的页也会保留成一个空页，这样「页数与文档
一致」的导入检查才有意义。这里不碰界面、不碰系统层，只做格式与模型互转。
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from app.core import fonts, palette
from app.errors import PsignError
from app.models import HighlightObject, Rect, TextObject, TextRun

FORMAT_NAME = "sixcoin-psign"
VERSION = 1
SUFFIX = ".psign"

_MAX_PAGE_SIDE = 100000.0


def page_payload(
    width: float, height: float, items: list[TextObject | HighlightObject]
) -> dict[str, Any]:
    """把一页的标记整理成可落盘的结构。顺序按 z 升序。"""
    return {
        "width": round(float(width), 3),
        "height": round(float(height), 3),
        "items": [item.to_pdf_dict() for item in sorted(items, key=lambda obj: obj.z)],
    }


def dumps(pages: list[dict[str, Any]]) -> bytes:
    payload = {"format": FORMAT_NAME, "version": VERSION, "pages": pages}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write(path: Path, pages: list[dict[str, Any]]) -> None:
    """原子写入：先写临时文件再替换，失败不会留下半个 .psign。"""
    target = Path(path)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PsignError(key="error.save_failed", reason=str(exc)) from exc
    temp = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    try:
        temp.write_bytes(dumps(pages))
        os.replace(temp, target)
    except OSError as exc:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise PsignError(key="error.save_failed", reason=str(exc)) from exc


def _finite(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def parse(data: bytes) -> dict[str, Any]:
    """解析并校验整份标记文件；任何结构问题都抛 ``PsignError``。"""
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PsignError(key="error.psign_invalid", name="") from exc
    if not isinstance(raw, dict):
        raise PsignError(key="error.psign_invalid", name="")
    if raw.get("format") != FORMAT_NAME or raw.get("version") != VERSION:
        raise PsignError(key="error.psign_invalid", name="")
    pages = raw.get("pages")
    if not isinstance(pages, list) or not pages:
        raise PsignError(key="error.psign_invalid", name="")
    cleaned: list[dict[str, Any]] = []
    for entry in pages:
        if not isinstance(entry, dict):
            raise PsignError(key="error.psign_invalid", name="")
        width = _finite(entry.get("width"))
        height = _finite(entry.get("height"))
        if (
            width is None
            or height is None
            or not (0 < width <= _MAX_PAGE_SIDE)
            or not (0 < height <= _MAX_PAGE_SIDE)
        ):
            raise PsignError(key="error.psign_invalid", name="")
        items = entry.get("items")
        if not isinstance(items, list):
            raise PsignError(key="error.psign_invalid", name="")
        cleaned.append(
            {
                "width": width,
                "height": height,
                "items": [item for item in items if isinstance(item, dict)],
            }
        )
    return {"format": FORMAT_NAME, "version": VERSION, "pages": cleaned}


def read(path: Path) -> dict[str, Any]:
    source = Path(path)
    try:
        data = source.read_bytes()
    except OSError as exc:
        raise PsignError(key="error.psign_invalid", name=source.name) from exc
    try:
        return parse(data)
    except PsignError as exc:
        # 解析层不知道文件名，这里补上，界面才能说清是哪个文件。
        raise PsignError(key="error.psign_invalid", name=source.name) from exc


def page_size(page: dict[str, Any]) -> tuple[float, float]:
    return float(page["width"]), float(page["height"])


def page_count(payload: dict[str, Any]) -> int:
    return len(payload["pages"])


def _valid_rect(rect: Rect) -> bool:
    return (
        all(math.isfinite(value) for value in (rect.x, rect.y, rect.w, rect.h))
        and rect.w > 0
        and rect.h > 0
    )


def _text_from_item(item: dict[str, Any], page: int) -> TextObject | None:
    try:
        obj = TextObject.from_pdf_dict(item, page)
    except (TypeError, ValueError):
        return None
    if not _valid_rect(obj.rect):
        return None
    runs = [TextRun(run.text, fonts.normalize(run.font)) for run in obj.runs if str(run.text)]
    if not runs:
        return None
    obj.runs = runs
    obj.color = palette.normalize_text(obj.color)
    obj.size_px = min(max(int(obj.size_px), 6), 200)
    obj.line_height = min(max(float(obj.line_height), 0.8), 6.0)
    if not obj.id:
        obj.id = f"t-import-{page}"
    return obj


def _highlight_from_item(item: dict[str, Any], page: int) -> HighlightObject | None:
    try:
        obj = HighlightObject.from_pdf_dict(item, page)
    except (TypeError, ValueError):
        return None
    if not _valid_rect(obj.rect):
        return None
    obj.color = palette.normalize_highlight(obj.color)
    if not obj.id:
        obj.id = f"h-import-{page}"
    return obj


def page_objects(page: dict[str, Any], page_index: int = 0) -> list[TextObject | HighlightObject]:
    """把一页里的 items 还原成模型对象；坏条目跳过，不拖累整页。"""
    result: list[TextObject | HighlightObject] = []
    for item in page.get("items", []):
        kind = item.get("k")
        if kind == "text":
            obj = _text_from_item(item, page_index)
        elif kind == "hl":
            obj = _highlight_from_item(item, page_index)
        else:
            obj = None
        if obj is not None:
            result.append(obj)
    return result
