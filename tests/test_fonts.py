"""换字体与缺字回退。

两件事：换字体只换目标字体真正有字形的字符；主字体没有的字形（下标数字、
生僻符号）必须由我们指定的回退字体来画，不能留给 MuPDF 自己挑。
"""

from __future__ import annotations

import pytest

from app.core import fonts


class _FakeFont:
    def __init__(self, chars: str, width: float = 10.0) -> None:
        self._chars = set(chars)
        self._width = width

    def has_glyph(self, code: int) -> bool:
        return chr(code) in self._chars

    def text_length(self, text: str, size_pt: float) -> float:
        return self._width * len(text) * size_pt / 10


@pytest.fixture
def fake_pair(monkeypatch):
    """主字体只有 abc，回退字体只有下标数字。缓存也一起清掉，免得上一条用例的
    选择结果漏到这一条（``_choice_cache`` 是进程级的）。"""
    base = _FakeFont("abc ", width=10.0)
    fallback = _FakeFont("\u2080\u2081\u2082", width=4.0)
    monkeypatch.setattr(fonts, "font", lambda _key: base)
    monkeypatch.setattr(fonts, "fallback_fonts", lambda _key: (fallback,))
    monkeypatch.setattr(fonts, "_choice_cache", {})
    return base, fallback


def test_resolve_splits_on_missing_glyphs(fake_pair):
    base, fallback = fake_pair
    chunks = fonts.resolve("ab\u2082c", "msyh")
    assert [(text, face) for text, face in chunks] == [
        ("ab", base),
        ("\u2082", fallback),
        ("c", base),
    ]


def test_resolve_merges_neighbouring_same_face(fake_pair):
    _base, fallback = fake_pair
    chunks = fonts.resolve("\u2080\u2081\u2082", "msyh")
    assert len(chunks) == 1
    assert chunks[0][1] is fallback


def test_text_length_uses_the_fallback_advance(fake_pair):
    # 10pt 字号：主字体每个字 10pt，回退字体每个字 4pt。
    assert fonts.text_length("ab\u2082", "msyh", 10.0) == pytest.approx(24.0)


def test_missing_chars_only_reports_gaps_no_font_can_fill(fake_pair):
    assert fonts.missing_chars("ab\u2082", "msyh") == []
    assert fonts.missing_chars("a\u2083", "msyh") == ["\u2083"]
    assert fonts.missing_glyphs("a\u2083", "msyh") is True


def test_stack_lists_the_fallback_families():
    stack = fonts.stack("msyh")
    assert stack.startswith('"Microsoft YaHei"')
    assert stack.endswith("sans-serif")
    # 回退族名只出现一次：times 的主字体名和回退链第一条是同名的。
    assert fonts.stack("times").count('"Times New Roman"') == 1


def test_retarget_keeps_characters_without_glyphs(monkeypatch):
    monkeypatch.setattr(fonts, "font", lambda _key: _FakeFont("abc "))
    assert fonts.retarget_runs([("中文 abc", "simsun")], "times") == [
        ("中文", "simsun"),
        (" abc", "times"),
    ]


def test_retarget_keeps_whole_run_when_nothing_is_supported(monkeypatch):
    monkeypatch.setattr(fonts, "font", lambda _key: _FakeFont(""))
    assert fonts.retarget_runs([("中文", "simsun")], "times") == [("中文", "simsun")]


def test_retarget_merges_adjacent_same_font_segments(monkeypatch):
    monkeypatch.setattr(fonts, "font", lambda _key: _FakeFont("ab"))
    assert fonts.retarget_runs([("a", "simsun"), ("b", "simsun")], "times") == [("ab", "times")]


def test_invisible_characters_never_switch_face(monkeypatch):
    """零宽空格这类格式字符不参与字形判断：它不该把回退字体拖进来。"""
    base = _FakeFont("abc ")
    fallback = _FakeFont("\u200b\u2082")
    monkeypatch.setattr(fonts, "font", lambda _key: base)
    monkeypatch.setattr(fonts, "fallback_fonts", lambda _key: (fallback,))
    monkeypatch.setattr(fonts, "_choice_cache", {})

    assert [face for _text, face in fonts.resolve("a\u200bb", "msyh")] == [base]
    assert fonts.missing_chars("a\u200bb", "msyh") == []
