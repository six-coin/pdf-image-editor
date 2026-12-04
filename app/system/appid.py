"""给本进程一个唯一的任务栏身份（AppUserModelID）。

Windows 按 AppUserModelID 分组任务栏按钮，而项目 ``.venv`` 里的 ``pythonw.exe``
只是一个 256 KB 的 venv 重定向器——五个项目里那份文件逐字节相同，真正跑界面的
是同一个 ``D:\\Program Files\\Python311\\pythonw.exe``。于是 Windows 派生出的隐式
身份也相同，五个程序的窗口会并成一个任务栏按钮。

入口在创建任何窗口之前调用 :func:`claim`，把身份换成「项目.入口.进程号」：
进程号让任意两个实例各占一个按钮，因此 ``pdf-image-editor`` 双开也不会合并。
**必须在第一个窗口（含 MessageBox）之前调用，一个进程只调用一次**；之后再改
无效。

代价：带进程号的身份无法「固定到任务栏」——固定下来的是某一次的进程号，下次
启动对不上。本项目不需要固定，所以选这个最省事的做法。
"""

from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

#: AUMID 前缀。项目名与 ``reference.md`` 5.1 的项目名一致，入口名与 ``.pyw`` 同名。
APP = "SixCoin.PdfImageEditor"

_setter = None


def _setter_function():
    """取一次 ``SetCurrentProcessExplicitAppUserModelID``，之后复用。"""
    global _setter
    if _setter is None:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        function = shell32.SetCurrentProcessExplicitAppUserModelID
        function.argtypes = (wintypes.LPCWSTR,)
        function.restype = ctypes.c_long  # HRESULT
        _setter = function
    return _setter


def claim(entry: str) -> str:
    """把本进程的任务栏身份设成 ``<APP>.<entry>.<pid>``，返回这个值。

    失败只可能是系统太旧或接口被裁剪：这时什么也不做，程序照常启动，最坏结果
    是任务栏回到「所有 Python 程序并成一个按钮」的老样子。
    """
    aumid = f"{APP}.{entry}.{os.getpid()}"
    if sys.platform != "win32":
        return aumid
    try:
        _setter_function()(aumid)
    except (AttributeError, OSError):
        pass
    return aumid
