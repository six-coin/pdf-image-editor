"""字体表。

文本框只支持六种字体，路径写死在这里——程序是 Windows 专用，系统字体一定在。
``pymupdf.Font`` 解析一份 .ttc 要几十毫秒、占几十兆内存，所以按需加载并缓存：
不打开文本框就一份都不加载。

字体文件缺失时退回 Helvetica：画不出汉字，但不会让保存整页失败。

**缺字必须自己找字体，不能留给 MuPDF。** 微软雅黑没有 ₀₁₂₃₄₅₆₇₈₉ 这类下标
（U+2080–U+2089）、宋体连 ⁰⁴⁶⁹ 都没有；这些字一旦交给 ``TextWriter``，MuPDF
会静默换成它自带的 Noto Serif——屏幕上是雅黑，落盘后变成一个衬线的下标 2，
而且只在别的阅读器里才看得出来。``resolve()`` 按下面的回退链逐字挑字体，
排版（宽度）与落盘（字形）用的是同一套结果，前端也从 ``stack()`` 拿同一套
CSS 字体栈，三边不会分叉。
"""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path
from threading import Lock

import pymupdf

# (键, CSS 里的族名, 候选文件名)。键会写进 PDF 的 /SixCoin 里，不能随便改。
FAMILIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("msyh", "Microsoft YaHei", ("msyh.ttc", "msyh.ttf")),
    ("simsun", "SimSun", ("simsun.ttc", "simsun.ttf")),
    ("simfang", "FangSong", ("simfang.ttf",)),
    ("simkai", "KaiTi", ("simkai.ttf",)),
    ("simhei", "SimHei", ("simhei.ttf",)),
    ("times", "Times New Roman", ("times.ttf",)),
)

DEFAULT_FAMILY = "msyh"

# 缺字回退链：主字体没有字形时按顺序换用这些系统字体。
# 黑体类（雅黑、黑体）配无衬线的 Segoe UI，宋体/楷体/仿宋配衬线的 Times New Roman
# ——下标数字混在正文里，衬线与否一眼就能看出来。只列 Windows 自带字体，
# 文件不存在就跳过这一条；整条链都没有字形时仍用主字体（交给 MuPDF 兜底）。
# (文件名, CSS 里的族名)
_SANS_CHAIN: tuple[tuple[str, str], ...] = (
    ("segoeui.ttf", "Segoe UI"),
    ("seguisym.ttf", "Segoe UI Symbol"),
    ("calibri.ttf", "Calibri"),
)
_SERIF_CHAIN: tuple[tuple[str, str], ...] = (
    ("times.ttf", "Times New Roman"),
    ("seguisym.ttf", "Segoe UI Symbol"),
    ("calibri.ttf", "Calibri"),
)

FALLBACKS: dict[str, tuple[tuple[str, str], ...]] = {
    "msyh": _SANS_CHAIN,
    "simhei": _SANS_CHAIN,
    "simsun": _SERIF_CHAIN,
    "simkai": _SERIF_CHAIN,
    "simfang": _SERIF_CHAIN,
    "times": _SERIF_CHAIN,
}

# 通用族名只用来兜最后一下：所有候选都没有时才轮到浏览器/阅读器的默认字体。
_GENERIC = {"simsun": "serif", "simkai": "serif", "simfang": "serif", "times": "serif"}

_FALLBACK = "helv"
_cache: dict[str, pymupdf.Font] = {}
_fallback_cache: dict[str, tuple[pymupdf.Font, ...]] = {}
# (字体键, 码位) → 实际用来画这个字的字体。排版时每个字符都要问一次，必须缓存。
_choice_cache: dict[tuple[str, int], pymupdf.Font] = {}
_lock = Lock()


def families() -> tuple[str, ...]:
    return tuple(key for key, _name, _files in FAMILIES)


def css_name(key: str) -> str:
    for name, family, _files in FAMILIES:
        if name == key:
            return family
    return FAMILIES[0][1]


def font_dir() -> Path:
    """系统字体目录。测试可以用 ``SIXCOIN_FONT_DIR`` 指到别处。"""
    override = os.environ.get("SIXCOIN_FONT_DIR")
    if override:
        return Path(override)
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    return Path(windir) / "Fonts"


def font_path(key: str) -> Path | None:
    for name, _css, files in FAMILIES:
        if name != key:
            continue
        for filename in files:
            candidate = font_dir() / filename
            if candidate.is_file():
                return candidate
    return None


def font(key: str) -> pymupdf.Font:
    """取一份（缓存的）字体对象。未知的键按默认字体处理。"""
    name = key if key in families() else DEFAULT_FAMILY
    with _lock:
        cached = _cache.get(name)
        if cached is not None:
            return cached
        path = font_path(name)
        try:
            loaded = pymupdf.Font(fontfile=str(path)) if path else pymupdf.Font(_FALLBACK)
        except Exception:
            # 字体文件损坏或格式不认识：退回内置字体，至少不中断保存。
            loaded = pymupdf.Font(_FALLBACK)
        _cache[name] = loaded
        return loaded


def normalize(key: object) -> str:
    text = str(key).strip() if key is not None else ""
    return text if text in families() else DEFAULT_FAMILY


def _load(filename: str) -> pymupdf.Font | None:
    """按文件名加载一份系统字体。不存在或读不出来就返回 None，让链继续往下走。"""
    path = font_dir() / filename
    if not path.is_file():
        return None
    try:
        return pymupdf.Font(fontfile=str(path))
    except Exception:
        return None


def fallback_fonts(key: str) -> tuple[pymupdf.Font, ...]:
    """这个字体缺字时依次试用的字体（已剔除机器上不存在的）。"""
    name = normalize(key)
    with _lock:
        cached = _fallback_cache.get(name)
        if cached is not None:
            return cached
        loaded = tuple(
            item
            for item in (_load(filename) for filename, _css in FALLBACKS.get(name, ()))
            if item is not None
        )
        _fallback_cache[name] = loaded
        return loaded


def stack(key: str) -> str:
    """CSS 的 ``font-family`` 栈：主字体 + 同一条回退链。

    屏幕上的文本框与落盘的 PDF 必须用同一套字形，否则「工具里看着没问题、
    到浏览器里下标变成衬线体」——前端拿这个串，不再自己拼字体名。
    """
    name = normalize(key)
    names = [f'"{css_name(name)}"']
    for filename, css in FALLBACKS.get(name, ()):
        if f'"{css}"' not in names and (font_dir() / filename).is_file():
            names.append(f'"{css}"')
    # 通用族名不能加引号：加了就成了一个叫 "sans-serif" 的字体名，永远匹配不上。
    names.append(_GENERIC.get(name, "sans-serif"))
    return ", ".join(names)


def _is_blank(char: str) -> bool:
    """空白与控制/格式字符（零宽空格、BOM、软连字符……）。

    它们不参与字形判断：始终跟着主字体走。换到回退字体上不但多嵌一份字体，
    零宽字符还可能带上一个不是零宽的 advance，把整行推歪。
    """
    return char in "\n\r\t " or unicodedata.category(char) in ("Cc", "Cf")


def _pick(key: str, char: str) -> pymupdf.Font:
    """这个字该用哪份字体画：主字体有字形就用它，否则沿回退链往下找。"""
    name = normalize(key)
    return _choose(name, font(name), char)


def _choose(name: str, base: pymupdf.Font, char: str) -> pymupdf.Font:
    if _is_blank(char):
        return base
    cache_key = (name, ord(char))
    cached = _choice_cache.get(cache_key)
    if cached is not None:
        return cached
    chosen = base
    if not base.has_glyph(ord(char)):
        for candidate in fallback_fonts(name):
            if candidate.has_glyph(ord(char)):
                chosen = candidate
                break
    _choice_cache[cache_key] = chosen
    return chosen


def resolve(text: str, key: str) -> list[tuple[str, pymupdf.Font]]:
    """把一段文字按「实际用哪份字体画」切成若干块，相邻同字体的合并。

    排版和落盘都走这一条：宽度按切出来的块量，字形也按它画，两边的断行点
    和字符位置因此一致。排版时每个字都会问一次，所以主字体与选择结果都提到
    循环外面。
    """
    name = normalize(key)
    base = font(name)
    choices = _choice_cache
    chunks: list[tuple[list[str], pymupdf.Font]] = []
    for char in str(text):
        cached = None if _is_blank(char) else choices.get((name, ord(char)))
        picked = cached if cached is not None else _choose(name, base, char)
        if chunks and chunks[-1][1] is picked:
            chunks[-1][0].append(char)
        else:
            chunks.append(([char], picked))
    return [("".join(chars), picked) for chars, picked in chunks]


def text_length(text: str, key: str, size_pt: float) -> float:
    """这段文字排出来多宽（pt）。主字体缺字时按回退字体的 advance 算。"""
    return sum(picked.text_length(chunk, size_pt) for chunk, picked in resolve(text, key))


def missing_chars(text: str, key: str) -> list[str]:
    """这段文字里**所有**可用字体都画不出来的字（去重，保持出现顺序）。"""
    found: list[str] = []
    for char in str(text):
        if _is_blank(char) or char in found:
            continue
        if not _pick(key, char).has_glyph(ord(char)):
            found.append(char)
    return found


def missing_glyphs(text: str, key: str) -> bool:
    """这段文字有没有哪个字连回退链都画不出来。缺字时 MuPDF 会静默换成别的字体。"""
    return bool(missing_chars(text, key))


def retarget_runs(runs: list[tuple[str, str]], key: str) -> list[tuple[str, str]]:
    """把文字段换成目标字体，但只换目标字体真正有字形的字符。

    例如全选一段「中文 abc」并选 Times New Roman：``abc`` 换成 Times，
    汉字保留原来的字体。没有字形却硬换，MuPDF 保存时会静默换成别的字体，
    屏幕上的字形和落盘结果就对不上了。
    """
    target_key = normalize(key)
    target = font(target_key)
    result: list[tuple[str, str]] = []
    for text, current in runs:
        current_key = normalize(current)
        buffer: list[str] = []
        buffer_font = current_key
        for char in str(text):
            # 空白不参与字形判断：字体里都有空格，换过去不影响观感。
            use = target_key if char in "\n\r\t " or target.has_glyph(ord(char)) else current_key
            if buffer and buffer_font != use:
                result.append(("".join(buffer), buffer_font))
                buffer = []
            buffer_font = use
            buffer.append(char)
        if buffer:
            result.append(("".join(buffer), buffer_font))

    merged: list[tuple[str, str]] = []
    for text, family in result:
        if merged and merged[-1][1] == family:
            merged[-1] = (merged[-1][0] + text, family)
        else:
            merged.append((text, family))
    return merged
