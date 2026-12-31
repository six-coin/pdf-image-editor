"""系统层：剪贴板 DIB 解析、预处理。"""

from __future__ import annotations

import pymupdf
import pytest

from app.system import preprocess
from app.system.clipboard import _dib_to_png, _file_to_png


def _dib(rows_bgr: list[bytes], width: int) -> bytes:
    """拼一个 24 位 BITMAPINFOHEADER + 像素数据。rows_bgr 按 DIB 顺序（自下而上）。"""
    stride = ((width * 24 + 31) // 32) * 4
    header = bytearray(40)
    header[0:4] = (40).to_bytes(4, "little")
    header[4:8] = width.to_bytes(4, "little", signed=True)
    header[8:12] = len(rows_bgr).to_bytes(4, "little", signed=True)
    header[12:14] = (1).to_bytes(2, "little")
    header[14:16] = (24).to_bytes(2, "little")
    body = b"".join(row + b"\x00" * (stride - len(row)) for row in rows_bgr)
    return bytes(header) + body


def test_dib_is_flipped_to_top_down():
    # DIB 自下而上存：文件里第一行是视觉上的最下面一行
    bottom_blue = bytes((255, 0, 0)) * 2  # BGR = 蓝
    top_red = bytes((0, 0, 255)) * 2  # BGR = 红
    png = _dib_to_png(_dib([bottom_blue, top_red], 2))
    assert png is not None

    pix = pymupdf.Pixmap(png)
    assert (pix.width, pix.height) == (2, 2)
    assert pix.pixel(0, 0) == (255, 0, 0)
    assert pix.pixel(0, 1) == (0, 0, 255)


def test_dib_rejects_unsupported_depth():
    data = bytearray(_dib([b"\x00" * 6], 2))
    data[14:16] = (8).to_bytes(2, "little")
    assert _dib_to_png(bytes(data)) is None


def test_dib_rejects_truncated_data():
    assert _dib_to_png(b"\x00" * 10) is None


def test_image_file_is_converted_to_png(tmp_path):
    """剪贴板里是文件时，插进去的必须是 PNG 原图，不是缩略图。"""
    source = tmp_path / "photo.jpg"
    pix = pymupdf.Pixmap(pymupdf.csRGB, 4, 3, bytes((10, 20, 30)) * 12, False)
    pix.save(str(source))

    png = _file_to_png(source)

    assert png is not None
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    out = pymupdf.Pixmap(png)
    assert (out.width, out.height) == (4, 3)


def test_image_file_conversion_returns_none_for_garbage(tmp_path):
    source = tmp_path / "broken.png"
    source.write_bytes(b"not an image")
    assert _file_to_png(source) is None


def test_preprocess_whitens_bright_pixels(tmp_path):
    src = tmp_path / "in.pdf"
    dst = tmp_path / "out.pdf"

    samples = bytes([100, 250, 100, 250])  # 2×2 灰度
    pix = pymupdf.Pixmap(pymupdf.csGRAY, 2, 2, samples, False)
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=200)
    page.insert_text((20, 20), "keep me", fontsize=10)
    page.insert_image(pymupdf.Rect(50, 50, 150, 150), pixmap=pix)
    doc.save(str(src))
    doc.close()

    steps: list[tuple[int, int]] = []
    count = preprocess.process(src, dst, threshold=200, progress=lambda d, t: steps.append((d, t)))

    assert count == 1
    assert steps == [(1, 1)]

    out = pymupdf.open(dst)
    info = out[0].get_image_info(xrefs=True)[0]
    gray = pymupdf.Pixmap(out, info["xref"])
    assert gray.n == 1
    assert set(gray.samples) == {100, 255}
    assert "keep me" in out[0].get_text()
    out.close()


def test_preprocess_missing_file_raises(tmp_path):
    from app.errors import PdfError

    with pytest.raises(PdfError):
        preprocess.process(tmp_path / "nope.pdf", tmp_path / "out.pdf")


def test_preprocess_refuses_to_overwrite_source(tmp_path):
    from app.errors import PdfError

    src = tmp_path / "same.pdf"
    doc = pymupdf.open()
    doc.new_page(width=200, height=200)
    doc.save(str(src))
    doc.close()

    with pytest.raises(PdfError):
        preprocess.process(src, src)
    # 源文件必须原样还在，没有被写成半个文件
    check = pymupdf.open(src)
    assert check.page_count == 1
    check.close()


def test_preprocess_leaves_no_temp_file(tmp_path):
    src = tmp_path / "in.pdf"
    dst = tmp_path / "out.pdf"
    doc = pymupdf.open()
    doc.new_page(width=200, height=200)
    doc.save(str(src))
    doc.close()

    preprocess.process(src, dst)
    assert dst.is_file()
    assert not list(tmp_path.glob("*.tmp-*"))


def test_shell_menu_commands_point_at_the_entry():
    from app import paths
    from app.system import shell_menu

    plain = shell_menu._command("open")
    preprocess = shell_menu._command("preprocess")

    assert str(paths.MAIN_ENTRY) in plain
    assert '"%1"' in plain and "--preprocess" not in plain
    assert "--preprocess" in preprocess


def _png(width: int, height: int, samples: bytes, alpha: bool = False) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, width, height, samples, alpha)
    return pix.tobytes("png")


def test_encode_dib_is_uncompressed_exact_pixels():
    """复制图片必须给未压缩的原始像素：24 位 BGR、自下而上、每行 4 字节对齐。"""
    from app.system.clipboard import _encode_dib_formats

    top = bytes((255, 0, 0, 0, 255, 0))  # 红、绿
    bottom = bytes((0, 0, 255, 10, 20, 30))  # 蓝、深色
    data = _png(2, 2, top + bottom)
    cf_dib, cf_dibv5 = _encode_dib_formats(data)

    assert cf_dibv5 is None
    assert cf_dib[0:4] == (40).to_bytes(4, "little")
    assert int.from_bytes(cf_dib[4:8], "little", signed=True) == 2
    assert int.from_bytes(cf_dib[8:12], "little", signed=True) == 2
    assert int.from_bytes(cf_dib[14:16], "little") == 24
    assert int.from_bytes(cf_dib[16:20], "little") == 0
    assert int.from_bytes(cf_dib[20:24], "little") == 16
    body = cf_dib[40:]
    # 第一行是视觉上的最下面一行：蓝(BGR 255,0,0)、深色(BGR 30,20,10)，再补 2 字节对齐
    assert body[0:6] == bytes((255, 0, 0, 30, 20, 10))
    assert body[6:8] == b"\x00\x00"
    assert body[8:14] == bytes((0, 0, 255, 0, 255, 0))


def test_encode_dib_keeps_alpha_and_emits_v5():
    from app.system.clipboard import _encode_dib_formats

    data = _png(1, 1, bytes((10, 20, 30, 40)), alpha=True)
    cf_dib, cf_dibv5 = _encode_dib_formats(data)

    assert int.from_bytes(cf_dib[14:16], "little") == 32
    assert cf_dib[40:] == bytes((30, 20, 10, 40))
    assert cf_dibv5 is not None
    assert int.from_bytes(cf_dibv5[0:4], "little") == 124
    assert int.from_bytes(cf_dibv5[14:16], "little") == 32
    assert int.from_bytes(cf_dibv5[16:20], "little") == 3  # BI_BITFIELDS
    assert int.from_bytes(cf_dibv5[52:56], "little") == 0xFF000000
    assert cf_dibv5[124:] == bytes((30, 20, 10, 40))


def test_encode_dib_expands_grayscale_without_alpha():
    from app.system.clipboard import _encode_dib_formats

    pix = pymupdf.Pixmap(pymupdf.csGRAY, 1, 1, b"\x80", False)
    cf_dib, cf_dibv5 = _encode_dib_formats(pix.tobytes("png"))
    assert cf_dibv5 is None
    assert int.from_bytes(cf_dib[14:16], "little") == 24
    assert cf_dib[40:44] == bytes((128, 128, 128, 0))


def test_dibv5_pixels_start_right_after_the_header():
    """32 位带 alpha 的 CF_DIBV5 掩码在 124 字节头部里，不能再往后跳 12 字节。"""
    from app.system.clipboard import _dib_to_png, _encode_dib_formats

    data = _png(2, 1, bytes((255, 0, 0, 255, 0, 0, 255, 255)), alpha=True)
    _cf_dib, cf_dibv5 = _encode_dib_formats(data)
    assert cf_dibv5 is not None
    png = _dib_to_png(cf_dibv5)
    assert png is not None
    pix = pymupdf.Pixmap(png)
    assert (pix.width, pix.height) == (2, 1)
    assert pix.pixel(0, 0)[:3] == (255, 0, 0)
    assert pix.pixel(1, 0)[:3] == (0, 0, 255)
