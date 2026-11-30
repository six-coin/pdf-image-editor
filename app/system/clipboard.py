"""从剪贴板取图。

用 ctypes 直接调 Win32，不引入 Pillow：
- 复制的如果是图片文件（资源管理器里的 CF_HDROP），读文件并转成 PNG；
- 浏览器复制的图通常以 "PNG" / "JFIF" 格式放进去，直接透传；
- 截图工具放的是 CF_DIB / CF_DIBV5，手工解析成 RGB 采样交给 PyMuPDF 编码。

只支持 24/32 位、无压缩或位域的 DIB。其他格式返回 None，由上层提示"剪贴板里没有图像"。
"""

from __future__ import annotations

import ctypes
import logging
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
_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = wintypes.HANDLE
_user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterClipboardFormatW.restype = wintypes.UINT
_shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
_shell32.DragQueryFileW.restype = wintypes.UINT

_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t

CF_DIB = 8
CF_DIBV5 = 17
CF_HDROP = 15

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
    if compression == _BI_BITFIELDS:
        offset += 12  # 三个颜色掩码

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
        # 扩展切片批量重排，比逐像素快两个数量级
        rgb = bytearray(width * 3)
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
