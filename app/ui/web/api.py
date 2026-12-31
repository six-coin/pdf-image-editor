"""js_api 对象。

前端只能通过这里的方法碰后端。约定：
- 越界或非法参数不抛异常，原样返回当前快照（网页拿到 traceback 最难排查）。
- 所有对文档状态的读写都在同一把锁里；pywebview 给每次调用单起一个线程。
- 长任务返回 task id，前端轮询 ``poll_task``。
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from typing import Any

import pymupdf
import webview

from app import i18n, paths, settings
from app import version as version_module
from app.core import fonts as font_table
from app.core import merge as merge_ops
from app.core import overlay, palette, psign, tablelines, textlayout
from app.core import split as split_ops
from app.core import trim as trim_ops
from app.core.document import PdfDocument
from app.core.geometry import MIN_SIZE, clamp_rect_to_page
from app.core.imagestore import ImageStore
from app.core.render import RenderCache
from app.core.save import save as save_to_disk
from app.core.save import sweep_backups
from app.core.undo import ImageReplaced, ObjectsChanged, StructureChanged, UndoStack
from app.core.units import parse_page_range
from app.errors import AppError, PsignError
from app.models import (
    DocumentState,
    HighlightObject,
    ImageObject,
    PageInfo,
    Rect,
    TextObject,
    TextRun,
)
from app.system import clipboard, opener, preprocess, shell_menu
from app.system import theme as theme_tool
from app.system.asset_server import AssetServer

logger = logging.getLogger(__name__)

PREVIEW_PX = 320
CANVAS_PX = 1600
_TASK_HISTORY = 20
# 文本框最窄能拖到多少。再窄就只剩一条线，字全被挤到下一行。
MIN_TEXT_WIDTH = 24.0
MM_TO_PT = 72.0 / 25.4
PX_TO_PT = 72.0 / 96.0


class EditorApi:
    def __init__(
        self,
        *,
        startup_path: str | None = None,
        startup_preprocess: bool = False,
    ) -> None:
        self._lock = RLock()
        self._store = ImageStore()
        self._doc: PdfDocument | None = None
        self._state = DocumentState(loaded=set())
        self._cache: RenderCache | None = None
        self._stack: UndoStack | None = None
        self._generation = 0
        self._rev = 0
        self._tasks: dict[str, dict[str, Any]] = {}
        self._task_seq = 0
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pdfedit")
        self._server: AssetServer | None = None
        self._window: webview.Window | None = None
        # 必须在 load_app() 之前判断：它会把默认配置写到磁盘。
        self.first_run = not paths.APP_CONFIG_PATH.exists()
        self._settings = settings.load_app()
        # 日志文件在读到设置之前就开了（默认级别），这里补上用户选的那一份。
        settings.apply_log_settings(self._settings)
        self._reference = settings.load_reference()
        self._align = settings.load_align()
        _sweep_temp()
        _sweep_backups(paths.backup_dir(), int(self._settings.get("backup_retention_days", 30)))
        self._close_confirmed = False
        self._restart_requested = False
        # 本次实例最后一次使用「打开」/导入对话框时停留的目录。只活在内存里：
        # 第一次打开仍用设置里的默认目录，之后沿用上一次的位置。
        self._last_open_dir: str | None = None
        # 右键菜单 / 命令行传进来的文件：页面就绪后自己来取一次，取完即清。
        self._startup_action: dict[str, Any] | None = (
            {"path": str(startup_path), "preprocess": bool(startup_preprocess)}
            if startup_path
            else None
        )

    # ---- 装配 ----

    def attach_server(self, server: AssetServer) -> None:
        self._server = server

    def attach_window(self, window: webview.Window) -> None:
        self._window = window

    def _retitle(self) -> None:
        """窗口标题跟着界面语言走。

        老版本 pywebview 没有 ``set_title``，改标题失败也绝不能影响语言切换
        本身，所以这里兜住一切异常。
        """
        if self._window is None:
            return
        try:
            self._window.set_title(i18n.t("app.title"))
        except Exception as error:
            logger.debug("修改窗口标题失败: %s", error)

    @property
    def settings_snapshot(self) -> dict[str, Any]:
        return dict(self._settings)

    @property
    def store(self) -> ImageStore:
        return self._store

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            if self._doc is not None:
                self._doc.close()
                self._doc = None

    # ---- 读取 ----

    def get_strings(self) -> dict[str, str]:
        return i18n.strings()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot()

    def take_startup_action(self) -> dict[str, Any] | None:
        """右键菜单 / 命令行带来的「打开」或「预处理」请求。

        只返回一次：页面刷新时不该把用户已经关掉的文档又打开一遍。
        """
        with self._lock:
            action = self._startup_action
            self._startup_action = None
            return dict(action) if action else None

    def poll_task(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(str(task_id))
            return dict(task) if task else {"state": "unknown"}

    # ---- 文档 ----

    def _open_directory(self) -> str:
        """打开对话框的起始目录：用户设过就用它，否则用数据目录下的 pdfs。"""
        raw = str(self._settings.get("open_dir", "") or "").strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1].strip()
        if raw:
            try:
                path = Path(os.path.expandvars(raw)).expanduser()
                if not path.is_absolute():
                    path = paths.DATA_DIR / path
                if path.is_file():
                    path = path.parent
                if path.is_dir():
                    return str(path)
            except (OSError, ValueError):
                pass
        try:
            return str(paths.ensure_pdfs_dir())
        except OSError:
            return ""

    def _dialog_directory(self) -> str:
        """文件对话框的起始目录：优先本次实例上次停留的目录，否则用设置里的默认值。"""
        if self._last_open_dir:
            try:
                if Path(self._last_open_dir).is_dir():
                    return self._last_open_dir
            except OSError:
                pass
        return self._open_directory()

    def _remember_open_dir(self, path: str | None) -> None:
        """记住用户这次选中的文件所在目录；取消对话框时保持原样。"""
        if not path:
            return
        try:
            parent = Path(path).parent
            if parent.is_dir():
                self._last_open_dir = str(parent)
        except OSError:
            pass

    def _browse_open(self, file_types: tuple[str, ...]) -> str | None:
        if self._window is None:
            return None
        result = self._window.create_file_dialog(
            webview.FileDialog.OPEN,
            directory=self._dialog_directory(),
            file_types=file_types,
        )
        path = _first_path(result)
        self._remember_open_dir(path)
        return path

    def browse_pdf(self) -> str | None:
        return self._browse_open(
            (
                i18n.t("dialog.filter_pdf"),
                i18n.t("dialog.filter_psign"),
                i18n.t("dialog.filter_all"),
            )
        )

    def browse_psign(self) -> str | None:
        """选一个 .psign 标记文件；起始目录与「打开」共用本次实例的最近目录。"""
        return self._browse_open((i18n.t("dialog.filter_psign"), i18n.t("dialog.filter_all")))

    def browse_folder(self, start: str = "") -> str | None:
        """选目录：改数据目录、选默认打开目录都用它。"""
        if self._window is None:
            return None
        directory = str(paths.DATA_DIR)
        raw = str(start or "").strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1].strip()
        if raw:
            try:
                path = Path(os.path.expandvars(raw)).expanduser()
                if not path.is_absolute():
                    path = paths.DATA_DIR / path
                if path.is_file():
                    path = path.parent
                if not path.is_dir() and path == paths.PDFS_DIR:
                    try:
                        paths.ensure_pdfs_dir()
                    except OSError:
                        pass
                if path.is_dir():
                    directory = str(path)
            except (OSError, ValueError):
                pass
        try:
            result = self._window.create_file_dialog(webview.FileDialog.FOLDER, directory=directory)
        except Exception as error:  # 对话框打不开时返回空，由界面提示
            logger.warning("打开目录对话框失败: %s", error)
            return None
        return _first_path(result)

    def open_path(self, path: str, force: bool = False) -> dict[str, Any]:
        if not path:
            return {"ok": False, "reason": "invalid", "message": i18n.t("error.pdf_open", name="")}
        if paths.is_backup_path(path):
            return {
                "ok": False,
                "reason": "backup",
                "message": i18n.t("error.backup_open", name=Path(path).name),
            }
        with self._lock:
            if self._stack is not None and self._stack.dirty and not force:
                return {
                    "ok": False,
                    "reason": "dirty",
                    "message": i18n.t("dialog.unsaved_text"),
                }
            self._generation += 1
            generation = self._generation
            task_id = self._new_task("open")
        worker = (
            self._open_psign_worker
            if Path(path).suffix.lower() == psign.SUFFIX
            else self._open_worker
        )
        self._executor.submit(worker, Path(path), generation, task_id)
        return {"ok": True, "task": task_id}

    def _open_worker(self, path: Path, generation: int, task_id: str) -> None:
        try:
            doc = PdfDocument.open(path, self._store)
            pages: list[PageInfo] = []
            for index in range(doc.page_count):
                width, height = doc.page_pt_size(index)
                pages.append(PageInfo(index=index, width=width, height=height))
        except AppError as exc:
            logger.warning("打开失败 %s: %s", path, exc)
            self._finish_task(task_id, "error", str(exc))
            return
        except Exception:
            logger.exception("打开失败 %s", path)
            self._finish_task(task_id, "error", i18n.t("error.unexpected"))
            return

        with self._lock:
            if generation != self._generation:
                doc.close()
                self._finish_task(task_id, "ready")
                return
            if self._doc is not None:
                self._doc.close()
            self._doc = doc
            self._cache = self._new_cache(doc)
            self._state = DocumentState(path=doc.path, pages=pages, loaded=set())
            self._stack = UndoStack(self._state, limit=int(self._settings["undo_limit"]))
            self._finish_task(task_id, "ready")
        logger.info("已打开 %s 共 %s 页", path, len(pages))

    def _open_psign_worker(self, path: Path, generation: int, task_id: str) -> None:
        """只读打开 .psign：把每页标记画进一份内存 PDF，页面上没有原内容。"""
        try:
            payload = psign.read(path)
            doc = pymupdf.open()
            pages: list[PageInfo] = []
            try:
                for index, page_data in enumerate(payload["pages"]):
                    width, height = psign.page_size(page_data)
                    page = doc.new_page(width=width, height=height)
                    items = psign.page_objects(page_data, index)
                    if items and not overlay.draw(doc, page, items):
                        raise ValueError(f"cannot draw marks on page {index + 1}")
                    pages.append(PageInfo(index=index, width=width, height=height))
            except Exception:
                doc.close()
                raise
            document = PdfDocument(path, doc, self._store, readonly=True)
        except PsignError as exc:
            logger.warning("打开标记文件失败 %s: %s", path, exc)
            self._finish_task(task_id, "error", str(exc))
            return
        except Exception:
            logger.exception("打开标记文件失败 %s", path)
            self._finish_task(task_id, "error", i18n.t("error.psign_invalid", name=path.name))
            return

        with self._lock:
            if generation != self._generation:
                document.close()
                self._finish_task(task_id, "ready")
                return
            if self._doc is not None:
                self._doc.close()
            self._doc = document
            self._cache = self._new_cache(document)
            self._state = DocumentState(path=document.path, pages=pages, loaded=set())
            # 只读文档没有撤销栈：所有依赖撤销栈的编辑入口自然被挡住。
            self._stack = None
            self._finish_task(task_id, "ready")
        logger.info("已只读打开标记文件 %s 共 %s 页", path, len(pages))

    def _readonly(self) -> bool:
        return bool(self._doc is not None and self._doc.readonly)

    def _readonly_result(self) -> dict[str, Any]:
        return {
            **self._snapshot(),
            "ok": False,
            "message": i18n.t("error.readonly_document"),
        }

    def add_page(self) -> dict[str, Any]:
        """在末尾追加一页空白页，尺寸与最后一页相同。

        加页只改内存里的文档与模型；保存时 ``core.save`` 会按
        ``state.added_pages`` 把它补进重新打开的磁盘文件。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            doc = self._doc
            stack = self._stack
            if doc is None or stack is None:
                return {"ok": False, "message": i18n.t("error.no_document")}
            width, height = doc.page_pt_size(doc.page_count - 1)
            try:
                doc.doc.new_page(-1, width=width, height=height)
            except Exception:
                logger.exception("加页失败")
                return {"ok": False, "message": i18n.t("error.unexpected")}
            index = doc.page_count - 1
            self._state.pages.append(PageInfo(index=index, width=width, height=height))
            self._state.added_pages.append((width, height))
            if self._state.loaded is not None:
                self._state.loaded.add(index)
            # 加页不进撤销栈，但必须让文档变脏，否则关窗时不会提醒保存。
            stack.mark_dirty()
            logger.info("已在末尾加一页：%s×%s pt", round(width, 2), round(height, 2))
            return self._snapshot()

    def offer_drop(self, path: str) -> None:
        """把拖进窗口的文件交给页面。

        打开动作必须走页面那条路：那里才有「上一个文件还没保存」的三选一询问。
        后端只管把完整路径送过去——WebView2 只把真实路径交给宿主，页面自己拿不到。
        """
        if self._window is None or not path:
            return
        literal = json.dumps(str(path))
        try:
            self._window.evaluate_js(
                f"window.host && window.host.dropPath ? void window.host.dropPath({literal}) : null"
            )
        except Exception:
            logger.exception("把拖入的文件交给页面失败 %s", path)

    # ---- 渲染 ----

    def load_page(self, index: int, dpi: int = 150) -> dict[str, Any]:
        with self._lock:
            doc = self._doc
            if doc is None:
                return {"ok": False, "message": i18n.t("error.no_document")}
            try:
                page_index = int(index)
                page_dpi = int(dpi)
            except (TypeError, ValueError):
                return {"ok": False, "message": i18n.t("error.invalid_argument", name="page")}
            if not 0 <= page_index < doc.page_count:
                return {
                    "ok": False,
                    "message": i18n.t("error.pdf_page_out_of_range", page=page_index + 1),
                }

            info = doc.page_info(page_index)
            if 0 <= page_index < len(self._state.pages):
                self._state.pages[page_index] = info

            # 每页的图片只抽一次：重复抽会把用户已经删掉、切掉的原图重新塞回模型，
            # 表现就是"保留一格之后大图又回来了"。已装载的页记在 state.loaded 里。
            loaded = self._state.loaded if self._state.loaded is not None else set()
            if page_index not in loaded:
                for obj in doc.editable_images(page_index):
                    self._state.objects.append(obj)
                for obj in doc.overlay_objects(page_index):
                    self._state.objects.append(obj)
                loaded.add(page_index)
                self._state.loaded = loaded

            if self._cache is not None:
                self._cache.page_png(page_index, page_dpi)

            url = (
                self._server.page_url(page_index, page_dpi, self._generation)
                if self._server
                else ""
            )
            return {"ok": True, "url": url, "w": info.width, "h": info.height}

    def render_page(self, index: int, dpi: int = 150) -> bytes:
        """给资源服务用。不加装饰器：它必须抛异常，让服务返回 500。"""
        with self._lock:
            if self._cache is None:
                raise AppError(key="error.no_document")
            return self._cache.page_png(int(index), int(dpi))

    # ---- 选择与编辑 ----

    def select(self, ids: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._doc is None:
                return self._snapshot()
            self._state.selection = self._selection_on_one_page(ids or [])
            return self._snapshot()

    def commit_transform(
        self,
        items: list[dict[str, Any]] | None = None,
        selection: list[str] | None = None,
    ) -> dict[str, Any]:
        """提交一次拖动或缩放。越界在这里夹取，前端算错了也不会把图存到页外。

        单张图片是例外：允许它留在页外（比如把图挪到版心外做拼版），
        这时只校验尺寸，不夹回页面。多选、文本框和荧光带仍然夹在页内。

        ``selection`` 一起提交，拖谁就选谁，省掉一次额外往返。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            doc = self._doc
            stack = self._stack
            if doc is None or stack is None:
                return self._snapshot()

            # 目标页可能还没装载过。先把它的原图抽进模型，否则模型里只有刚拖过去
            # 的那张、文件里却有两张：保存后重定基线对不上，页面装载时还会重复抽图。
            self._ensure_pages(items, doc)

            payload = [raw for raw in (items or []) if isinstance(raw, dict)]
            single = len(items or []) == 1 and (selection is None or len(selection) == 1)
            before: list[ImageObject] = []
            after: list[ImageObject] = []
            for raw in payload:
                obj = self._state.find(str(raw.get("id", "")))
                if obj is None:
                    continue
                try:
                    x = float(raw["x"])
                    y = float(raw["y"])
                    w = float(raw["w"])
                    h = float(raw["h"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not all(math.isfinite(value) for value in (x, y, w, h)):
                    continue

                page = obj.page
                try:
                    requested = int(raw.get("page", page))
                except (TypeError, ValueError):
                    requested = page
                if 0 <= requested < doc.page_count:
                    page = requested

                page_w, page_h = doc.page_pt_size(page)
                updated = obj.clone()
                updated.page = page
                if isinstance(updated, TextObject):
                    # 文本框只认宽度：高度永远由排版算，前端拖不出「拉高」。
                    rect = self._text_rect(updated, x, y, w, page_w, page_h)
                elif isinstance(updated, HighlightObject):
                    # 荧光带只能挪位置，宽高保持模型里的值。
                    rect = clamp_rect_to_page(
                        Rect(x, y, updated.rect.w, updated.rect.h), page_w, page_h
                    )
                else:
                    # 单张图片可以留在页外；多张一起动时仍按页夹取，避免整组丢失。
                    rect = (
                        Rect(x, y, w, h)
                        if single
                        else clamp_rect_to_page(Rect(x, y, w, h), page_w, page_h)
                    )
                    # MIN_SIZE 是给「缩放」兜底的：切分出来的细条本来就比它薄
                    # （一张 10pt 高的横条竖着切三份，每份 3.4pt），拿它拦移动
                    # 等于让这块图卡死——松手就被快照摆回原位。只有尺寸真的变了
                    # 才拦，并且按容差判断，别被浮点噪声骗过去。
                    if not _same_size(rect, obj.rect) and (rect.w < MIN_SIZE or rect.h < MIN_SIZE):
                        logger.warning(
                            "忽略过小的尺寸：%s 想变成 %.2f×%.2f", obj.id, rect.w, rect.h
                        )
                        continue
                updated.rect = rect
                if updated.page == obj.page and _same_rect(updated.rect, obj.rect):
                    # 没有实际变化（比如宽图竖着拖，长边没动）：别塞一条空撤销记录。
                    continue
                before.append(obj.clone())
                after.append(updated)

            if after:
                stack.push(ObjectsChanged(before, after, "edit.move"))
            if selection is not None:
                self._state.selection = self._selection_on_one_page(selection)
            return self._snapshot()

    def _selection_on_one_page(self, ids: list[Any]) -> list[str]:
        """只保留落在同一页的选择。

        多选后要画一个组框、按组缩放，跨页的对象没有共同的坐标系；所以以第一个
        有效 id 所在的页为准，其余页的对象直接丢掉。前端也会拦，这里是兜底。
        """
        page_by_id = {obj.id: obj.page for obj in self._state.objects}
        chosen: list[str] = []
        page: int | None = None
        for raw in ids:
            object_id = str(raw)
            target = page_by_id.get(object_id)
            if target is None:
                continue
            if page is None:
                page = target
            elif target != page:
                continue
            chosen.append(object_id)
        return chosen

    def _ensure_pages(self, items: list[dict[str, Any]] | None, doc: PdfDocument) -> None:
        """把这次操作涉及、但还没装载过的页的原图先抽进模型。

        不抽的话，拖过去的那张会成为该页唯一被模型知晓的图；保存时文件里
        却还有这一页原有的图，模型和文件对不上，只能整体重建。
        """
        wanted: set[int] = set()
        for raw in items or []:
            if not isinstance(raw, dict):
                continue
            try:
                page = int(raw.get("page", -1))
            except (TypeError, ValueError):
                continue
            if 0 <= page < doc.page_count:
                wanted.add(page)

        loaded = self._state.loaded
        if loaded is None:
            loaded = self._state.loaded = set()
        for index in sorted(wanted - loaded):
            for obj in doc.editable_images(index):
                self._state.objects.append(obj)
            for obj in doc.overlay_objects(index):
                self._state.objects.append(obj)
            loaded.add(index)

    def delete_objects(self, ids: list[str] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            doomed = {str(item) for item in (ids or [])}
            targets = [obj for obj in self._state.objects if obj.id in doomed]
            if not targets:
                return self._snapshot()

            before = self._state.clone_objects()
            for obj in targets:
                if not isinstance(obj, ImageObject):
                    continue
                # 对象没了，但它在原文件里还占着位置，保存时仍要 redaction。
                origin = obj.src_page if obj.src_page is not None else obj.page
                self._state.mark_removed(origin, obj.src_rect)
            self._state.drop([obj.id for obj in targets])
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.delete"))
            return self._snapshot()

    def reorder_objects(self, ids: list[str] | None = None, mode: str = "front") -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            wanted = {str(item) for item in (ids or [])}
            targets = [obj for obj in self._state.objects if obj.id in wanted]
            if not targets:
                return self._snapshot()

            page = targets[0].page
            before = self._state.clone_objects()
            same_page = [obj for obj in self._state.objects if obj.page == page]
            chosen = [obj for obj in same_page if obj.id in wanted]
            rest = [obj for obj in same_page if obj.id not in wanted]
            ordered = rest + chosen if mode == "front" else chosen + rest
            for offset, obj in enumerate(ordered):
                obj.z = 10 + offset
            stack.push(ObjectsChanged(before, self._state.clone_objects(), "edit.reorder"))
            return self._snapshot()

    def undo(self) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            if self._stack is not None:
                self._stack.undo()
                self._prune_selection()
            return self._snapshot()

    def redo(self) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            if self._stack is not None:
                self._stack.redo()
                self._prune_selection()
            return self._snapshot()

    def _prune_selection(self) -> None:
        """撤销可能把选中的对象整个换掉（切分、合并），留下不存在的 id 只会
        让属性栏空着。清掉它们，界面回到「没有选中」的干净状态。"""
        self._state.selection = [
            object_id
            for object_id in self._state.selection
            if self._state.find(object_id) is not None
        ]

    # ---- 切分与打孔 ----

    def split_object(
        self, object_id: str, cuts_x: list[float] | None = None, cuts_y: list[float] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            if self._stack is None:
                return self._snapshot()
            if not isinstance(self._state.find(str(object_id)), ImageObject):
                return self._snapshot()
            pieces = split_ops.build_split(
                self._state.objects, str(object_id), _floats(cuts_x), _floats(cuts_y), self._store
            )
            return self._swap_pieces(str(object_id), pieces, "edit.split")

    def keep_cell(
        self,
        object_id: str,
        cuts_x: list[float] | None = None,
        cuts_y: list[float] | None = None,
        row: int = 0,
        col: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            if self._stack is None:
                return self._snapshot()
            if not isinstance(self._state.find(str(object_id)), ImageObject):
                return self._snapshot()
            pieces = split_ops.keep_cell(
                self._state.objects,
                str(object_id),
                _floats(cuts_x),
                _floats(cuts_y),
                int(row),
                int(col),
                self._store,
            )
            return self._swap_pieces(str(object_id), pieces, "edit.keep")

    def punch_cell(
        self,
        object_id: str,
        cuts_x: list[float] | None = None,
        cuts_y: list[float] | None = None,
        row: int = 0,
        col: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            if not isinstance(self._state.find(str(object_id)), ImageObject):
                return self._snapshot()
            result = split_ops.punch_cell(
                self._state.objects,
                str(object_id),
                _floats(cuts_x),
                _floats(cuts_y),
                int(row),
                int(col),
                self._store,
            )
            original = self._state.find(str(object_id))
            if result is None or original is None:
                return self._snapshot()

            hole_image, piece = result
            before = self._state.clone_objects()
            original.image_id = hole_image
            self._state.objects.append(piece)
            self._state.renormalize(original.page)
            self._state.selection = [piece.id]
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.punch"))
            return self._snapshot()

    # ---- 文本框与荧光笔 ----

    def create_text(
        self,
        page: int = 0,
        x: float = 0.0,
        y: float = 0.0,
        style: dict[str, Any] | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        """在落点新建一个文本框。样式由前端给（「当前默认值」只活在前端）。

        ``text`` 为 ``None`` 时用设置里的默认文本；显式传空字符串表示这次
        不要默认文本（新建时按住 Ctrl 走的就是这条路）。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            doc = self._doc
            stack = self._stack
            if doc is None or stack is None:
                return self._snapshot()
            index = _page_index(page, doc.page_count)
            if doc.page(index).rotation % 360 != 0:
                # 旋转页的坐标系与画布对不上，和「旋转页的图片不可编辑」同一个理由。
                return self._snapshot()
            # 在这一页新建对象之前，先把这一页原有的对象抽进模型：保存只处理
            # 装载过的页，页没装载就建东西，这个框会连页一起被跳过。
            self._ensure_pages([{"page": index}], doc)
            page_w, page_h = doc.page_pt_size(index)
            style = style if isinstance(style, dict) else {}
            if text is None:
                text = str(self._settings.get("text_default", ""))
            text = str(text).replace("\r\n", "\n").replace("\r", "\n")

            font_key = font_table.normalize(style.get("font", self._settings["text_font"]))
            size_px = _int_between(style.get("size"), self._settings["text_size_px"], 6, 200)
            color = palette.normalize_text(style.get("color", self._settings["text_color"]))
            line_height = _float_between(
                style.get("line_height"), self._settings["text_line_height"], 0.8, 6.0
            )
            width = _float_between(
                style.get("width"),
                float(self._settings["text_width_mm"]) * MM_TO_PT,
                MIN_TEXT_WIDTH,
                max(page_w, MIN_TEXT_WIDTH),
            )
            left = min(max(_float_of(x), 0.0), max(page_w - width, 0.0))
            top = min(max(_float_of(y), 0.0), page_h)

            obj = TextObject(
                id=f"t-{uuid.uuid4().hex[:8]}",
                page=index,
                rect=Rect(left, top, width, 0.0),
                runs=[TextRun(text, font_key)],
                size_px=size_px,
                line_height=line_height,
                color=color,
                z=self._state.next_z(index),
            )
            obj.rect = self._reflow(obj)

            before = self._state.clone_objects()
            self._state.objects.append(obj)
            self._state.selection = [obj.id]
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.text"))
            # 告诉前端「建的是哪一个」：旋转页之类被拒的情况下没有这个键，
            # 前端据此判断该不该进编辑态。
            return {**self._snapshot(), "created": obj.id}

    def update_text(
        self,
        object_id: str,
        runs: list[Any] | None = None,
        style: dict[str, Any] | None = None,
        drop_if_default: bool = False,
    ) -> dict[str, Any]:
        """改内容或样式。内容被清空就等于删掉这个文本框。

        ``drop_if_default`` 只在「提交一次编辑」时给：编辑完还是设置里的默认文本，
        说明用户没打算写东西，这个框留着就是一条多余的占位。改样式不传它——
        否则给一个还带着默认文本的框换个颜色，框就没了。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            obj = self._state.find(str(object_id))
            if stack is None or not isinstance(obj, TextObject):
                return self._snapshot()

            before = self._state.clone_objects()
            if runs is not None:
                parsed = [TextRun.from_any(item) for item in runs]
                parsed = [run for run in parsed if run.text]
                text = "".join(run.text for run in parsed)
                preset = str(self._settings.get("text_default", "") or "")
                if (
                    not parsed
                    or not text.strip()
                    or (drop_if_default and preset.strip() and text.strip() == preset.strip())
                ):
                    self._state.drop([obj.id])
                    stack.push(StructureChanged(before, self._state.clone_objects(), "edit.text"))
                    return self._snapshot()
                obj.runs = [TextRun(run.text, font_table.normalize(run.font)) for run in parsed]
            if isinstance(style, dict):
                if "size" in style:
                    obj.size_px = _int_between(style.get("size"), obj.size_px, 6, 200)
                if "color" in style:
                    obj.color = palette.normalize_text(style.get("color"))
                if "line_height" in style:
                    obj.line_height = _float_between(
                        style.get("line_height"), obj.line_height, 0.8, 6.0
                    )
            obj.rect = self._reflow(obj)
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.text"))
            return self._snapshot()

    def set_text_font(self, object_id: str, font: str) -> dict[str, Any]:
        """换整个文本框的字体：只换目标字体有字形的字符，缺字形的保留原字体。"""
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            obj = self._state.find(str(object_id))
            if stack is None or not isinstance(obj, TextObject):
                return {**self._snapshot(), "ok": False, "changed": False}

            target = font_table.normalize(font)
            before_runs = [(run.text, font_table.normalize(run.font)) for run in obj.runs]
            after_runs = font_table.retarget_runs(before_runs, target)
            if after_runs == before_runs:
                return {**self._snapshot(), "ok": True, "changed": False}

            before = self._state.clone_objects()
            obj.runs = [TextRun(text, family) for text, family in after_runs]
            obj.rect = self._reflow(obj)
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.text"))
            return {**self._snapshot(), "ok": True, "changed": True}

    def retarget_runs(self, font: str, runs: list[Any] | None = None) -> dict[str, Any]:
        """按字形覆盖拆分文字段：能换成目标字体的换，缺字形的保留原字体。

        编辑中的选区在前端拆 DOM，拿不到字体覆盖信息，所以先问后端要一份
        拆好的段，再按段重建选区。
        """
        target = font_table.normalize(font)
        parsed = [TextRun.from_any(item) for item in (runs if isinstance(runs, list) else [])]
        out = font_table.retarget_runs([(run.text, run.font) for run in parsed], target)
        return {"ok": True, "font": target, "runs": [[text, family] for text, family in out]}

    def create_highlight(
        self,
        page: int = 0,
        x: float = 0.0,
        y: float = 0.0,
        w: float = 0.0,
        color: str | None = None,
        height_px: int | None = None,
    ) -> dict[str, Any]:
        """横着拉一条荧光带。高度取设置里的默认值，宽由拖拽决定。"""
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            doc = self._doc
            stack = self._stack
            if doc is None or stack is None:
                return self._snapshot()
            index = _page_index(page, doc.page_count)
            if doc.page(index).rotation % 360 != 0:
                return self._snapshot()
            # 同 create_text：这一页还没装载就先把它原有的对象抽进来。
            self._ensure_pages([{"page": index}], doc)
            page_w, page_h = doc.page_pt_size(index)

            height = (
                _int_between(height_px, self._settings["highlight_height_px"], 4, 200) * PX_TO_PT
            )
            width = max(_float_of(w), 4.0)
            left = min(max(_float_of(x), 0.0), max(page_w - width, 0.0))
            top = min(max(_float_of(y), 0.0), max(page_h - height, 0.0))

            obj = HighlightObject(
                id=f"h-{uuid.uuid4().hex[:8]}",
                page=index,
                rect=Rect(left, top, width, height),
                color=palette.normalize_highlight(
                    color if color is not None else self._settings["highlight_color"]
                ),
                z=self._state.next_z(index),
            )
            before = self._state.clone_objects()
            self._state.objects.append(obj)
            self._state.selection = [obj.id]
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.highlight"))
            return {**self._snapshot(), "created": obj.id}

    def fill_cell(
        self,
        object_id: str,
        cuts_x: list[float] | None = None,
        cuts_y: list[float] | None = None,
        row: int = 0,
        col: int = 0,
    ) -> dict[str, Any]:
        """把选中的格子涂白：不产出小块，只删掉这一格的内容。"""
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            original = self._state.find(str(object_id))
            if not isinstance(original, ImageObject):
                return self._snapshot()
            image_id = split_ops.fill_cell(
                self._state.objects,
                str(object_id),
                _floats(cuts_x),
                _floats(cuts_y),
                int(row),
                int(col),
                self._store,
            )
            if image_id is None:
                return self._snapshot()
            before = self._state.clone_objects()
            original.image_id = image_id
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.fill"))
            return self._snapshot()

    def trim_images(self, ids: list[str] | None = None) -> dict[str, Any]:
        """裁掉选中图片四周的纯白边，内容在页面上的位置不变。

        一张图可能只裁掉左边和上边，所以矩形要按像素框等比缩：新矩形仍是
        原矩形里对应的那一块，图片内容不会因为裁边而挪位。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            wanted = {str(item) for item in (ids or [])}
            selected = [obj for obj in self._state.objects if obj.id in wanted]
            if not selected:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.trim_need_image"),
                }
            if any(not isinstance(obj, ImageObject) for obj in selected):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.trim_images_only"),
                }

            before: list[ImageObject] = []
            after: list[ImageObject] = []
            threshold = int(
                self._settings.get("trim_threshold", settings.DEFAULT_APP["trim_threshold"])
            )
            for obj in selected:
                try:
                    result = trim_ops.trim_white(self._store.get(obj.image_id), threshold)
                except Exception as exc:
                    logger.warning("裁白边失败 %s: %s", obj.id, exc)
                    continue
                if result is None:
                    continue
                png, (x0, y0, w, h), width, height = result
                updated = obj.clone()
                updated.rect = Rect(
                    obj.rect.x + obj.rect.w * x0 / width,
                    obj.rect.y + obj.rect.h * y0 / height,
                    obj.rect.w * w / width,
                    obj.rect.h * h / height,
                )
                updated.image_id = self._store.put(png)
                before.append(obj.clone())
                after.append(updated)

            if not after:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("status.trim_none"),
                }
            stack.push(ObjectsChanged(before, after, "edit.trim"))
            return {**self._snapshot(), "ok": True, "count": len(after)}

    def merge_images(self, ids: list[str] | None = None) -> dict[str, Any]:
        """把同一页上的多张图压成一张。

        与 ``straighten_table`` 同一个套路：锁内冻结输入 → 锁外算像素 → 锁内确认
        对象没变 → 压一条 ``StructureChanged``。合并要读几张原图、做双三次插值，
        不能攥着文档锁不放；算完再验一次，期间被拖走或换了图就放弃。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            stack = self._stack
            if stack is None:
                return self._snapshot()
            wanted = {str(item) for item in (ids or [])}
            selected = [obj for obj in self._state.objects if obj.id in wanted]
            targets = [obj for obj in selected if isinstance(obj, ImageObject)]
            if len(selected) < 2:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.merge_need_two"),
                }
            if len(targets) != len(selected):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.merge_images_only"),
                }
            if len({obj.page for obj in targets}) != 1:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("select.same_page"),
                }
            frozen = [(obj.id, obj.image_id, obj.rect, obj.page) for obj in targets]
            clones = [obj.clone() for obj in targets]
            store = self._store
            generation = self._generation

        try:
            result = merge_ops.merge(clones, store)
        except Exception as exc:
            logger.warning("合并图片失败: %s", exc)
            with self._lock:
                snapshot = self._snapshot()
            return {
                **snapshot,
                "ok": False,
                "message": i18n.t("error.merge_failed", reason=str(exc)),
            }

        if result is None:
            with self._lock:
                snapshot = self._snapshot()
            return {
                **snapshot,
                "ok": False,
                "message": i18n.t("error.merge_failed", reason=i18n.t("error.image_invalid")),
            }

        image_id, rect, report = result
        with self._lock:
            stack = self._stack
            current = {obj.id: obj for obj in self._state.objects if isinstance(obj, ImageObject)}
            stale = (
                stack is None
                or self._generation != generation
                or any(
                    current.get(object_id) is None
                    or current[object_id].image_id != source_image
                    or current[object_id].rect != source_rect
                    or current[object_id].page != source_page
                    for object_id, source_image, source_rect, source_page in frozen
                )
            )
            if stale:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("status.merge_stale"),
                }

            before = self._state.clone_objects()
            for object_id, _image, _rect, _page in frozen:
                obj = current[object_id]
                # 原图在文件里占的位置记进墓碑表：合并后它们不再有对象，
                # 保存时仍要按这些坐标擦掉，否则旧图会从底下透出来。
                origin = obj.src_page if obj.src_page is not None else obj.page
                self._state.mark_removed(origin, obj.src_rect)

            merged = ImageObject(
                id=f"m-{uuid.uuid4().hex[:8]}",
                page=current[frozen[0][0]].page,
                rect=rect,
                image_id=image_id,
                # 结果取选中图里最靠上的那一层：合并把多层压成一层，
                # 放在最上层与「最前面那张图」的观感一致。
                z=max(current[object_id].z for object_id, _image, _rect, _page in frozen),
            )
            doomed = {object_id for object_id, _image, _rect, _page in frozen}
            self._state.objects = [obj for obj in self._state.objects if obj.id not in doomed]
            self._state.objects.append(merged)
            self._state.selection = [merged.id]
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.merge"))
            return {
                **self._snapshot(),
                "ok": True,
                "count": len(frozen),
                "report": report.to_dict(),
            }

    def _reflow(self, obj: TextObject) -> Rect:
        """按当前内容重算文本框高度。宽度是用户定的，高度永远是算出来的。"""
        _lines, height = textlayout.layout(obj.runs, obj.rect.w, obj.size_px, obj.line_height)
        return Rect(obj.rect.x, obj.rect.y, obj.rect.w, max(float(height), 1.0))

    def _text_rect(
        self, obj: TextObject, x: float, y: float, width: float, page_w: float, page_h: float
    ) -> Rect:
        """文本框只接受位置与宽度：高度一律按内容重算。"""
        limit = max(page_w, MIN_TEXT_WIDTH)
        new_width = min(max(float(width), MIN_TEXT_WIDTH), limit)
        left = min(max(float(x), 0.0), max(page_w - new_width, 0.0))
        top = min(max(float(y), 0.0), page_h)
        obj.rect = Rect(left, top, new_width, obj.rect.h)
        return self._reflow(obj)

    def _swap_pieces(
        self, object_id: str, pieces: list[ImageObject] | None, label: str
    ) -> dict[str, Any]:
        stack = self._stack
        if pieces is None or stack is None:
            return self._snapshot()
        original = self._state.find(object_id)
        if original is None:
            return self._snapshot()

        before = self._state.clone_objects()
        self._state.objects = [obj for obj in self._state.objects if obj.id != object_id]
        self._state.objects.extend(pieces)
        self._state.renormalize(original.page)
        self._state.selection = [obj.id for obj in pieces]
        stack.push(StructureChanged(before, self._state.clone_objects(), label))
        return self._snapshot()

    # ---- 保存 ----

    def save_document(self, path: str | None = None) -> dict[str, Any]:
        """保存。给了 path 就是另存为，保存后以目标文件为新基线。"""
        with self._lock:
            doc = self._doc
            if doc is None:
                return {"ok": False, "message": i18n.t("error.no_document")}
            if doc.readonly:
                return {"ok": False, "message": i18n.t("error.readonly_document")}
            source = doc.path
            target = Path(path) if path else source
            state = self._state
            store = self._store
            # 只读文件原地保存会撞 WinError 5，提前拦下来给一句人话。
            if target.exists() and not os.access(target, os.W_OK):
                return {"ok": False, "message": i18n.t("error.file_readonly", name=target.name)}
            # Windows 上 os.replace 覆盖不了仍被打开的文件，先放掉句柄。
            doc.close()
            self._doc = None

        try:
            report = save_to_disk(source, target, state, store, backup_dir=paths.backup_dir())
        except AppError as exc:
            logger.warning("保存失败 %s: %s", target, exc)
            with self._lock:
                # 文件没动过，编辑也还在：只把句柄接回去，不重建状态。
                self._restore_handle(source)
            return {"ok": False, "message": str(exc)}
        except Exception:
            logger.exception("保存失败 %s", target)
            with self._lock:
                self._restore_handle(source)
            return {"ok": False, "message": i18n.t("error.unexpected")}

        with self._lock:
            # 把新文件当作基线，但对象、撤销栈、页面 DOM 都不重建——保存完界面不该闪一下。
            # 对不上（张数不一致）就退回完整重建。
            if self._rebase_after_save(target):
                self._state.path = target
                # 加页已经写进新文件，成为基线的一部分；不清掉下次保存会再补一遍。
                self._state.added_pages.clear()
                # 栈留着，只是把"已保存"的位置挪到当前：还能继续撤销。
                if self._stack is not None:
                    self._stack.mark_saved()
            else:
                self._generation += 1
                try:
                    self._reset_to_file(target)
                except Exception:
                    # 文件已经写好了，只是界面没能跟上；这不能报成「保存失败」。
                    logger.exception("保存后重新打开失败 %s", target)
                    report.warnings.append(
                        {"page": None, "code": "reopen_failed", "detail": str(target)}
                    )
        logger.info("已保存 %s，替换 %s 张图", target, report.replaced)
        return {"ok": True, **report.to_dict(), "generation": self._generation}

    def _new_cache(self, doc: PdfDocument) -> RenderCache:
        """按配置里的渲染上限建缓存。改小上限只影响之后新渲染的页。"""
        return RenderCache(doc, max_dpi=int(self._settings.get("render_dpi_cap", 300)))

    def _restore_handle(self, path: Path) -> None:
        """保存失败后把文档句柄接回来，内存里的编辑原样保留。"""
        try:
            doc = PdfDocument.open(path, self._store)
            # 保存失败时源文件里还没有加出来的页，句柄接回来时要补上，
            # 否则界面上的页码会比实际页数多。
            for width, height in self._state.added_pages:
                doc.doc.new_page(-1, width=width, height=height)
        except AppError:
            logger.exception("保存失败后无法重新打开 %s", path)
            self._doc = None
            self._cache = None
            return
        self._doc = doc
        self._cache = self._new_cache(doc)

    def _reset_to_file(self, path: Path) -> None:
        """保存成功后以文件为新基线：对象与撤销栈全部重建，src_rect 刷新到新位置。"""
        doc = PdfDocument.open(path, self._store)
        self._doc = doc
        self._cache = self._new_cache(doc)
        state = DocumentState(path=doc.path, loaded=set())
        for index in range(doc.page_count):
            width, height = doc.page_pt_size(index)
            state.pages.append(PageInfo(index=index, width=width, height=height))
        self._state = state
        self._stack = UndoStack(state, limit=int(self._settings["undo_limit"]))

    def _rebase_after_save(self, path: Path) -> bool:
        """保存后把新文件当作基线，但不重建对象——界面不重新加载。

        新文件里每张图的位置就是对象当前的 ``rect``，插入时按 z 升序，所以两边
        都按 z 排序后可以一一对应。对不上就返回 ``False``，调用方退回完整重建。
        """
        try:
            doc = PdfDocument.open(path, self._store)
        except AppError:
            logger.exception("保存后无法重新打开 %s", path)
            return False

        try:
            by_page: dict[int, list[ImageObject]] = {}
            for obj in self._state.objects:
                if isinstance(obj, ImageObject):
                    by_page.setdefault(obj.page, []).append(obj)

            # 只处理已经装载过的页：没装载过的页没有对象，这里也不该替它抽图。
            loaded = self._state.loaded
            if loaded is None:
                loaded = set(range(doc.page_count))
            pages = sorted(set(loaded) | set(by_page))
            fresh: dict[int, list[ImageObject]] = {}
            for index in pages:
                if index >= doc.page_count:
                    doc.close()
                    return False
                extracted = doc.editable_images(index)
                if len(extracted) != len(by_page.get(index, [])):
                    doc.close()
                    return False
                fresh[index] = extracted
        except Exception:
            logger.exception("保存后重建基线失败 %s", path)
            doc.close()
            return False

        for index, extracted in fresh.items():
            mine = sorted(by_page.get(index, []), key=lambda o: o.z)
            for obj, src in zip(mine, extracted, strict=False):
                obj.src_xref = src.src_xref
                obj.src_rect = src.src_rect
                obj.src_page = obj.page
                obj.image_id = src.image_id

        self._doc = doc
        self._cache = self._new_cache(doc)
        if self._state.loaded is None:
            self._state.loaded = set()
        self._state.loaded.update(pages)
        # 被删掉的图已经在文件里彻底消失，墓碑表必须清空：
        # 留着的话下次保存会照着旧坐标去擦，可能擦掉刚放进去的新图。
        self._state.removed.clear()
        return True

    def reload_document(self, force: bool = False) -> dict[str, Any]:
        """从磁盘重新加载当前文件。会丢弃内存里的编辑。"""
        with self._lock:
            doc = self._doc
            if doc is None:
                return {"ok": False, "message": i18n.t("error.no_document")}
            if doc.readonly:
                return {"ok": False, "message": i18n.t("error.readonly_document")}
            if self._stack is not None and self._stack.dirty and not force:
                return {
                    "ok": False,
                    "needs_confirm": True,
                    "message": i18n.t("dialog.reload_text"),
                }
            path = doc.path
            doc.close()
            self._doc = None

        with self._lock:
            try:
                self._generation += 1
                self._reset_to_file(path)
            except AppError as exc:
                logger.warning("重新加载失败 %s: %s", path, exc)
                self._restore_handle(path)
                return {"ok": False, "message": str(exc)}
            return self._snapshot()

    def close_document(self, force: bool = False) -> dict[str, Any]:
        """关闭当前文档，回到「没有打开文件」的状态。

        有未保存修改时先让前端问一句；``force=True`` 表示用户已经选了
        「不保存」，直接放掉句柄。关闭只是丢掉内存里的编辑，不碰磁盘。
        """
        with self._lock:
            doc = self._doc
            if doc is None:
                return {**self._snapshot(), "ok": True}
            if self._stack is not None and self._stack.dirty and not force:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "needs_confirm": True,
                    "message": i18n.t("dialog.unsaved_text"),
                }
            path = doc.path
            # 代次加一：正在跑的打开/渲染任务回来时会被丢掉，不能把刚关掉的
            # 文档又塞回界面。
            self._generation += 1
            doc.close()
            self._doc = None
            self._cache = None
            self._stack = None
            self._state = DocumentState(loaded=set())
        logger.info("已关闭 %s", path)
        with self._lock:
            return {**self._snapshot(), "ok": True}

    # ---- 另存与导出 ----

    def browse_save(self, suggested: str = "", kind: str = "pdf") -> str | None:
        if self._window is None:
            return None
        directory = ""
        with self._lock:
            if self._doc is not None:
                directory = str(self._doc.path.parent)
            else:
                directory = self._open_directory()
        filter_key = "dialog.filter_psign" if str(kind) == "psign" else "dialog.filter_pdf"
        result = self._window.create_file_dialog(
            webview.FileDialog.SAVE,
            directory=directory,
            save_filename=str(suggested or ""),
            file_types=(i18n.t(filter_key),),
        )
        return _first_path(result)

    def _export_pages_or_error(
        self, text: str, ordered: bool
    ) -> tuple[list[int] | None, list[tuple[str, str]], dict[str, Any] | None]:
        """导出前的统一检查与页码解析：只读、未保存、空页码都在这里拦。"""
        doc = self._doc
        if doc is None:
            return None, [], {"ok": False, "message": i18n.t("error.no_document")}
        if doc.readonly:
            return None, [], {"ok": False, "message": i18n.t("error.readonly_document")}
        if self._stack is not None and self._stack.dirty:
            return None, [], {"ok": False, "message": i18n.t("error.save_first")}
        raw = str(text or "")
        if not raw.strip():
            # 页码什么都不填时默认导出全部页（保持原顺序，每页一次）。
            pages = list(range(doc.page_count))
            problems: list[tuple[str, str]] = []
        else:
            pages, problems = parse_page_range(raw, doc.page_count, ordered=bool(ordered))
        if not pages:
            return None, problems, {"ok": False, "message": i18n.t("error.page_range_empty")}
        return pages, problems, None

    def _export_done(
        self, target: Path, pages: list[int], problems: list[tuple[str, str]]
    ) -> dict[str, Any]:
        logger.info("已导出 %s 页到 %s", len(pages), target)
        return {
            "ok": True,
            "path": str(target),
            "pages": len(pages),
            "errors": [{"code": code, "token": token} for code, token in problems],
        }

    def export_pages(self, text: str, path: str, ordered: bool = False) -> dict[str, Any]:
        """把指定页导出成一个新 PDF。页码解析放在后端，前端只做输入时的预览。"""
        with self._lock:
            doc = self._doc
            pages, problems, failure = self._export_pages_or_error(text, ordered)
            if failure is not None or doc is None or pages is None:
                return failure or {"ok": False, "message": i18n.t("error.no_document")}

            target = Path(path)
            temp_path = target.with_name(f"{target.name}.tmp-{os.getpid()}")
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                out = pymupdf.open()
                try:
                    for index in pages:
                        out.insert_pdf(doc.doc, from_page=index, to_page=index)
                    out.save(temp_path, garbage=4, deflate=True)
                finally:
                    out.close()
                os.replace(temp_path, target)
            except Exception as exc:
                logger.exception("导出失败")
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                return {"ok": False, "message": i18n.t("error.save_failed", reason=str(exc))}

            return self._export_done(target, pages, problems)

    def export_original(self, text: str, path: str, ordered: bool = False) -> dict[str, Any]:
        """仅导出原内容：去掉本程序画上的全部荧光笔与文字，只留 PDF 原本的内容。"""
        with self._lock:
            doc = self._doc
            pages, problems, failure = self._export_pages_or_error(text, ordered)
            if failure is not None or doc is None or pages is None:
                return failure or {"ok": False, "message": i18n.t("error.no_document")}

            source = doc.path
            target = Path(path)
            temp_path = target.with_name(f"{target.name}.tmp-{os.getpid()}")
            src_doc = None
            out = None
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                src_doc = pymupdf.open(source)
                # 先撤掉每一页的覆盖层，再把选中的页插进新文件：导出页与原文件
                # 的页码一一对应，没选中的页顺手清掉也不影响结果。
                for index in range(src_doc.page_count):
                    overlay.take(src_doc, src_doc[index])
                out = pymupdf.open()
                for index in pages:
                    out.insert_pdf(src_doc, from_page=index, to_page=index)
                out.save(temp_path, garbage=4, deflate=True)
                os.replace(temp_path, target)
            except Exception as exc:
                logger.exception("导出原内容失败")
                try:
                    temp_path.unlink()
                except OSError:
                    pass
                return {"ok": False, "message": i18n.t("error.save_failed", reason=str(exc))}
            finally:
                if out is not None:
                    out.close()
                if src_doc is not None:
                    src_doc.close()

            return self._export_done(target, pages, problems)

    def export_marks(self, text: str, path: str, ordered: bool = False) -> dict[str, Any]:
        """仅导出标记：把选中页的荧光笔与文字写成一个 .psign 文件。"""
        with self._lock:
            doc = self._doc
            pages, problems, failure = self._export_pages_or_error(text, ordered)
            if failure is not None or doc is None or pages is None:
                return failure or {"ok": False, "message": i18n.t("error.no_document")}

            payload_pages: list[dict[str, Any]] = []
            try:
                for index in pages:
                    width, height = doc.page_pt_size(index)
                    payload_pages.append(
                        psign.page_payload(width, height, doc.overlay_objects(index))
                    )
                target = Path(path)
                psign.write(target, payload_pages)
            except Exception as exc:
                logger.exception("导出标记失败")
                message = (
                    str(exc)
                    if isinstance(exc, AppError)
                    else i18n.t("error.save_failed", reason=str(exc))
                )
                return {"ok": False, "message": message}

            return self._export_done(target, pages, problems)

    # ---- 标记文件导入 ----

    def psign_info(self, path: str) -> dict[str, Any]:
        """只回答页数与页面尺寸；导入前让界面决定要不要让用户选页。"""
        try:
            payload = psign.read(Path(str(path)))
        except PsignError as exc:
            return {"ok": False, "message": str(exc)}
        return {
            "ok": True,
            "pages": psign.page_count(payload),
            "sizes": [list(psign.page_size(page)) for page in payload["pages"]],
        }

    def _imported_clones(
        self, items: list[TextObject | HighlightObject], page: int
    ) -> list[TextObject | HighlightObject]:
        """给导入的标记换上新 id，并按原有相对次序叠到这一页最上面。"""
        base = self._state.next_z(page)
        result: list[TextObject | HighlightObject] = []
        for offset, item in enumerate(sorted(items, key=lambda obj: obj.z)):
            cloned = item.clone()
            prefix = "t" if isinstance(cloned, TextObject) else "h"
            cloned.id = f"{prefix}-{uuid.uuid4().hex[:8]}"
            cloned.page = page
            cloned.z = base + offset
            if isinstance(cloned, HighlightObject):
                cloned.color = palette.normalize_highlight(cloned.color)
            result.append(cloned)
        return result

    def import_marks_page(
        self,
        path: str,
        page: int = 0,
        psign_page: int = 0,
        mode: str = "ask",
    ) -> dict[str, Any]:
        """把 .psign 的某一页导入到当前文档的指定页。"""
        with self._lock:
            doc = self._doc
            if doc is None:
                return {**self._snapshot(), "ok": False, "message": i18n.t("error.no_document")}
            if doc.readonly:
                return self._readonly_result()
            try:
                payload = psign.read(Path(str(path)))
            except PsignError as exc:
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            try:
                target_page = int(page)
            except (TypeError, ValueError):
                target_page = -1
            if not 0 <= target_page < doc.page_count:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.pdf_page_out_of_range", page=target_page + 1),
                }
            try:
                source_page = int(psign_page)
            except (TypeError, ValueError):
                source_page = -1
            if not 0 <= source_page < psign.page_count(payload):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.psign_page_out_of_range", page=source_page + 1),
                }
            if doc.page(target_page).rotation % 360 != 0:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.import_rotated"),
                }
            self._ensure_pages([{"page": target_page}], doc)
            existing = [
                obj
                for obj in self._state.objects_on(target_page)
                if isinstance(obj, (TextObject, HighlightObject))
            ]
            if existing and mode not in ("merge", "replace"):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "needs_choice": True,
                    "existing": len(existing),
                    "message": "",
                }

            before = self._state.clone_objects()
            removed = False
            if mode == "replace" and existing:
                self._state.drop([obj.id for obj in existing])
                removed = True
            imported = self._imported_clones(
                psign.page_objects(payload["pages"][source_page], target_page), target_page
            )
            self._state.objects.extend(imported)
            if removed or imported:
                stack = self._stack
                if stack is not None:
                    stack.push(
                        StructureChanged(before, self._state.clone_objects(), "edit.import_marks")
                    )
            return {**self._snapshot(), "ok": True, "count": len(imported)}

    def import_marks_document(self, path: str, mode: str = "ask") -> dict[str, Any]:
        """把 .psign 整份导入当前文档；两边页数必须一致，否则直接拒绝。"""
        with self._lock:
            doc = self._doc
            if doc is None:
                return {**self._snapshot(), "ok": False, "message": i18n.t("error.no_document")}
            if doc.readonly:
                return self._readonly_result()
            try:
                payload = psign.read(Path(str(path)))
            except PsignError as exc:
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            source_pages = psign.page_count(payload)
            if source_pages != doc.page_count:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t(
                        "import.page_count_mismatch", source=source_pages, target=doc.page_count
                    ),
                }
            if any(doc.page(index).rotation % 360 != 0 for index in range(doc.page_count)):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.import_rotated"),
                }
            self._ensure_pages(
                [{"page": index} for index in range(doc.page_count)],
                doc,
            )
            existing_pages = [
                index
                for index in range(doc.page_count)
                if any(
                    isinstance(obj, (TextObject, HighlightObject))
                    for obj in self._state.objects_on(index)
                )
            ]
            if existing_pages and mode not in ("merge", "replace"):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "needs_choice": True,
                    "pages": [index + 1 for index in existing_pages],
                    "message": "",
                }

            before = self._state.clone_objects()
            removed = False
            if mode == "replace" and existing_pages:
                doomed = [
                    obj.id
                    for obj in self._state.objects
                    if isinstance(obj, (TextObject, HighlightObject))
                ]
                self._state.drop(doomed)
                removed = True
            total = 0
            for index in range(doc.page_count):
                imported = self._imported_clones(
                    psign.page_objects(payload["pages"][index], index), index
                )
                self._state.objects.extend(imported)
                total += len(imported)
            if removed or total:
                stack = self._stack
                if stack is not None:
                    stack.push(
                        StructureChanged(before, self._state.clone_objects(), "edit.import_marks")
                    )
            return {**self._snapshot(), "ok": True, "count": total}

    # ---- 剪贴板与外部编辑 ----

    def copy_image(self, object_id: str) -> dict[str, Any]:
        """把选中图片的原始像素以未压缩位图写进剪贴板。"""
        with self._lock:
            obj = self._state.find(str(object_id))
            if not isinstance(obj, ImageObject):
                return {"ok": False, "message": i18n.t("error.invalid_argument", name="id")}
            try:
                data = self._store.get(obj.image_id)
            except KeyError:
                return {"ok": False, "message": i18n.t("error.image_missing")}
        if not clipboard.write_image(data):
            return {"ok": False, "message": i18n.t("error.clipboard_copy_failed")}
        return {"ok": True}

    def paste_image(self, page: int = 0) -> dict[str, Any]:
        data = clipboard.read_image()
        if not data:
            return {**self._snapshot(), "ok": False, "message": i18n.t("error.clipboard_empty")}

        with self._lock:
            doc = self._doc
            stack = self._stack
            if doc is None or stack is None:
                return {**self._snapshot(), "ok": False, "message": i18n.t("error.no_document")}
            if doc.readonly:
                return self._readonly_result()
            try:
                index = int(page)
            except (TypeError, ValueError):
                index = 0
            if not 0 <= index < doc.page_count:
                index = 0
            # 粘到没装载过的页上时，先把这一页原有的图抽进模型：保存只处理
            # 装载过的页，否则刚粘上去的这张不会被写进文件。
            self._ensure_pages([{"page": index}], doc)

            try:
                pix = pymupdf.Pixmap(data)
            except Exception:
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("error.image_invalid"),
                }

            page_w, page_h = doc.page_pt_size(index)
            width = page_w * 0.4
            height = width * pix.height / pix.width if pix.width else width
            rect = clamp_rect_to_page(
                Rect((page_w - width) / 2, (page_h - height) / 2, width, height), page_w, page_h
            )
            obj = ImageObject(
                id=f"paste-{uuid.uuid4().hex[:8]}",
                page=index,
                rect=rect,
                image_id=self._store.put(data),
                z=self._state.next_z(index),
            )
            before = self._state.clone_objects()
            self._state.objects.append(obj)
            self._state.selection = [obj.id]
            stack.push(StructureChanged(before, self._state.clone_objects(), "edit.paste"))
            return self._snapshot()

    def edit_external(self, object_id: str) -> dict[str, Any]:
        """把图片落到临时文件并用系统默认程序打开。"""
        with self._lock:
            obj = self._state.find(str(object_id))
            if not isinstance(obj, ImageObject):
                return {"ok": False, "message": i18n.t("error.invalid_argument", name="id")}
            data = self._store.get(obj.image_id)

        session = paths.session_temp_dir(f"edit-{uuid.uuid4().hex[:8]}")
        try:
            session.mkdir(parents=True, exist_ok=True)
            target = session / "image.png"
            target.write_bytes(data)
        except OSError as exc:
            return {"ok": False, "message": i18n.t("error.save_failed", reason=str(exc))}

        if not opener.open_external(target):
            return {"ok": False, "message": i18n.t("error.external_open")}
        return {"ok": True, "path": str(target)}

    def replace_image(self, object_id: str, path: str) -> dict[str, Any]:
        """外部编辑器改完之后回填。图片尺寸可以变，显示矩形保持不变。"""
        source = Path(str(path))
        try:
            data = source.read_bytes()
        except OSError:
            _cleanup_session(source)
            return {"ok": False, "message": i18n.t("error.external_edit_failed")}
        if not data:
            _cleanup_session(source)
            return {"ok": False, "message": i18n.t("error.external_edit_failed")}
        try:
            pymupdf.Pixmap(data)
        except Exception:
            _cleanup_session(source)
            return {"ok": False, "message": i18n.t("error.external_edit_failed")}

        with self._lock:
            if self._readonly():
                return self._readonly_result()
            obj = self._state.find(str(object_id))
            stack = self._stack
            if not isinstance(obj, ImageObject) or stack is None:
                return self._snapshot()
            stack.push(ImageReplaced(obj.id, obj.image_id, self._store.put(data), "edit.image"))
            snapshot = self._snapshot()

        _cleanup_session(source)
        return snapshot

    def straighten_table(self, object_id: str) -> dict[str, Any]:
        """把选中图片里的表格框线拉直。

        检测与重绘还没接进来，但接口形状先固定：锁内取字节 → 锁外计算 →
        锁内确认这张图没被换掉 → 压一条 ``ImageReplaced``。这样下一轮只改
        ``tablelines.straighten``，前端和撤销都不用再动。
        """
        with self._lock:
            if self._readonly():
                return self._readonly_result()
            obj = self._state.find(str(object_id))
            if not isinstance(obj, ImageObject):
                return {"ok": False, "message": i18n.t("error.invalid_argument", name="id")}
            data = self._store.get(obj.image_id)
            min_span = int(
                self._settings.get("table_min_span", settings.DEFAULT_APP["table_min_span"])
            )

        try:
            new_data, report = tablelines.straighten(data, min_span=min_span)
        except Exception as exc:
            logger.warning("表格框线处理失败: %s", exc)
            with self._lock:
                snapshot = self._snapshot()
            return {
                **snapshot,
                "ok": False,
                "message": i18n.t("error.table_lines_failed", reason=str(exc)),
            }

        if not report.applied:
            with self._lock:
                snapshot = self._snapshot()
            key = {
                "no_lines": "status.table_lines_none",
                "edge_too_close": "status.table_lines_edge",
            }.get(report.reason, "status.table_lines_pending")
            return {
                **snapshot,
                "ok": False,
                "message": i18n.t(key),
            }

        with self._lock:
            current = self._state.find(str(object_id))
            stack = self._stack
            if (
                not isinstance(current, ImageObject)
                or stack is None
                or current.image_id != obj.image_id
            ):
                return {
                    **self._snapshot(),
                    "ok": False,
                    "message": i18n.t("status.table_lines_stale"),
                }
            stack.push(
                ImageReplaced(
                    current.id,
                    current.image_id,
                    self._store.put(new_data),
                    "edit.table_lines",
                )
            )
            return {**self._snapshot(), "ok": True, "report": report.to_dict()}

    # ---- 预处理 ----

    def preprocess_pdf(self, source_mode: str = "other", source_path: str = "") -> dict[str, Any]:
        """选源文件、选目标文件，然后把黑白化丢进线程池。

        ``source_path`` 非空时直接用它当源文件（右键菜单「预处理」走这条），
        不需要先打开文档；``source_mode="current"`` 用当前打开的文档当源文件，
        省掉一次选文件。有未保存修改时拒绝：处理的是磁盘上的版本，不是内存里
        的编辑，跑完再打开结果就会「吃掉」那些改动。
        """
        if self._window is None:
            return {"ok": False, "reason": "unavailable", "message": i18n.t("error.unexpected")}

        with self._lock:
            current = self._doc.path if self._doc is not None else None
            readonly = bool(self._doc is not None and self._doc.readonly)
            dirty = bool(self._stack and self._stack.dirty)

        if source_path:
            source = Path(source_path)
            if not source.is_file():
                return {
                    "ok": False,
                    "message": i18n.t("error.pdf_open", name=source.name),
                }
        elif str(source_mode) == "current":
            if current is None:
                return {"ok": False, "message": i18n.t("error.no_document")}
            if readonly:
                return {"ok": False, "message": i18n.t("error.readonly_document")}
            if dirty:
                return {"ok": False, "reason": "dirty", "message": i18n.t("error.save_first")}
            source = current
        else:
            picked = _first_path(
                self._window.create_file_dialog(
                    webview.FileDialog.OPEN,
                    directory=(
                        str(current.parent) if current is not None else self._open_directory()
                    ),
                    file_types=(i18n.t("dialog.filter_pdf"), i18n.t("dialog.filter_all")),
                )
            )
            if not picked:
                return {"ok": False, "reason": "cancel"}
            source = Path(picked)

        target = _first_path(
            self._window.create_file_dialog(
                webview.FileDialog.SAVE,
                directory=str(source.parent),
                save_filename=f"{source.stem}-bw.pdf",
                file_types=(i18n.t("dialog.filter_pdf"),),
            )
        )
        if not target:
            return {"ok": False, "reason": "cancel"}

        task_id = self._new_task("preprocess")
        self._executor.submit(self._preprocess_worker, source, Path(target), task_id)
        return {"ok": True, "task": task_id}

    def _preprocess_worker(self, source: Path, target: Path, task_id: str) -> None:
        threshold = int(
            self._settings.get("preprocess_threshold", settings.DEFAULT_APP["preprocess_threshold"])
        )
        try:
            count = preprocess.process(
                source,
                target,
                threshold,
                lambda done, total: self._set_progress(task_id, done, total),
            )
        except AppError as exc:
            logger.warning("预处理失败 %s: %s", source, exc)
            self._finish_task(task_id, "error", str(exc))
            return
        except Exception:
            logger.exception("预处理失败 %s", source)
            self._finish_task(task_id, "error", i18n.t("error.unexpected"))
            return
        logger.info("预处理完成 %s -> %s（%s 张图）", source, target, count)
        self._finish_task(task_id, "ready", result={"path": str(target), "count": count})

    def _set_progress(self, task_id: str, done: int, total: int) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                task["progress"] = {"done": done, "total": total}

    # ---- 参考线 ----

    def update_reference(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._reference)
            if isinstance(values, dict):
                merged.update(values)
            try:
                settings.save_reference(merged)
                self._reference = settings.load_reference()
            except AppError as exc:
                logger.warning("保存参考线失败: %s", exc)
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            return self._snapshot()

    def update_align(self, values: dict[str, Any] | None = None) -> dict[str, Any]:
        """对齐线：结构同参考线，但只在移动吸附时用，平时不画出来。"""
        with self._lock:
            merged = dict(self._align)
            if isinstance(values, dict):
                merged.update(values)
            try:
                settings.save_align(merged)
                self._align = settings.load_align()
            except AppError as exc:
                logger.warning("保存对齐线失败: %s", exc)
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            return self._snapshot()

    # ---- 设置 ----

    def update_settings(self, patch: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._settings)
            if isinstance(patch, dict):
                merged.update(patch)
            try:
                settings.save_app(merged)
                self._settings = settings.load_app()
            except AppError as exc:
                logger.warning("保存设置失败: %s", exc)
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            # 只有动了日志三件套才重配日志：其余设置不该顺手把文件重开一遍。
            if isinstance(patch, dict) and any(str(key).startswith("log_") for key in patch):
                settings.apply_log_settings(self._settings)
            previous = i18n.current()
            i18n.set_language(self._settings["language"])
            if i18n.current() != previous:
                # 右键菜单的文案写在注册表里，语言变了要跟着换。
                shell_menu.refresh_labels()
            self._retitle()
            return self._snapshot()

    def shell_menu_status(self) -> dict[str, Any]:
        """资源管理器右键菜单两项的注册状态。以注册表为准，不读设置。"""
        try:
            return {"ok": True, **shell_menu.status()}
        except OSError as error:
            logger.warning("读取右键菜单状态失败: %s", error)
            return {"ok": False, "message": i18n.t("error.shell_menu_failed", reason=error)}

    def register_shell_menu(self, kind: str) -> dict[str, Any]:
        """注册一项右键菜单。``kind`` 是 ``open`` 或 ``preprocess``。"""
        return self._set_shell_menu(kind, True)

    def unregister_shell_menu(self, kind: str) -> dict[str, Any]:
        """注销一项右键菜单。"""
        return self._set_shell_menu(kind, False)

    def _set_shell_menu(self, kind: str, enabled: bool) -> dict[str, Any]:
        try:
            if enabled:
                shell_menu.register(str(kind))
            else:
                shell_menu.unregister(str(kind))
        except ValueError as error:  # 未知的 kind
            return {"ok": False, "message": i18n.t("error.invalid_argument", name=str(error))}
        except OSError as error:
            logger.warning("修改右键菜单失败 %s: %s", kind, error)
            return {"ok": False, "message": i18n.t("error.shell_menu_failed", reason=error)}
        return {"ok": True, **shell_menu.status()}

    def set_language(self, code: str) -> dict[str, Any]:
        return self.update_settings({"language": code})

    def complete_first_run(self, language: str) -> dict[str, Any]:
        """首次启动选完语言：语言落盘，外观按系统偏好定一次。"""
        with self._lock:
            merged = dict(self._settings)
            merged["language"] = str(language)
            merged["theme"] = theme_tool.system_theme()
            try:
                settings.save_app(merged)
                self._settings = settings.load_app()
            except AppError as exc:
                logger.warning("保存设置失败: %s", exc)
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            i18n.set_language(self._settings["language"])
            self._retitle()
            self.first_run = False
            return self._snapshot()

    def get_readme(self) -> dict[str, Any]:
        """当前语言的使用手册；没有这一份就退回英文。"""
        language = i18n.current()
        path = paths.PROGRAM_DIR / "docs" / "readme" / f"{language}.md"
        if not path.is_file():
            language = i18n.FALLBACK_LANGUAGE
            path = paths.PROGRAM_DIR / "docs" / "readme" / f"{language}.md"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        return {"language": language, "markdown": text}

    def preview_language(self, code: str) -> dict[str, Any]:
        """首次运行的语言下拉框：只换内存里的语言，不落盘。

        落盘会让「第一次运行」的判据（app.json 是否存在）提前成立，用户中途
        关掉窗口就再也看不到语言选择。
        """
        i18n.set_language(code)
        self._retitle()
        return {"ok": True, "language": i18n.current(), "strings": i18n.strings()}

    def set_data_dir(self, raw: str) -> dict[str, Any]:
        """记下新的数据目录：当场校验，下次启动把文件搬过去。

        校验放在这里而不是下次启动：失败必须立刻告诉用户，否则界面只会一直说
        「重启后生效」，重启之后什么也没发生。
        """
        try:
            target = paths.request_data_dir(str(raw), base=paths.DATA_DIR)
        except AppError as exc:
            return {**self._snapshot(), "ok": False, "message": str(exc)}
        except OSError as error:
            return {
                **self._snapshot(),
                "ok": False,
                "message": i18n.t("about.data_dir_failed", error=error),
            }
        if paths.pending_data_dir() is None:
            return {**self._snapshot(), "message": i18n.t("about.data_dir_same")}
        return {**self._snapshot(), "message": i18n.t("about.data_dir_saved", path=target)}

    def reset_data_dir(self) -> dict[str, Any]:
        """把数据目录恢复成默认位置。"""
        return self.set_data_dir(str(paths.DATA_DIR_DEFAULT))

    def restart_app(self) -> dict[str, Any]:
        """重启程序：先把结果送回网页，再关窗。

        数据目录的搬迁只在启动早期发生，所以改完目录必须真重启一次。有未保存的
        修改时拒绝：重启等于丢弃，得先让用户自己决定。
        """
        if self.dirty:
            return {
                **self._snapshot(),
                "ok": False,
                "message": i18n.t("about.data_dir_restart_dirty"),
            }
        self._restart_requested = True
        self._close_confirmed = True
        # 关窗放进定时器：调用方要能拿到返回值，否则「重启」看起来像卡住了。
        timer = threading.Timer(0.2, self._close_window)
        timer.daemon = True
        timer.start()
        return {"ok": True, "message": ""}

    def _close_window(self) -> None:
        if self._window is None:
            return
        try:
            self._window.destroy()
        except Exception as error:  # 窗口已经关了或平台不支持
            logger.debug("关闭窗口失败: %s", error)

    def reset_settings(self) -> dict[str, Any]:
        """把应用设置、参考线、快捷键全部恢复默认。

        界面语言可能跟着变，所以调用方拿回快照后还要重新取一次语言表。
        """
        with self._lock:
            try:
                settings.save_app(settings.default_app())
                settings.save_reference(dict(settings.DEFAULT_REFERENCE))
                settings.save_align(dict(settings.DEFAULT_ALIGN))
                self._settings = settings.load_app()
                self._reference = settings.load_reference()
                self._align = settings.load_align()
            except AppError as exc:
                logger.warning("重置设置失败: %s", exc)
                return {**self._snapshot(), "ok": False, "message": str(exc)}
            settings.apply_log_settings(self._settings)
            i18n.set_language(self._settings["language"])
            shell_menu.refresh_labels()
            self._retitle()
            return self._snapshot()

    # ---- 关闭 ----

    @property
    def close_confirmed(self) -> bool:
        return self._close_confirmed

    @property
    def restart_requested(self) -> bool:
        """窗口关掉之后是否要拉起一个新进程。"""
        return self._restart_requested

    def confirm_close(self) -> None:
        self._close_confirmed = True

    @property
    def dirty(self) -> bool:
        with self._lock:
            return bool(self._stack and self._stack.dirty)

    def request_close_prompt(self) -> None:
        if self._window is None:
            return
        self._executor.submit(self._ask_unsaved)

    def _ask_unsaved(self) -> None:
        try:
            self._window.evaluate_js(
                "window.host && window.host.askUnsaved && window.host.askUnsaved()"
            )
        except Exception:
            logger.exception("关闭询问失败")

    def answer_close(self, action: str) -> dict[str, Any]:
        if action in ("discard", "close"):
            self._close_confirmed = True
            if self._window is not None:
                self._window.destroy()
        elif action == "cancel":
            self._close_confirmed = False
        return {"ok": True}

    # ---- 内部 ----

    def _payload(self, obj: Any) -> dict[str, Any]:
        if isinstance(obj, TextObject):
            data = obj.to_dict()
            lines, height = textlayout.layout(obj.runs, obj.rect.w, obj.size_px, obj.line_height)
            # 屏幕与 PDF 用同一份排版：前端按这里下发的行/字段位置画，不再自己换行。
            data["h"] = height
            data["lines"] = [
                {
                    "baseline": line.baseline,
                    "runs": [[run.text, run.font, run.x, run.width] for run in line.runs],
                }
                for line in lines
            ]
            data["hex"] = palette.TEXT_COLORS.get(
                obj.color, palette.TEXT_COLORS[palette.DEFAULT_TEXT_COLOR]
            )
            return data
        if isinstance(obj, HighlightObject):
            data = obj.to_dict()
            data["hex"] = palette.HIGHLIGHT_COLORS.get(
                obj.color, palette.HIGHLIGHT_COLORS[palette.DEFAULT_HIGHLIGHT_COLOR]
            )
            return data

        data = obj.to_dict()
        if self._server is not None:
            data["thumb"] = self._server.image_url(obj.image_id, PREVIEW_PX)
            data["src"] = self._server.image_url(obj.image_id, CANVAS_PX)
        else:
            data["thumb"] = ""
            data["src"] = ""
        return data

    def _snapshot(self) -> dict[str, Any]:
        # 版本号在生成快照的那一刻分配。前端只认更大的 rev，晚到的旧回包自动作废。
        self._rev += 1
        doc = self._doc
        pages = [page.to_dict() for page in self._state.pages]
        objects = [self._payload(obj) for obj in self._state.objects]
        return {
            "ok": True,
            "rev": self._rev,
            "message": "",
            "version": version_module.version(),
            "first_run": self.first_run,
            "data_dir": str(paths.DATA_DIR),
            "data_dir_next": str(paths.pending_data_dir() or ""),
            "data_dir_default": str(paths.DATA_DIR_DEFAULT),
            "open_dir": str(self._settings.get("open_dir", "")),
            "open_dir_default": str(paths.PDFS_DIR),
            "data_dir_status": dict(paths.MIGRATION),
            "doc": {
                "path": str(doc.path) if doc else "",
                "name": doc.path.name if doc else "",
                "dirty": bool(self._stack and self._stack.dirty),
                "page_count": doc.page_count if doc else 0,
                "generation": self._generation,
                "can_save": doc is not None and not doc.readonly,
                "readonly": bool(doc is not None and doc.readonly),
            },
            "pages": pages,
            "objects": objects,
            "selection": list(self._state.selection),
            "history": {
                "can_undo": bool(self._stack and self._stack.can_undo),
                "can_redo": bool(self._stack and self._stack.can_redo),
                "label": self._stack.label if self._stack else "",
            },
            "language": i18n.current(),
            "languages": i18n.available(),
            "language_names": i18n.language_names(),
            "theme": self._settings.get("theme", "light"),
            "show_guides": bool(self._settings.get("show_guides", True)),
            "show_inspector": bool(self._settings.get("show_inspector", True)),
            "eight_handles": bool(self._settings.get("eight_handles", True)),
            "keybindings": dict(self._settings.get("keybindings") or {}),
            "reference": dict(self._reference),
            "align": dict(self._align),
            "palette": palette.palette_payload(),
            "fonts": [
                {"key": key, "css": font_table.css_name(key), "stack": font_table.stack(key)}
                for key in font_table.families()
            ],
            "defaults": {
                "text_font": str(self._settings.get("text_font", "msyh")),
                "text_size_px": int(self._settings.get("text_size_px", 14)),
                "text_color": str(self._settings.get("text_color", "blue")),
                "text_width_mm": float(self._settings.get("text_width_mm", 45.0)),
                "text_line_height": float(self._settings.get("text_line_height", 1.15)),
                "text_default": str(self._settings.get("text_default", "")),
                "highlight_height_px": int(self._settings.get("highlight_height_px", 15)),
                "highlight_color": str(self._settings.get("highlight_color", "yellow")),
                "table_min_span": settings.DEFAULT_APP["table_min_span"],
                "trim_threshold": settings.DEFAULT_APP["trim_threshold"],
            },
            "table_min_span": int(
                self._settings.get("table_min_span", settings.DEFAULT_APP["table_min_span"])
            ),
            "trim_threshold": int(
                self._settings.get("trim_threshold", settings.DEFAULT_APP["trim_threshold"])
            ),
            "limits": {
                "table_min_span": list(settings.TABLE_MIN_SPAN_RANGE),
                "trim_threshold": list(settings.TRIM_THRESHOLD_RANGE),
            },
            "undo_limit": int(self._settings.get("undo_limit", 100)),
            "log_level": str(self._settings.get("log_level", "INFO")),
            "log_cleanup": bool(self._settings.get("log_cleanup", True)),
            "log_retention_days": int(self._settings.get("log_retention_days", 30)),
            "backup_retention_days": int(self._settings.get("backup_retention_days", 30)),
        }

    def _new_task(self, label: str) -> str:
        with self._lock:
            self._task_seq += 1
            task_id = f"{label}-{self._task_seq}"
            self._tasks[task_id] = {
                "state": "running",
                "progress": {},
                "message": "",
                "label": label,
            }
            while len(self._tasks) > _TASK_HISTORY:
                self._tasks.pop(next(iter(self._tasks)))
            return task_id

    def _finish_task(
        self,
        task_id: str,
        state: str,
        message: str = "",
        result: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is not None:
                task["state"] = state
                task["message"] = message
                if result is not None:
                    task["result"] = result


def _cleanup_session(path: Path) -> None:
    """删掉本次外部编辑的临时目录。只碰 TEMP_DIR 下面自己建的那一层。"""
    try:
        parent = path.parent
        if parent.parent != paths.TEMP_DIR:
            return
        for item in parent.iterdir():
            item.unlink(missing_ok=True)
        parent.rmdir()
    except OSError:
        pass


def _sweep_temp(max_age_seconds: float = 86400.0) -> None:
    """清掉上次运行留下的编辑临时目录。只动 edit-* 且超过一天的。"""
    root = paths.TEMP_DIR
    if not root.is_dir():
        return
    now = time.time()
    for entry in root.glob("edit-*"):
        if not entry.is_dir():
            continue
        try:
            if now - entry.stat().st_mtime < max_age_seconds:
                continue
            for item in entry.iterdir():
                item.unlink(missing_ok=True)
            entry.rmdir()
        except OSError:
            continue


def _sweep_backups(directory: Path, retention_days: int) -> None:
    """清掉超过保留期的备份。删不掉的跳过，下次启动再试。"""
    try:
        removed = sweep_backups(directory, retention_days)
    except OSError:
        logger.warning("清理过期备份失败 %s", directory)
        return
    if removed:
        logger.info("已清理 %s 份过期备份", removed)


def _first_path(result: Any) -> str | None:
    """文件对话框有时返回 str，有时返回 list，统一成一个路径。"""
    if not result:
        return None
    if isinstance(result, (list, tuple)):
        return str(result[0]) if result else None
    return str(result)


#: 判断「位置/尺寸没变」的容差（pt）。前端把像素除以缩放比算回 pt，最后几位
#: 一定带浮点噪声；按精确相等比较会既拦错真实改动、又塞进一堆空撤销记录。
_RECT_EPSILON = 1e-6


def _same_rect(left: Rect, right: Rect) -> bool:
    """两个矩形是不是同一个（按容差比，见 ``_RECT_EPSILON``）。"""
    return all(
        math.isclose(a, b, rel_tol=0.0, abs_tol=_RECT_EPSILON)
        for a, b in ((left.x, right.x), (left.y, right.y), (left.w, right.w), (left.h, right.h))
    )


def _same_size(left: Rect, right: Rect) -> bool:
    """宽高是不是没变——移动与缩放靠它区分。"""
    return math.isclose(left.w, right.w, rel_tol=0.0, abs_tol=_RECT_EPSILON) and math.isclose(
        left.h, right.h, rel_tol=0.0, abs_tol=_RECT_EPSILON
    )


def _floats(values: Any) -> list[float]:
    """把前端传来的切分线夹到 (0,1) 并丢掉非法值。"""
    if not isinstance(values, (list, tuple)):
        return []
    result: list[float] = []
    for raw in values:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and 0.0 < value < 1.0:
            result.append(value)
    return result


def _float_of(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _float_between(value: Any, default: float, low: float, high: float) -> float:
    if value is None:
        return float(default)
    return min(max(_float_of(value, float(default)), low), high)


def _int_between(value: Any, default: int, low: int, high: int) -> int:
    if value is None:
        return int(default)
    return int(min(max(_float_of(value, float(default)), float(low)), float(high)))


def _page_index(value: Any, count: int) -> int:
    try:
        index = int(value)
    except (TypeError, ValueError):
        return 0
    return index if 0 <= index < count else 0
