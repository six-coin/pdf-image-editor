"""资源管理器右键菜单的注册与注销。

只写 ``HKCU``，不需要管理员权限，也不碰别人写的动词。两项都挂在
``.pdf`` 的 ``SystemFileAssociations`` 下：

- 打开：``"<pythonw>" "<app\\entries\\main.pyw>" "%1"``
- 预处理：``"<pythonw>" "<app\\entries\\main.pyw>" --preprocess "%1"``

注销就是把对应的动词键删掉。注册状态以注册表为准，不另存一份设置：用户在外面
删掉菜单项后，设置页应当立刻显示「未注册」。
"""

from __future__ import annotations

import logging
import winreg

from app import bootstrap, i18n, paths

logger = logging.getLogger(__name__)

_SHELL_KEY = r"Software\Classes\SystemFileAssociations\.pdf\shell"
#: kind -> (动词键名, 菜单文案的 i18n 键)
_VERBS = {
    "open": ("PdfImageEditor.Open", "menu.open_with"),
    "preprocess": ("PdfImageEditor.Preprocess", "menu.preprocess"),
}
_MULTI_SELECT = "Single"


def _verb_key(kind: str) -> str:
    try:
        verb, _label = _VERBS[kind]
    except KeyError as exc:
        raise ValueError(f"unknown shell menu kind: {kind}") from exc
    return f"{_SHELL_KEY}\\{verb}"


def _command(kind: str) -> str:
    """命令行。``%1`` 由资源管理器换成被右键的文件路径。"""
    pythonw = bootstrap.pythonw()
    entry = paths.MAIN_ENTRY
    tail = '--preprocess "%1"' if kind == "preprocess" else '"%1"'
    return f'"{pythonw}" "{entry}" {tail}'


def is_registered(kind: str) -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _verb_key(kind)):
            return True
    except OSError:
        return False


def status() -> dict[str, bool]:
    return {kind: is_registered(kind) for kind in _VERBS}


def register(kind: str) -> None:
    """写入（或更新）一个动词。重复调用是安全的。"""
    key = _verb_key(kind)
    label = i18n.t(_VERBS[kind][1])
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE
    ) as verb:
        winreg.SetValueEx(verb, "", 0, winreg.REG_SZ, label)
        winreg.SetValueEx(verb, "Icon", 0, winreg.REG_SZ, f'"{bootstrap.pythonw()}",0')
        winreg.SetValueEx(verb, "MultiSelectModel", 0, winreg.REG_SZ, _MULTI_SELECT)
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, f"{key}\\command", 0, winreg.KEY_WRITE
    ) as command:
        winreg.SetValueEx(command, "", 0, winreg.REG_SZ, _command(kind))
    logger.info("已注册右键菜单：%s", label)


def unregister(kind: str) -> None:
    """删掉一个动词。本来就不存在时什么也不做。"""
    key = _verb_key(kind)
    for path in (f"{key}\\command", key):
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
        except FileNotFoundError:
            pass
        except OSError as error:
            # 键被占用（资源管理器正读着）时不要假装成功，交给上层提示。
            logger.warning("注销右键菜单失败 %s：%s", path, error)
            raise
    logger.info("已注销右键菜单：%s", key)


def refresh_labels() -> None:
    """语言变了：已经注册的菜单项换成新文案，没注册的不动。"""
    for kind in _VERBS:
        if is_registered(kind):
            try:
                register(kind)
            except OSError as error:
                logger.warning("更新右键菜单文案失败 %s：%s", kind, error)
