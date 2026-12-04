"""PDF Image Editor 主程序入口。

由 ``main.bat`` 用虚拟环境里的 ``pythonw.exe`` 执行本文件。``.bat`` 是唯一合法
的启动方式：直接双击本文件、或用命令行 ``python app/entries/main.pyw``，用哪个
解释器是不确定的，不保证装上依赖。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from app.system.appid import claim

claim("main")


def _run() -> None:
    from app import bootstrap
    from app.ui.web.app import main

    bootstrap.guard(lambda: main(sys.argv[1:]), "main")


if __name__ == "__main__":
    _run()
