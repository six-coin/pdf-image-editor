"""从剪贴板取图，也把图片按原始像素写进剪贴板。

用 ctypes 直接调 Win32，不引入 Pillow：
- 复制的如果是图片文件（资源管理器里的 CF_HDROP），读文件并转成 PNG；
- 浏览器复制的图通常以 "PNG" / "JFIF" 格式放进去，直接透传；
- 截图工具放的是 CF_DIB / CF_DIBV5，手工解析成 RGB 采样交给 PyMuPDF 编码。

写剪贴板只放未压缩的 DIB（``CF_DIB``，带透明通道时再加 ``CF_DIBV5``）：
不经过 PNG/JPEG 编码，颜色通道逐字节来自原图，粘到别的程序里就是同一份像素。

只支持 24/32 位、无压缩或位域的 DIB。其他格式返回 None，由上层提示"剪贴板里没有图像"。
"""

from __future__ import annotations

import ctypes
import logging
import struct
from ctypes import wintypes
from pathlib import Path

import pymupdf

logger = logging.getLogger(__name__)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_shell32 = ctypes.WinDLL("shell32", use_last_error=True)

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL
_user32.CloseClipboard.restype = wintypes.BOOL
_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
_user32.SetClipboardData.restype = wintypes.HANDLE
_user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterClipboardFormatW.restype = wintypes.UINT
_shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
_shell32.DragQueryFileW.restype = wintypes.UINT

_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t

CF_DIB = 8
CF_DIBV5 = 17
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
BI_RGB = 0
BI_BITFIELDS = 3
LCS_SRGB = 0x73524742  # 'sRGB'

#: 能被 PyMuPDF 读进来的图片后缀。资源管理器复制文件时只给路径，得自己去读。
_IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".jfif",
    ".bmp",
    ".gif",
    ".tif",
    ".tiff",
    ".jpx",
    ".j2k",
    ".pnm",
    ".pgm",
    ".ppm",
    ".webp",
}

_BI_RGB = 0
_BI_BITFIELDS = 3


def _format(name: str) -> int:
    return int(_user32.RegisterClipboardFormatW(name))


def _read(fmt: int) -> bytes | None:
    handle = _user32.GetClipboardData(fmt)
    if not handle:
        return None
    pointer = _kernel32.GlobalLock(handle)
    if not pointer:
        return None
    try:
        size = int(_kernel32.GlobalSize(handle))
        if size <= 0:
            return None
        return ctypes.string_at(pointer, size)
    finally:
        _kernel32.GlobalUnlock(handle)


def read_image() -> bytes | None:
    """返回 PNG 或 JPEG 字节；剪贴板里没有可用图像时返回 None。

    优先读「复制的文件」：资源管理器复制一张图片时，剪贴板里既有文件路径，也有
    一张缩略图位图；要的是原图，不是缩略图。没有文件时才看位图。
    """
    if not _user32.OpenClipboard(None):
        return None
    try:
        files = _clipboard_files()
        if files:
            # 剪贴板里是文件：只认图片文件，读原图。非图片文件不要再退回
            # 资源管理器顺手放进去的图标位图，那会把一个图标贴进文档。
            for path in files:
                if path.suffix.lower() not in _IMAGE_SUFFIXES:
                    continue
                png = _file_to_png(path)
                if png:
                    return png
            return None
        for name in ("PNG", "JFIF"):
            data = _read(_format(name))
            if data:
                return data
        for fmt in (CF_DIBV5, CF_DIB):
            data = _read(fmt)
            if not data:
                continue
            png = _dib_to_png(data)
            if png:
                return png
        return None
    finally:
        _user32.CloseClipboard()


def _clipboard_files() -> list[Path]:
    """剪贴板里的文件路径（CF_HDROP）。没有文件时返回空列表。"""
    handle = _user32.GetClipboardData(CF_HDROP)
    if not handle:
        return []
    count = int(_shell32.DragQueryFileW(handle, 0xFFFFFFFF, None, 0))
    paths: list[Path] = []
    for index in range(min(count, 32)):  # 粘图只认第一张，不必枚举一整批
        length = int(_shell32.DragQueryFileW(handle, index, None, 0))
        if length <= 0:
            continue
        buffer = ctypes.create_unicode_buffer(length + 1)
        _shell32.DragQueryFileW(handle, index, buffer, length + 1)
        if buffer.value:
            paths.append(Path(buffer.value))
    return paths


def _file_to_png(path: Path) -> bytes | None:
    """把图片文件转成 PNG 字节。格式不认识或文件坏了时返回 None。"""
    try:
        pix = pymupdf.Pixmap(str(path))
        # CMYK 之类的色彩空间转成 RGB；带 alpha 的保持原样，别把透明区压成黑色。
        if not pix.alpha and (pix.colorspace is None or pix.colorspace.n not in (1, 3)):
            pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
        return pix.tobytes("png")
    except Exception:
        logger.exception("剪贴板图片文件转 PNG 失败 %s", path)
        return None


def _dib_to_png(data: bytes) -> bytes | None:
    if len(data) < 40:
        return None

    header_size = int.from_bytes(data[0:4], "little")
    width = int.from_bytes(data[4:8], "little", signed=True)
    height = int.from_bytes(data[8:12], "little", signed=True)
    planes = int.from_bytes(data[12:14], "little")
    bits = int.from_bytes(data[14:16], "little")
    compression = int.from_bytes(data[16:20], "little")

    if planes != 1 or bits not in (24, 32) or compression not in (_BI_RGB, _BI_BITFIELDS):
        logger.warning("剪贴板位图不支持：%sbpp / compression %s", bits, compression)
        return None

    top_down = height < 0
    rows = abs(height)
    if width <= 0 or rows <= 0 or width > 20000 or rows > 20000:
        return None

    offset = header_size
    # 只有 40 字节的 BITMAPINFOHEADER 把三个颜色掩码放在头部后面；V4/V5
    # 头部（108/124 字节）的掩码本来就长在头部里面，像素紧跟头部开始。
    if compression == _BI_BITFIELDS and header_size == 40:
        offset += 12

    stride = ((width * bits + 31) // 32) * 4
    if len(data) < offset + stride * rows:
        return None

    pixel_bytes = bits // 8
    row_bytes = width * pixel_bytes
    buffer = bytearray(width * rows * 3)

    for y in range(rows):
        source_row = y if top_down else rows - 1 - y
        start = offset + source_row * stride
        row = data[start : start + row_bytes]
        # 扩展切片批量重排，比逐像素快两个数量级。32 位每像素 4 字节
        # （BGRA），取色通道的步长是 4；24 位每像素 3 字节（BGR），步长是 3。
        rgb = bytearray(width * 3)
        if bits == 32:
            rgb[0::3] = row[2::4]
            rgb[1::3] = row[1::4]
            rgb[2::3] = row[0::4]
        else:
            rgb[0::3] = row[2::3]
            rgb[1::3] = row[1::3]
            rgb[2::3] = row[0::3]
        target = y * width * 3
        buffer[target : target + width * 3] = rgb

    try:
        pix = pymupdf.Pixmap(pymupdf.csRGB, width, rows, bytes(buffer), False)
        return pix.tobytes("png")
    except Exception:
        logger.exception("剪贴板位图编码失败")
        return None


# ---- 写入剪贴板：未压缩的原始像素 ----


def _pixels_from_pixmap(pix: pymupdf.Pixmap) -> tuple[int, int, bool, bytes]:
    """把任意受支持的 Pixmap 整理成自上而下、逐像素 RGB 或 RGBA 的字节。

    不借 PyMuPDF 的整图转换处理灰度/灰度+透明：它对带 alpha 的灰度图转换会
    丢掉灰度值（实测变成全取 alpha）。这里按分量手工展开，颜色逐字节保真。
    """
    width, height = pix.width, pix.height
    if width <= 0 or height <= 0:
        raise ValueError("empty image")
    components = pix.n
    alpha = bool(pix.alpha)
    samples = pix.samples
    stride = pix.stride

    if alpha and components == 2:  # 灰度 + alpha
        out = bytearray(width * height * 4)
        for y in range(height):
            row = samples[y * stride : y * stride + width * 2]
            target = y * width * 4
            out[target : target + width * 4 : 4] = row[0::2]
            out[target + 1 : target + width * 4 : 4] = row[0::2]
            out[target + 2 : target + width * 4 : 4] = row[0::2]
            out[target + 3 : target + width * 4 : 4] = row[1::2]
        return width, height, True, bytes(out)

    if components == 1 and not alpha:  # 灰度
        out = bytearray(width * height * 3)
        for y in range(height):
            row = samples[y * stride : y * stride + width]
            target = y * width * 3
            out[target : target + width * 3 : 3] = row
            out[target + 1 : target + width * 3 : 3] = row
            out[target + 2 : target + width * 3 : 3] = row
        return width, height, False, bytes(out)

    if components == 3 and not alpha:  # RGB
        out = bytearray(width * height * 3)
        for y in range(height):
            start = y * stride
            out[y * width * 3 : (y + 1) * width * 3] = samples[start : start + width * 3]
        return width, height, False, bytes(out)

    if components == 4 and alpha:  # RGBA
        out = bytearray(width * height * 4)
        for y in range(height):
            start = y * stride
            out[y * width * 4 : (y + 1) * width * 4] = samples[start : start + width * 4]
        return width, height, True, bytes(out)

    # CMYK 等其它色彩空间：交给 MuPDF 转 RGB，再按 RGB 处理。
    converted = pymupdf.Pixmap(pymupdf.csRGB, pix)
    if converted.alpha != alpha or converted.n not in (3, 4):
        raise ValueError("unsupported colorspace")
    return _pixels_from_pixmap(converted)


def _dib_body(width: int, height: int, alpha: bool, pixels: bytes) -> tuple[int, bytes]:
    """DIB 像素区：自下而上、BGR(A)、每行 4 字节对齐。返回 (stride, body)。"""
    channels = 4 if alpha else 3
    bpp = channels * 8
    stride = ((width * bpp + 31) // 32) * 4
    row_bytes = width * channels
    body = bytearray(stride * height)
    for y in range(height):
        source = pixels[y * row_bytes : (y + 1) * row_bytes]
        target = (height - 1 - y) * stride
        if alpha:
            body[target : target + row_bytes : 4] = source[2::4]
            body[target + 1 : target + row_bytes : 4] = source[1::4]
            body[target + 2 : target + row_bytes : 4] = source[0::4]
            body[target + 3 : target + row_bytes : 4] = source[3::4]
        else:
            body[target : target + row_bytes : 3] = source[2::3]
            body[target + 1 : target + row_bytes : 3] = source[1::3]
            body[target + 2 : target + row_bytes : 3] = source[0::3]
    return stride, bytes(body)


def _encode_dib_formats(data: bytes) -> tuple[bytes, bytes | None]:
    """把图片字节编码成剪贴板用的 ``(CF_DIB, CF_DIBV5 或 None)``。

    不透明图用 24 位 ``BI_RGB``；带 alpha 的图用 32 位，同时给一份
    ``CF_DIBV5``（带 alpha 掩码）和一份 32 位 ``CF_DIB``（兼容只认旧格式的程序）。
    """
    pix = pymupdf.Pixmap(data)
    width, height, alpha, pixels = _pixels_from_pixmap(pix)
    stride, body = _dib_body(width, height, alpha, pixels)
    bpp = 32 if alpha else 24
    header = bytearray(40)
    struct.pack_into(
        "<IiiHHIIiiII",
        header,
        0,
        40,
        width,
        height,
        1,
        bpp,
        BI_RGB,
        len(body),
        0,
        0,
        0,
        0,
    )
    cf_dib = bytes(header) + body
    if not alpha:
        return cf_dib, None

    v5 = bytearray(124)
    struct.pack_into(
        "<IiiHHIIiiII",
        v5,
        0,
        124,
        width,
        height,
        1,
        32,
        BI_BITFIELDS,
        len(body),
        0,
        0,
        0,
        0,
    )
    struct.pack_into(
        "<IIIII",
        v5,
        40,
        0x00FF0000,  # 红掩码
        0x0000FF00,  # 绿掩码
        0x000000FF,  # 蓝掩码
        0xFF000000,  # alpha 掩码
        LCS_SRGB,
    )
    return cf_dib, bytes(v5) + body


def _set_clipboard_formats(entries: list[tuple[int, bytes]]) -> bool:
    if not entries:
        return False
    if not _user32.OpenClipboard(None):
        return False
    try:
        if not _user32.EmptyClipboard():
            return False
        for fmt, data in entries:
            handle = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
            if not handle:
                return False
            pointer = _kernel32.GlobalLock(handle)
            if not pointer:
                _kernel32.GlobalFree(handle)
                return False
            try:
                ctypes.memmove(pointer, data, len(data))
            finally:
                _kernel32.GlobalUnlock(handle)
            if not _user32.SetClipboardData(fmt, handle):
                _kernel32.GlobalFree(handle)
                return False
        return True
    finally:
        _user32.CloseClipboard()


def write_image(data: bytes) -> bool:
    """把图片按原始分辨率的未压缩像素放进剪贴板。失败返回 False。"""
    try:
        cf_dib, cf_dibv5 = _encode_dib_formats(data)
    except Exception:
        logger.exception("图片编码为剪贴板位图失败")
        return False
    entries = [(CF_DIB, cf_dib)]
    if cf_dibv5 is not None:
        entries.append((CF_DIBV5, cf_dibv5))
    return _set_clipboard_formats(entries)
