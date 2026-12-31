"""编辑接口：选择、移动、删除、层级、撤销、切分、保存。"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import numpy as np
import pymupdf
import pytest


def _objects(instance):
    return instance.get_state()["objects"]


def test_select_filters_unknown(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.select([obj["id"], "nope"])
    assert snapshot["selection"] == [obj["id"]]


def test_select_keeps_only_one_page(editor, opened):
    """多选要画一个组框，跨页的对象没有共同坐标系，后端必须兜底截断。"""
    instance, _server = editor
    opened(images=1, pages=2)
    first = [o for o in _objects(instance) if o["page"] == 0][0]
    second = [o for o in _objects(instance) if o["page"] == 1][0]

    snapshot = instance.select([first["id"], second["id"]])
    assert snapshot["selection"] == [first["id"]]

    # 反过来的顺序以第二个页的 id 为准，规则一致
    snapshot = instance.select([second["id"], first["id"]])
    assert snapshot["selection"] == [second["id"]]


def test_snapshot_exposes_eight_handles(editor):
    instance, _server = editor
    assert instance.get_state()["eight_handles"] is True
    instance.update_settings({"eight_handles": False})
    assert instance.get_state()["eight_handles"] is False


def test_snapshot_exposes_image_processing_settings(editor):
    """两条图片处理设置要连当前值、出厂默认和范围一起下发，滑块才画得出来。"""
    instance, _server = editor
    data = instance.get_state()
    assert data["table_min_span"] == 170
    assert data["trim_threshold"] == 227
    assert data["defaults"]["table_min_span"] == 170
    assert data["defaults"]["trim_threshold"] == 227
    assert data["limits"]["table_min_span"] == [20, 340]
    assert data["limits"]["trim_threshold"] == [64, 255]

    instance.update_settings({"table_min_span": 999, "trim_threshold": 1})
    data = instance.get_state()
    assert data["table_min_span"] == 340
    assert data["trim_threshold"] == 64


def test_snapshot_exposes_a_font_stack_per_family(editor):
    """前端要拿到整条字体栈，不能只给主字体名。

    微软雅黑没有下标数字，浏览器自己去挑回退字体就会和落盘的字形分叉。
    """
    instance, _server = editor
    fonts = instance.get_state()["fonts"]
    assert fonts
    for item in fonts:
        assert item["stack"].startswith(f'"{item["css"]}"')
        assert item["stack"].endswith(("sans-serif", "serif"))


def test_commit_transform_moves(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 0, "x": 300, "y": 400, "w": 120, "h": 90}]
    )
    moved = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert moved["x"] == pytest.approx(300)
    assert snapshot["doc"]["dirty"] is True
    assert snapshot["history"]["can_undo"] is True


def test_commit_transform_allows_single_image_outside_page(editor, opened):
    """只选中一张图片时，允许把它留在页面外。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 0, "x": -5000, "y": -5000, "w": 120, "h": 90}]
    )
    moved = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert moved["x"] == pytest.approx(-5000)
    assert moved["y"] == pytest.approx(-5000)
    assert moved["w"] == pytest.approx(120)
    assert moved["h"] == pytest.approx(90)


def test_commit_transform_clamps_a_group_to_page(editor, opened):
    """多张图一起动仍然夹回页内，避免整组丢在页外。"""
    instance, _server = editor
    opened(images=2)
    images = [o for o in _objects(instance) if o["kind"] == "image"]
    payload = [
        {"id": obj["id"], "page": 0, "x": 5000, "y": 5000, "w": obj["w"], "h": obj["h"]}
        for obj in images
    ]

    snapshot = instance.commit_transform(payload)

    for obj in images:
        moved = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
        assert moved["x"] + moved["w"] <= 595.5
        assert moved["y"] + moved["h"] <= 842.5


def test_commit_transform_rejects_garbage(editor, opened):
    instance, _server = editor
    opened()
    before = _objects(instance)
    bad_payloads = [
        [],
        [{"id": "nope"}],
        [{"id": before[0]["id"], "x": "a", "y": 0, "w": 1, "h": 1}],
        [{"id": before[0]["id"], "x": 0, "y": 0, "w": 0, "h": 0}],
        [None],
        None,
    ]
    for payload in bad_payloads:
        assert instance.commit_transform(payload)["ok"] is True

    after = _objects(instance)
    assert [o["id"] for o in after] == [o["id"] for o in before]
    assert instance.get_state()["history"]["can_undo"] is False


def test_cross_page_move(editor, opened):
    instance, _server = editor
    opened(pages=2)
    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 1, "x": 100, "y": 100, "w": 100, "h": 80}]
    )
    moved = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert moved["page"] == 1


def test_delete_then_undo(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    assert instance.delete_objects([obj["id"]])["objects"] == []
    assert [o["id"] for o in instance.undo()["objects"]] == [obj["id"]]


def test_reorder_front_and_back(editor, opened):
    instance, _server = editor
    opened(images=2)
    first, second = _objects(instance)[:2]

    snapshot = instance.reorder_objects([first["id"]], "front")
    z = {o["id"]: o["z"] for o in snapshot["objects"]}
    assert z[first["id"]] > z[second["id"]]

    snapshot = instance.reorder_objects([first["id"]], "back")
    z = {o["id"]: o["z"] for o in snapshot["objects"]}
    assert z[first["id"]] < z[second["id"]]


def test_split_produces_four_cells(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.split_object(obj["id"], [0.5], [0.5])
    assert len(snapshot["objects"]) == 4
    assert all(o["id"] != obj["id"] for o in snapshot["objects"])


def test_thin_split_piece_can_still_be_moved(editor, tmp_path):
    """切出来的细条比 MIN_SIZE 还薄，但它必须还能移动。

    回归：``commit_transform`` 把 MIN_SIZE 也套在**纯移动**上。一张 10pt 高的横条
    竖着切三份，每份只有 3.4pt，拖动时后端把这次移动当「尺寸过小」丢掉、回一份旧
    快照，前端按旧坐标重排——表现就是「一松手图就弹回原位」。
    """
    instance, _server = editor
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    pix = pymupdf.Pixmap(pymupdf.csRGB, 400, 20, bytes((0, 128, 0)) * (400 * 20), False)
    page.insert_image(pymupdf.Rect(100, 100, 300, 110), pixmap=pix)
    path = tmp_path / "thin.pdf"
    doc.save(str(path))
    doc.close()

    started = instance.open_path(str(path), force=True)
    assert started["ok"] is True
    deadline = time.time() + 5
    while time.time() < deadline:
        if instance.poll_task(started["task"]).get("state") != "running":
            break
        time.sleep(0.02)
    assert instance.load_page(0, 96)["ok"] is True

    original = _objects(instance)[0]
    snapshot = instance.split_object(original["id"], [], [1 / 3, 2 / 3])
    pieces = sorted((o for o in snapshot["objects"] if o["kind"] == "image"), key=lambda o: o["y"])
    assert len(pieces) == 3
    third = pieces[2]
    assert third["h"] < 4  # 前提：这一块确实比 MIN_SIZE 薄

    instance.delete_objects([pieces[1]["id"]])
    moved = instance.commit_transform(
        [
            {
                "id": third["id"],
                "page": 0,
                "x": third["x"] + 40,
                "y": third["y"] - 25,
                "w": third["w"],
                "h": third["h"],
            }
        ],
        [third["id"]],
    )
    after = [o for o in moved["objects"] if o["id"] == third["id"]][0]
    assert after["x"] == pytest.approx(third["x"] + 40)
    assert after["y"] == pytest.approx(third["y"] - 25)


def test_resize_below_min_size_is_still_rejected(editor, opened):
    """尺寸真被改小时仍然要拦：MIN_SIZE 只是不该管「纯移动」。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 0, "x": obj["x"], "y": obj["y"], "w": 1, "h": 1}],
        [obj["id"]],
    )
    after = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert after["w"] == pytest.approx(obj["w"])
    assert after["h"] == pytest.approx(obj["h"])


def test_keep_cell_is_explicit(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.keep_cell(obj["id"], [0.5], [0.5], 1, 1)
    assert len(snapshot["objects"]) == 1
    kept = snapshot["objects"][0]
    assert kept["x"] == pytest.approx(obj["x"] + obj["w"] / 2)
    assert kept["y"] == pytest.approx(obj["y"] + obj["h"] / 2)


def test_keep_cell_out_of_range_is_noop(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    before = _objects(instance)
    snapshot = instance.keep_cell(obj["id"], [0.5], [0.5], 9, 9)
    assert [o["id"] for o in snapshot["objects"]] == [o["id"] for o in before]


def test_punch_whitens_original_and_extracts_piece(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.punch_cell(obj["id"], [0.5], [0.5], 0, 0)

    ids = [o["id"] for o in snapshot["objects"]]
    assert obj["id"] in ids
    assert len(ids) == 2  # 原图 + 抠出来的一块，没有白色叠层
    kept = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert kept["image"] != obj["image"]  # 原图被换成挖过洞的版本
    assert len(snapshot["selection"]) == 1


def test_repeated_punch_does_not_duplicate_ids_or_selection(editor, opened):
    """同一张原图连续提取：对象 id 必须唯一，选择只能落到新抠出来的那一块。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]

    first = instance.punch_cell(obj["id"], [0.5], [0.5], 0, 0)
    first_piece = [o for o in first["objects"] if o["id"] != obj["id"]][0]
    assert first["selection"] == [first_piece["id"]]

    # 换一条切线，但行列号仍是 (0, 0)：派生 id 和第一次完全相同
    second = instance.punch_cell(obj["id"], [0.4], [0.5], 0, 0)
    ids = [o["id"] for o in second["objects"]]
    assert len(ids) == len(set(ids))
    assert len(second["selection"]) == 1
    assert second["selection"][0] in ids


def test_undo_redo_after_split(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.split_object(obj["id"], [0.5], [0.5])
    assert [o["id"] for o in instance.undo()["objects"]] == [obj["id"]]
    assert len(instance.redo()["objects"]) == 4


def test_merge_images_combines_the_selection(editor, opened):
    """两张图变一张：矩形取并集，像素取最高密度，选择落到结果上。"""
    instance, _server = editor
    opened(images=2)
    images = [o for o in _objects(instance) if o["kind"] == "image"]
    assert len(images) == 2

    snapshot = instance.merge_images([o["id"] for o in images])

    assert snapshot["ok"] is True
    assert snapshot["count"] == 2
    merged = [o for o in snapshot["objects"] if o["kind"] == "image"]
    assert len(merged) == 1
    assert snapshot["selection"] == [merged[0]["id"]]
    assert merged[0]["x"] == pytest.approx(100)
    assert merged[0]["w"] == pytest.approx(320)
    # 第二张 60px / 200pt = 0.3 px/pt 是最高密度；并集 320×150pt → 96×45px
    assert snapshot["report"]["width"] == 96
    assert snapshot["report"]["height"] == 45

    restored = instance.undo()
    assert len([o for o in restored["objects"] if o["kind"] == "image"]) == 2
    # 合并后的 id 已经不存在，撤销后要把它从选择里清掉
    assert restored["selection"] == []


def test_merge_images_rejects_mixed_selection(editor, opened):
    instance, _server = editor
    opened()
    image = _objects(instance)[0]
    created = instance.create_text(page=0, x=50, y=50)["created"]

    snapshot = instance.merge_images([image["id"], created])

    assert snapshot["ok"] is False
    assert len([o for o in snapshot["objects"] if o["kind"] == "image"]) == 1
    assert len([o for o in snapshot["objects"] if o["kind"] == "text"]) == 1


def test_create_text_uses_default_text(editor, opened):
    instance, _server = editor
    opened()
    instance.update_settings({"text_default": "默认文字"})

    created = instance.create_text(page=0, x=50, y=50)["created"]
    obj = [o for o in _objects(instance) if o["id"] == created][0]
    text = "".join(run[0] for line in obj["lines"] for run in line["runs"])
    assert text == "默认文字"


def test_create_text_can_skip_default_text(editor, opened):
    """按住 Ctrl 新建时传空字符串，不能再用设置里的默认文本。"""
    instance, _server = editor
    opened()
    instance.update_settings({"text_default": "默认文字"})

    created = instance.create_text(page=0, x=50, y=50, text="")["created"]
    obj = [o for o in _objects(instance) if o["id"] == created][0]
    text = "".join(run[0] for line in obj["lines"] for run in line["runs"])
    assert text == ""


def test_set_text_font_keeps_unsupported_glyphs(editor, opened):
    """换 Times 时只换它有的字形，汉字保留原来的宋体。"""
    instance, _server = editor
    opened()
    created = instance.create_text(page=0, x=50, y=50, text="中文abc", style={"font": "simsun"})[
        "created"
    ]

    snapshot = instance.set_text_font(created, "times")

    assert snapshot["ok"] is True
    assert snapshot["changed"] is True
    obj = [o for o in _objects(instance) if o["id"] == created][0]
    runs = [tuple(run) for run in obj["runs"]]
    assert ("中文", "simsun") in runs
    assert ("abc", "times") in runs


def test_set_text_font_is_noop_when_nothing_can_change(editor, opened):
    instance, _server = editor
    opened()
    created = instance.create_text(page=0, x=50, y=50, text="中文", style={"font": "simsun"})[
        "created"
    ]

    snapshot = instance.set_text_font(created, "times")

    assert snapshot["ok"] is True
    assert snapshot["changed"] is False
    obj = [o for o in _objects(instance) if o["id"] == created][0]
    assert obj["runs"] == [["中文", "simsun"]]


def test_retarget_runs_splits_without_touching_the_document(editor):
    instance, _server = editor
    result = instance.retarget_runs("times", [["中文abc", "simsun"]])
    assert result["ok"] is True
    assert result["font"] == "times"
    assert result["runs"] == [["中文", "simsun"], ["abc", "times"]]


def test_update_text_drops_a_box_left_at_the_default_text(editor, opened):
    """编辑完还是默认文本：这个框只是占位，提交时就该消失。"""
    instance, _server = editor
    opened()
    instance.update_settings({"text_default": "默认文字"})
    created = instance.create_text(page=0, x=50, y=50)["created"]

    snapshot = instance.update_text(created, [["默认文字", "msyh"]], None, True)

    assert all(obj["id"] != created for obj in snapshot["objects"])


def test_update_text_keeps_a_box_that_was_actually_edited(editor, opened):
    instance, _server = editor
    opened()
    instance.update_settings({"text_default": "默认文字"})
    created = instance.create_text(page=0, x=50, y=50)["created"]

    snapshot = instance.update_text(created, [["换了内容", "msyh"]], None, True)

    kept = [obj for obj in snapshot["objects"] if obj["id"] == created]
    assert len(kept) == 1
    assert kept[0]["lines"][0]["runs"][0][0] == "换了内容"


def test_style_update_keeps_a_box_with_the_default_text(editor, opened):
    """只改样式时不能按「还是默认文本」删掉：换个颜色框就没了，太吓人。"""
    instance, _server = editor
    opened()
    instance.update_settings({"text_default": "默认文字"})
    created = instance.create_text(page=0, x=50, y=50)["created"]

    snapshot = instance.update_text(created, [["默认文字", "msyh"]], {"color": "red"})

    assert any(obj["id"] == created for obj in snapshot["objects"])


def test_text_created_on_an_unloaded_page_is_saved(editor, pdf_factory, tmp_path):
    """一页都没装载就在第 2 页建框：保存不能因为「这页没装载」把它整页跳过。

    保存只处理装载过的页（否则会把没装载页上已有的文本框擦掉），所以新建对象
    之前必须先把这一页装载进来。
    """
    instance, _server = editor
    path = pdf_factory("unloaded.pdf", pages=2)
    started = instance.open_path(str(path), force=True)
    deadline = time.time() + 5
    while time.time() < deadline:
        if instance.poll_task(started["task"])["state"] != "running":
            break
        time.sleep(0.02)

    created = instance.create_text(page=1, x=50, y=50, text="没装载的页")["created"]
    assert created

    target = tmp_path / "out.pdf"
    result = instance.save_document(str(target))
    assert result["ok"] is True, result

    doc = pymupdf.open(target)
    try:
        assert "没装载的页" in doc[1].get_text().replace("\xa0", " ")
        # 第 1 页没被动过
        assert "Hello text layer 1" in doc[0].get_text()
        assert "Hello text layer 2" in doc[1].get_text()
    finally:
        doc.close()


def test_save_keeps_text_on_pages_that_were_never_loaded(editor, pdf_factory, tmp_path):
    """整条链路的回归：没滚到过的页，保存后它的文本框不能消失。

    打开文档时只有视口附近的页会装载。以前保存对每一页都先撤覆盖层再按模型
    重画，没装载的页撤掉就画不回来——用户看到的是「保存之后某一页的文字没了」。
    """
    instance, _server = editor
    path = pdf_factory("two-pages.pdf", pages=2)

    def reopen():
        started = instance.open_path(str(path), force=True)
        deadline = time.time() + 5
        while time.time() < deadline:
            if instance.poll_task(started["task"])["state"] != "running":
                return
            time.sleep(0.02)

    # 先在第 2 页留一个文本框，保存（模拟上一次编辑的结果）
    reopen()
    instance.load_page(1, 96)
    created = instance.create_text(page=1, x=50, y=50, text="第二页的笔记")["created"]
    assert created
    assert instance.save_document(str(path))["ok"] is True

    # 重新打开，只装载第 1 页（用户没滚到第 2 页），再保存一次
    reopen()
    assert instance.load_page(0, 96)["ok"] is True
    assert instance.save_document(str(path))["ok"] is True

    doc = pymupdf.open(path)
    try:
        assert "第二页的笔记" in doc[1].get_text().replace("\xa0", " ")
    finally:
        doc.close()


def test_merged_image_is_saved_as_one_image(editor, opened):
    """保存时原图按墓碑表擦掉，只插回合并后的那一张。"""
    instance, _server = editor
    path = opened(images=2)
    ids = [o["id"] for o in _objects(instance) if o["kind"] == "image"]

    assert instance.merge_images(ids)["ok"] is True
    before = instance.get_state()
    assert instance.save_document()["ok"] is True
    after = instance.get_state()

    # 张数对得上，保存后走的是「重定基线」而不是整份重建
    assert after["doc"]["generation"] == before["doc"]["generation"]
    assert len([o for o in after["objects"] if o["kind"] == "image"]) == 1

    out = pymupdf.open(path)
    assert len(out[0].get_image_info(xrefs=True)) == 1
    assert "Hello text layer" in out[0].get_text()
    out.close()


def test_save_keeps_history_and_marks_saved(editor, opened):
    instance, _server = editor
    path = opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 400, "y": 500, "w": 120, "h": 90}])

    result = instance.save_document()
    assert result["ok"] is True
    assert result["replaced"] == 1

    snapshot = instance.get_state()
    assert snapshot["doc"]["dirty"] is False
    # 保存不再重新加载，撤销历史要留着
    assert snapshot["history"]["can_undo"] is True
    assert snapshot["doc"]["page_count"] == 1

    out = pymupdf.open(path)
    assert "Hello text layer" in out[0].get_text()
    bbox = out[0].get_image_info(xrefs=True)[0]["bbox"]
    assert bbox[0] == pytest.approx(400, abs=1)
    assert bbox[1] == pytest.approx(500, abs=1)
    out.close()


def test_save_does_not_reload_pages(editor, opened):
    """保存后页面 DOM 不重建：generation 不变，对象原样留着。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 300, "y": 200, "w": 100, "h": 80}])
    before = instance.get_state()

    assert instance.save_document()["ok"] is True
    after = instance.get_state()

    assert after["doc"]["generation"] == before["doc"]["generation"]
    assert [o["id"] for o in after["objects"]] == [o["id"] for o in before["objects"]]


def test_saving_twice_does_not_duplicate_images(editor, opened):
    """重定基线后 src_rect 必须跟着刷新，否则第二次保存会叠图。"""
    instance, _server = editor
    path = opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 300, "y": 200, "w": 100, "h": 80}])
    assert instance.save_document()["ok"] is True

    moved = _objects(instance)[0]
    instance.commit_transform(
        [{"id": moved["id"], "page": 0, "x": 120, "y": 140, "w": 100, "h": 80}]
    )
    assert instance.save_document()["ok"] is True

    out = pymupdf.open(path)
    assert len(out[0].get_image_info(xrefs=True)) == 1
    out.close()


def test_reload_document_needs_confirm_when_dirty(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 200, "y": 200, "w": 100, "h": 80}])

    blocked = instance.reload_document()
    assert blocked["ok"] is False
    assert blocked["needs_confirm"] is True

    snapshot = instance.reload_document(True)
    assert snapshot["ok"] is True
    assert snapshot["doc"]["dirty"] is False
    assert len(snapshot["objects"]) == 0  # 重新加载后要等页面装载才会重新抽图


def test_close_document_returns_to_empty_state(editor, opened):
    instance, _server = editor
    opened()

    snapshot = instance.close_document()

    assert snapshot["ok"] is True
    assert snapshot["doc"]["page_count"] == 0
    assert snapshot["doc"]["path"] == ""
    assert snapshot["doc"]["can_save"] is False
    assert snapshot["pages"] == []
    assert snapshot["objects"] == []
    assert snapshot["history"]["can_undo"] is False


def test_close_document_needs_confirm_when_dirty(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 200, "y": 200, "w": 100, "h": 80}])

    blocked = instance.close_document()
    assert blocked["ok"] is False
    assert blocked["needs_confirm"] is True
    assert blocked["doc"]["page_count"] == 1  # 还没关

    snapshot = instance.close_document(True)
    assert snapshot["ok"] is True
    assert snapshot["doc"]["page_count"] == 0
    assert snapshot["objects"] == []


def test_save_refuses_read_only_file(editor, opened):
    instance, _server = editor
    path = opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 400, "y": 500, "w": 120, "h": 90}])

    os.chmod(path, stat.S_IREAD)
    try:
        result = instance.save_document()
        assert result["ok"] is False
        assert "只读" in result["message"]
        # 拒绝保存不能把文档弄丢
        assert instance.get_state()["doc"]["dirty"] is True
        assert len(instance.get_state()["objects"]) == 1
    finally:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def test_save_failure_keeps_edits_and_handle(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 400, "y": 500, "w": 120, "h": 90}])

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    result = instance.save_document()

    assert result["ok"] is False
    snapshot = instance.get_state()
    # 文件没动，编辑必须还在，句柄也必须接回来
    assert snapshot["doc"]["page_count"] == 1
    moved = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert moved["x"] == pytest.approx(400)
    assert snapshot["doc"]["dirty"] is True


def test_save_as_switches_baseline(editor, opened, tmp_path):
    instance, _server = editor
    opened()
    target = tmp_path / "copy.pdf"

    result = instance.save_document(str(target))

    assert result["ok"] is True
    assert target.is_file()
    assert instance.get_state()["doc"]["path"] == str(target)
    assert instance.get_state()["doc"]["dirty"] is False


def test_update_align_keeps_reference_untouched(editor, opened):
    instance, _server = editor
    opened()
    snapshot = instance.update_align({"left_mm": "85, 10"})
    assert snapshot["align"]["left_mm"] == [10.0, 85.0]
    assert snapshot["reference"]["left_mm"] == [10.0]


def test_in_place_save_writes_the_backup_into_the_data_dir(editor, opened):
    from app import paths

    instance, _server = editor
    path = opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 400, "y": 500, "w": 120, "h": 90}])

    assert instance.save_document()["ok"] is True

    backups = list(paths.backup_dir().glob("*.bak.pdf"))
    assert len(backups) == 1
    assert backups[0].parent == paths.backup_dir()
    # 源文件旁边不该再留备份
    assert list(path.parent.glob("*.bak.pdf")) == []


def test_backup_files_cannot_be_opened(editor, opened):
    """备份是只读快照，打开它等于对着副本改，原件反而不知道在哪。"""
    import shutil

    from app import paths

    instance, _server = editor
    source = opened()
    backup = paths.backup_dir() / "20260101-sample.bak.pdf"
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, backup)

    result = instance.open_path(str(backup))

    assert result["ok"] is False
    assert result["reason"] == "backup"
    assert result["message"]


def test_startup_sweeps_expired_backups(temp_config):
    from app import paths
    from app.ui.web.api import EditorApi

    root = paths.backup_dir()
    root.mkdir(parents=True, exist_ok=True)
    stale = root / "old.bak.pdf"
    stale.write_bytes(b"x")
    stamp = time.time() - 40 * 86400
    os.utime(stale, (stamp, stamp))

    instance = EditorApi()
    try:
        assert not stale.exists()
    finally:
        instance.shutdown()


def test_export_pages_writes_subset(editor, opened, tmp_path):
    instance, _server = editor
    opened(pages=3, images=0, text="page")

    target = tmp_path / "two.pdf"
    result = instance.export_pages("1,3", str(target))

    assert result["ok"] is True
    assert result["pages"] == 2
    out = pymupdf.open(target)
    assert out.page_count == 2
    out.close()


def test_export_pages_requires_clean_document(editor, opened, tmp_path):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 10, "y": 10, "w": 50, "h": 50}])

    result = instance.export_pages("1", str(tmp_path / "x.pdf"))
    assert result["ok"] is False
    assert "保存" in result["message"]


def test_export_pages_rejects_bad_range(editor, opened, tmp_path):
    instance, _server = editor
    opened()
    result = instance.export_pages("99-120", str(tmp_path / "x.pdf"))
    assert result["ok"] is False


def test_paste_image_uses_clipboard(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    png = pymupdf.Pixmap(pymupdf.csRGB, 20, 10, b"\x00\xff\x00" * 200, False).tobytes("png")
    monkeypatch.setattr("app.ui.web.api.clipboard.read_image", lambda: png)

    snapshot = instance.paste_image(0)

    assert snapshot["ok"] is True
    assert len(snapshot["objects"]) == 2
    assert len(snapshot["selection"]) == 1
    assert snapshot["doc"]["dirty"] is True


def test_paste_image_without_clipboard(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    monkeypatch.setattr("app.ui.web.api.clipboard.read_image", lambda: None)

    snapshot = instance.paste_image(0)

    assert snapshot["ok"] is False
    assert len(snapshot["objects"]) == 1


def test_trim_images_crops_white_border_and_keeps_position(editor, opened, monkeypatch):
    instance, _server = editor
    opened()

    image = np.full((40, 60, 3), 255, dtype=np.uint8)
    image[10:30, 20:40] = (10, 20, 30)
    pix = pymupdf.Pixmap(pymupdf.csRGB, 60, 40, np.ascontiguousarray(image).tobytes(), False)
    png = pix.tobytes("png")
    monkeypatch.setattr("app.ui.web.api.clipboard.read_image", lambda: png)

    pasted = instance.paste_image(0)
    obj = [o for o in pasted["objects"] if o["kind"] == "image"][-1]
    before = dict(obj)

    snapshot = instance.trim_images([obj["id"]])

    assert snapshot["ok"] is True
    assert snapshot["count"] == 1
    after = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    # 内容框是 (20,10)-(40,30)，占原图 1/3 × 1/2
    assert after["x"] == pytest.approx(before["x"] + before["w"] / 3)
    assert after["y"] == pytest.approx(before["y"] + before["h"] / 4)
    assert after["w"] == pytest.approx(before["w"] / 3)
    assert after["h"] == pytest.approx(before["h"] / 2)
    cropped = pymupdf.Pixmap(instance.store.get(after["image"]))
    assert (cropped.width, cropped.height) == (20, 20)

    restored = [o for o in instance.undo()["objects"] if o["id"] == obj["id"]][0]
    assert restored["x"] == pytest.approx(before["x"])
    assert restored["y"] == pytest.approx(before["y"])
    assert restored["w"] == pytest.approx(before["w"])
    assert restored["h"] == pytest.approx(before["h"])


def test_trim_images_without_white_border_is_noop(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]

    snapshot = instance.trim_images([obj["id"]])

    assert snapshot["ok"] is False
    assert snapshot["objects"] == _objects(instance)
    assert snapshot["history"]["can_undo"] is False


def test_trim_images_handles_several_images_in_one_undo(editor, opened, monkeypatch):
    instance, _server = editor
    opened()

    image = np.full((20, 30, 3), 255, dtype=np.uint8)
    image[5:15, 10:20] = (10, 20, 30)
    pix = pymupdf.Pixmap(pymupdf.csRGB, 30, 20, np.ascontiguousarray(image).tobytes(), False)
    png = pix.tobytes("png")
    monkeypatch.setattr("app.ui.web.api.clipboard.read_image", lambda: png)

    first = instance.paste_image(0)["selection"][0]
    second = instance.paste_image(0)["selection"][0]

    snapshot = instance.trim_images([first, second])

    assert snapshot["ok"] is True
    assert snapshot["count"] == 2
    trimmed = {o["id"]: o for o in snapshot["objects"]}
    assert trimmed[first]["w"] == pytest.approx(trimmed[second]["w"])
    assert trimmed[first]["h"] == pytest.approx(trimmed[second]["h"])

    restored = {o["id"]: o for o in instance.undo()["objects"]}
    assert restored[first]["w"] > trimmed[first]["w"]
    assert restored[second]["h"] > trimmed[second]["h"]


def test_external_edit_roundtrip(editor, opened, monkeypatch, tmp_path):
    from app import paths

    instance, _server = editor
    opened()
    monkeypatch.setattr("app.ui.web.api.opener.open_external", lambda path: True)
    monkeypatch.setattr(paths, "TEMP_DIR", tmp_path / "temp")

    obj = _objects(instance)[0]
    opened_result = instance.edit_external(obj["id"])
    assert opened_result["ok"] is True
    temp = Path(opened_result["path"])
    assert temp.is_file()

    # 换成另一张图（尺寸也变了），显示矩形应保持不变
    new_png = pymupdf.Pixmap(pymupdf.csRGB, 60, 40, b"\xff\x00\xff" * 2400, False).tobytes("png")
    temp.write_bytes(new_png)

    snapshot = instance.replace_image(obj["id"], str(temp))
    changed = [o for o in snapshot["objects"] if o["id"] == obj["id"]][0]
    assert changed["image"] != obj["image"]
    assert changed["w"] == pytest.approx(obj["w"])
    assert not temp.exists()  # 临时目录已清理


def test_external_edit_rejects_garbage(editor, opened, monkeypatch, tmp_path):
    from app import paths

    instance, _server = editor
    opened()
    monkeypatch.setattr("app.ui.web.api.opener.open_external", lambda path: True)
    monkeypatch.setattr(paths, "TEMP_DIR", tmp_path / "temp")
    obj = _objects(instance)[0]
    opened_result = instance.edit_external(obj["id"])

    bad = Path(opened_result["path"])
    bad.write_bytes(b"not an image")
    result = instance.replace_image(obj["id"], str(bad))

    assert result["ok"] is False


def test_reference_settings_persist(editor, opened):
    instance, _server = editor
    opened()
    snapshot = instance.update_reference({"left_mm": [20], "right_mm": [15]})
    assert snapshot["reference"]["left_mm"] == [pytest.approx(20)]
    assert snapshot["reference"]["right_mm"] == [pytest.approx(15)]


def test_show_guides_toggle(editor, opened):
    instance, _server = editor
    opened()
    assert instance.get_state()["show_guides"] is True
    snapshot = instance.update_settings({"show_guides": False})
    assert snapshot["show_guides"] is False


def test_closing_handler_blocks_when_dirty(editor, opened):
    from app.ui.web.app import _make_closing_handler

    instance, _server = editor
    opened()
    handler = _make_closing_handler(instance)
    assert handler() is True  # 干净，直接放行

    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 10, "y": 10, "w": 60, "h": 40}])
    assert handler() is False  # 脏，拦下来

    instance.confirm_close()
    assert handler() is True


def test_answer_close_cancel_resets(editor):
    instance, _server = editor
    instance.confirm_close()
    assert instance.close_confirmed is True
    instance.answer_close("cancel")
    assert instance.close_confirmed is False


# ---------- 数据目录与重启 ----------


def test_snapshot_reports_the_migration_status(editor):
    instance, _server = editor
    status = instance.get_state()["data_dir_status"]
    assert status["status"] in {"none", "same", "nested", "done", "failed"}


def test_set_data_dir_refuses_a_nested_folder(editor):
    """把数据目录放进当前目录里面永远搬不成，接口层要直接拒绝而不是返回成功。"""
    from app import paths

    instance, _server = editor
    current = paths.read_data_dir()

    result = instance.set_data_dir(str(current / "sub"))

    assert result["ok"] is False
    assert result["message"]
    assert instance.get_state()["data_dir_next"] == ""


def test_set_data_dir_records_a_pending_target(editor, tmp_path, monkeypatch):
    from app import paths

    monkeypatch.setattr(paths, "DATA_PENDING", tmp_path / "data-dir.pending")
    instance, _server = editor

    result = instance.set_data_dir(str(tmp_path / "moved"))

    assert result["ok"] is True
    assert instance.get_state()["data_dir_next"] == str(tmp_path / "moved" / paths.PROJECT)
    assert (tmp_path / "moved" / paths.PROJECT).is_dir()


def test_restart_marks_the_process_for_relaunch(editor):
    instance, _server = editor
    result = instance.restart_app()
    assert result["ok"] is True
    assert instance.restart_requested is True


def test_restart_is_refused_while_dirty(editor, opened):
    """重启等于丢弃未保存的修改，有脏数据时必须先拦下。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 10, "y": 10, "w": 60, "h": 40}])

    result = instance.restart_app()

    assert result["ok"] is False
    assert result["message"]
    assert instance.restart_requested is False


def test_preprocess_worker_finishes_task(editor, pdf_factory, tmp_path):
    instance, _server = editor
    source = pdf_factory("scan.pdf")
    target = tmp_path / "bw.pdf"

    task_id = instance._new_task("preprocess")  # noqa: SLF001
    instance._preprocess_worker(source, target, task_id)  # noqa: SLF001

    status = instance.poll_task(task_id)
    assert status["state"] == "ready"
    assert status["result"]["count"] == 1
    assert target.is_file()


class _StubWindow:
    """只回答文件对话框，其余窗口能力一概不用。"""

    def __init__(self, picked: str | None) -> None:
        self._picked = picked
        self.kwargs = {}

    def create_file_dialog(self, *args, **kwargs):
        self.kwargs = kwargs
        return self._picked

    def set_title(self, _title: str) -> None:
        pass


def test_browse_pdf_uses_the_configured_open_dir(editor, tmp_path):
    instance, _server = editor
    target = tmp_path / "docs"
    target.mkdir()
    instance.update_settings({"open_dir": str(target)})
    window = _StubWindow(None)
    instance._window = window  # noqa: SLF001

    assert instance.browse_pdf() is None
    assert window.kwargs["directory"] == str(target)


def test_browse_pdf_falls_back_to_the_pdfs_folder(editor):
    from app import paths

    instance, _server = editor
    instance.update_settings({"open_dir": ""})
    window = _StubWindow(None)
    instance._window = window  # noqa: SLF001

    assert instance.browse_pdf() is None
    assert window.kwargs["directory"] == str(paths.ensure_pdfs_dir())


def test_preprocess_current_uses_the_open_document(editor, opened, tmp_path, wait):
    instance, _server = editor
    source = opened()
    target = tmp_path / "bw.pdf"
    instance._window = _StubWindow(str(target))  # noqa: SLF001

    started = instance.preprocess_pdf("current")
    assert started["ok"] is True
    status = wait(instance, started["task"])
    assert status["state"] == "ready"
    assert Path(status["result"]["path"]) == target
    assert target.is_file()
    assert source.is_file()


def test_preprocess_current_refuses_unsaved_changes(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.commit_transform([{"id": obj["id"], "page": 0, "x": 120, "y": 120, "w": 80, "h": 60}])
    instance._window = _StubWindow("unused.pdf")  # noqa: SLF001

    result = instance.preprocess_pdf("current")
    assert result["ok"] is False
    assert result["reason"] == "dirty"


def test_preprocess_current_needs_a_document(editor):
    instance, _server = editor
    instance._window = _StubWindow("unused.pdf")  # noqa: SLF001
    result = instance.preprocess_pdf("current")
    assert result["ok"] is False
    assert "文档" in result["message"]


def test_preprocess_with_source_path_needs_no_open_document(editor, pdf_factory, tmp_path, wait):
    """右键菜单「预处理」：实例是空的，直接处理传进来的文件。"""
    instance, _server = editor
    source = pdf_factory("raw.pdf")
    target = tmp_path / "bw.pdf"
    instance._window = _StubWindow(str(target))  # noqa: SLF001

    started = instance.preprocess_pdf("other", str(source))
    assert started["ok"] is True
    status = wait(instance, started["task"])
    assert status["state"] == "ready"
    assert target.is_file()
    # 源文件没有被打开，界面还是空实例。
    assert instance.get_state()["doc"]["path"] == ""


def test_preprocess_with_missing_source_path_reports_error(editor, tmp_path):
    instance, _server = editor
    instance._window = _StubWindow(str(tmp_path / "bw.pdf"))  # noqa: SLF001
    result = instance.preprocess_pdf("other", str(tmp_path / "nope.pdf"))
    assert result["ok"] is False
    assert "nope.pdf" in result["message"]


def test_external_edit_cleans_temp_on_failure(editor, opened, monkeypatch, tmp_path):
    from app import paths

    instance, _server = editor
    opened()
    monkeypatch.setattr("app.ui.web.api.opener.open_external", lambda path: True)
    monkeypatch.setattr(paths, "TEMP_DIR", tmp_path / "temp")

    obj = _objects(instance)[0]
    opened_result = instance.edit_external(obj["id"])
    bad = Path(opened_result["path"])
    bad.write_bytes(b"not an image")

    assert instance.replace_image(obj["id"], str(bad))["ok"] is False
    # 失败也要把临时目录收掉，不能留在 temp/ 里
    assert not bad.parent.exists()


def test_commit_transform_can_set_selection(editor, opened):
    instance, _server = editor
    opened(images=2)
    first, second = _objects(instance)[:2]

    snapshot = instance.commit_transform(
        [{"id": second["id"], "page": 0, "x": 300, "y": 300, "w": 100, "h": 80}],
        [second["id"]],
    )

    assert snapshot["selection"] == [second["id"]]
    moved = [o for o in snapshot["objects"] if o["id"] == second["id"]][0]
    assert moved["x"] == pytest.approx(300)


def test_commit_transform_ignores_unknown_selection(editor, opened):
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 0, "x": 100, "y": 100, "w": 80, "h": 60}], ["nope"]
    )
    assert snapshot["selection"] == []


def test_reloading_page_does_not_resurrect_deleted_object(editor, opened):
    """换 DPI 重新装载页面时，不能再从文档里抽一遍原图。"""
    instance, _server = editor
    opened()
    obj = _objects(instance)[0]
    instance.keep_cell(obj["id"], [], [0.5], 0, 0)

    before = [o["id"] for o in _objects(instance)]
    assert obj["id"] not in before

    instance.load_page(0, 192)
    after = [o["id"] for o in _objects(instance)]

    assert obj["id"] not in after
    assert after == before


def test_snapshot_revision_increases(editor, opened):
    instance, _server = editor
    opened()
    first = instance.get_state()["rev"]
    obj = _objects(instance)[0]
    second = instance.keep_cell(obj["id"], [], [0.5], 0, 0)["rev"]
    assert second > first


def test_reset_settings_restores_defaults(editor, opened):
    instance, _server = editor
    opened()
    instance.update_settings({"theme": "dark", "undo_limit": 30, "keybindings": {"global": {}}})
    instance.update_reference({"left_mm": [33]})

    snapshot = instance.reset_settings()

    assert snapshot["ok"] is True
    assert snapshot["theme"] == "light"
    assert snapshot["undo_limit"] == 100
    assert snapshot["reference"]["left_mm"] == [pytest.approx(10.0)]
    assert snapshot["keybindings"] == {}


def test_move_to_unloaded_page_pulls_in_its_images(editor, pdf_factory, wait):
    """拖到还没装载过的页：那页原有的图要先抽进模型。

    否则模型里只有拖过去的那张、文件里却有两张，保存时只能整体重建（界面闪一下），
    页面之后装载时还会把同一张图再抽一遍。
    """
    instance, _server = editor
    path = pdf_factory("two.pdf", pages=2, images=1)
    started = instance.open_path(str(path), force=True)
    assert wait(instance, started["task"])["state"] == "ready"
    assert instance.load_page(0, 96)["ok"] is True

    obj = _objects(instance)[0]
    snapshot = instance.commit_transform(
        [{"id": obj["id"], "page": 1, "x": 100, "y": 100, "w": 100, "h": 80}]
    )
    assert len(snapshot["objects"]) == 2
    assert len([o for o in snapshot["objects"] if o["page"] == 1]) == 2

    result = instance.save_document()
    assert result["ok"] is True
    # 重定基线成功：没有整体重建
    assert instance.get_state()["doc"]["generation"] == snapshot["doc"]["generation"]
    assert len(instance.get_state()["objects"]) == 2

    # 原页的那张要被擦掉，否则保存后一张图会变成两张
    out = pymupdf.open(path)
    assert len(out[0].get_image_info(xrefs=True)) == 0
    assert len(out[1].get_image_info(xrefs=True)) == 2
    out.close()


class _FakeWindow:
    """只记录标题，不建真窗口。"""

    def __init__(self) -> None:
        self.titles: list[str] = []

    def set_title(self, title: str) -> None:
        self.titles.append(title)


def test_language_change_retitles_the_window(editor):
    """窗口标题要跟着界面语言走，不能停在启动时那一种。"""
    instance, _server = editor
    window = _FakeWindow()
    instance.attach_window(window)

    instance.update_settings({"language": "en-US"})
    instance.update_settings({"language": "zh-CN"})

    assert window.titles == ["PDF Image Editor", "PDF 图像编辑器"]


# ---------- 拖拽打开 ----------


class _Collector:
    """替身：pywebview 的事件容器只要求支持 +=。"""

    def __init__(self) -> None:
        self.items: list = []

    def __iadd__(self, item):
        self.items.append(item)
        return self


class _DropWindow:
    """只长成 _install_file_drop 需要的样子。"""

    def __init__(self) -> None:
        self.loaded = _Collector()
        self.drop = _Collector()
        self.events = type("Events", (), {"loaded": self.loaded})()
        document = type("Document", (), {"events": type("Events", (), {"drop": self.drop})()})()
        self.dom = type("Dom", (), {"document": document})()


def test_drop_handler_forwards_the_first_file():
    """拖进来的文件要带着完整路径交给页面——页面自己拿不到路径。"""
    from app.ui.web.app import _install_file_drop

    window = _DropWindow()
    seen: list[str] = []

    _install_file_drop(window, type("Api", (), {"offer_drop": seen.append})())
    assert len(window.loaded.items) == 1

    # 页面加载完成后才绑 drop：早了拿不到 document。
    window.loaded.items[0]()
    assert len(window.drop.items) == 1

    handler = window.drop.items[0]
    handler.callback(
        {
            "dataTransfer": {
                "files": [
                    {"name": "a.pdf"},
                    {"name": "b.pdf", "pywebviewFullPath": r"C:\docs\b.pdf"},
                ]
            }
        }
    )

    assert seen == [r"C:\docs\b.pdf"]


def test_drop_handler_ignores_events_without_paths():
    from app.ui.web.app import _install_file_drop

    window = _DropWindow()
    seen: list[str] = []
    _install_file_drop(window, type("Api", (), {"offer_drop": seen.append})())
    window.loaded.items[0]()

    handler = window.drop.items[0]
    handler.callback({"dataTransfer": {"files": [{"name": "a.pdf"}]}})
    handler.callback({})

    assert seen == []


class _ScriptWindow:
    def __init__(self) -> None:
        self.scripts: list[str] = []

    def evaluate_js(self, script: str) -> None:
        self.scripts.append(script)


def test_offer_drop_hands_the_path_to_the_page(editor):
    instance, _server = editor
    window = _ScriptWindow()
    instance.attach_window(window)

    instance.offer_drop(r"C:\docs\a b.pdf")

    assert len(window.scripts) == 1
    assert "dropPath" in window.scripts[0]
    assert "a b.pdf" in window.scripts[0]


def test_straighten_table_reports_no_lines_on_a_plain_image(editor, opened):
    """没有表格线时不动图片，只返回提示。"""
    instance, _server = editor
    opened()
    snapshot = instance.get_state()
    obj = next(item for item in snapshot["objects"] if item["kind"] == "image")

    result = instance.straighten_table(obj["id"])
    assert result["ok"] is False
    assert result["message"]
    after = next(item for item in result["objects"] if item["id"] == obj["id"])
    assert after["image"] == obj["image"]


def test_straighten_table_applies_and_undoes(editor, wait, tmp_path):
    """真实图片走一遍：报告条数、换图、撤销回原图。"""
    image = np.full((420, 640, 3), 255, dtype=np.uint8)
    for y in (60, 180, 300):
        image[y - 1 : y + 2, 60:581] = 0
    for x in (60, 320, 580):
        image[60:301, x - 1 : x + 2] = 0
    pix = pymupdf.Pixmap(pymupdf.csRGB, 640, 420, np.ascontiguousarray(image).tobytes(), False)

    source = tmp_path / "table.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=640, height=420)
    page.insert_image(pymupdf.Rect(0, 0, 640, 420), stream=pix.tobytes("png"))
    doc.save(source)
    doc.close()

    instance, _server = editor
    started = instance.open_path(str(source), force=True)
    assert wait(instance, started["task"])["state"] == "ready"
    instance.load_page(0, 96)

    snapshot = instance.get_state()
    obj = next(item for item in snapshot["objects"] if item["kind"] == "image")
    before = obj["image"]

    result = instance.straighten_table(obj["id"])
    assert result["ok"] is True
    assert result["report"]["horizontal"] == 3
    assert result["report"]["vertical"] == 3
    assert result["report"]["thickness"] == 3
    after = next(item for item in result["objects"] if item["id"] == obj["id"])
    assert after["image"] != before

    undone = instance.undo()
    restored = next(item for item in undone["objects"] if item["id"] == obj["id"])
    assert restored["image"] == before


def test_startup_action_is_returned_once(temp_config):
    """右键菜单带来的打开请求只交给页面一次，刷新时不再重复打开。"""
    from app.ui.web.api import EditorApi

    instance = EditorApi(startup_path="C:/tmp/a.pdf", startup_preprocess=True)
    try:
        action = instance.take_startup_action()
        assert action == {"path": "C:/tmp/a.pdf", "preprocess": True}
        assert instance.take_startup_action() is None
    finally:
        instance.shutdown()


def test_add_page_appends_blank_page_with_last_size(editor, opened):
    instance, _server = editor
    opened()
    before = instance.get_state()
    last = before["pages"][-1]

    snapshot = instance.add_page()

    assert snapshot["ok"] is True
    assert snapshot["doc"]["page_count"] == len(before["pages"]) + 1
    assert snapshot["doc"]["dirty"] is True
    added = snapshot["pages"][-1]
    assert (added["w"], added["h"]) == (last["w"], last["h"])


def test_add_page_is_written_to_disk(editor, opened):
    instance, _server = editor
    path = opened()
    first_size = instance.get_state()["pages"][0]
    instance.add_page()

    assert instance.save_document()["ok"] is True

    check = pymupdf.open(path)
    try:
        assert check.page_count == 2
        assert check[1].rect.width == pytest.approx(first_size["w"])
        assert check[1].rect.height == pytest.approx(first_size["h"])
        assert check[1].get_text().strip() == ""
    finally:
        check.close()
    snapshot = instance.get_state()
    assert snapshot["doc"]["page_count"] == 2
    assert snapshot["doc"]["dirty"] is False


def test_add_page_survives_save_failure(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    instance.add_page()

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    assert instance.save_document()["ok"] is False
    # 源文件没变，但界面上的第二页必须还在。
    assert instance.get_state()["doc"]["page_count"] == 2
    assert instance.get_state()["doc"]["dirty"] is True


def test_straighten_table_reports_edge_too_close(editor, opened, monkeypatch):
    """线会超出图片时整张拒绝，界面拿到的是一句人话。"""
    from app.core import tablelines

    instance, _server = editor
    opened()
    obj = next(item for item in instance.get_state()["objects"] if item["kind"] == "image")
    data = instance._store.get(obj["image"])  # noqa: SLF001
    monkeypatch.setattr(
        "app.ui.web.api.tablelines.straighten",
        lambda *_args, **_kwargs: (data, tablelines.TableLinesReport(reason="edge_too_close")),
    )

    result = instance.straighten_table(obj["id"])

    assert result["ok"] is False
    assert "边缘" in result["message"]
    after = next(item for item in result["objects"] if item["id"] == obj["id"])
    assert after["image"] == obj["image"]


# ---- 打开目录记忆 ----


class _RecordingWindow:
    """按顺序返回预置的文件选择结果，并记下每次对话框的起始目录。"""

    def __init__(self, picks: list[str | None]) -> None:
        self._picks = list(picks)
        self.directories: list[str] = []

    def create_file_dialog(self, *_args, **kwargs):
        self.directories.append(kwargs.get("directory", ""))
        return self._picks.pop(0) if self._picks else None

    def set_title(self, _title: str) -> None:
        pass


def test_open_dialogs_remember_last_folder_for_this_instance(editor, tmp_path):
    instance, _server = editor
    default_dir = tmp_path / "default"
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    for directory in (default_dir, first_dir, second_dir):
        directory.mkdir()
    first_file = first_dir / "a.pdf"
    first_file.write_bytes(b"%PDF")
    second_file = second_dir / "b.psign"
    second_file.write_bytes(b"{}")
    instance.update_settings({"open_dir": str(default_dir)})

    window = _RecordingWindow([str(first_file), None, str(second_file), None])
    instance._window = window  # noqa: SLF001

    assert instance.browse_pdf() == str(first_file)
    assert window.directories[0] == str(default_dir)
    assert instance.browse_pdf() is None
    assert window.directories[1] == str(first_dir)
    assert instance.browse_psign() == str(second_file)
    assert window.directories[2] == str(first_dir)
    assert instance.browse_pdf() is None
    assert window.directories[3] == str(second_dir)


# ---- 复制图片 ----


def test_copy_image_writes_original_pixel_bytes(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    obj = next(item for item in _objects(instance) if item["kind"] == "image")
    captured: list[bytes] = []
    monkeypatch.setattr(
        "app.ui.web.api.clipboard.write_image",
        lambda data: captured.append(data) or True,
    )

    result = instance.copy_image(obj["id"])

    assert result["ok"] is True
    assert captured == [instance._store.get(obj["image"])]  # noqa: SLF001
    assert instance.copy_image("nope")["ok"] is False


def test_copy_image_reports_clipboard_failure(editor, opened, monkeypatch):
    instance, _server = editor
    opened()
    obj = next(item for item in _objects(instance) if item["kind"] == "image")
    monkeypatch.setattr("app.ui.web.api.clipboard.write_image", lambda _data: False)
    result = instance.copy_image(obj["id"])
    assert result["ok"] is False
    assert "剪贴板" in result["message"]


# ---- 顺序导出 ----


def test_export_pages_ordered_keeps_duplicates_and_order(editor, opened, tmp_path):
    instance, _server = editor
    opened(pages=5, images=0, text="page")

    target = tmp_path / "ordered.pdf"
    result = instance.export_pages("5,3,1-2,5", str(target), ordered=True)

    assert result["ok"] is True
    assert result["pages"] == 5
    out = pymupdf.open(target)
    try:
        texts = [out[index].get_text() for index in range(out.page_count)]
    finally:
        out.close()
    for expected, text in zip([5, 3, 1, 2, 5], texts, strict=True):
        assert f"page {expected}" in text

    plain = tmp_path / "plain.pdf"
    assert instance.export_pages("5,3,1-2,5", str(plain))["pages"] == 4


def test_export_pages_ordered_still_rejects_backwards_range(editor, opened, tmp_path):
    instance, _server = editor
    opened(pages=5, images=0, text="page")
    target = tmp_path / "ordered.pdf"
    result = instance.export_pages("5-3,2", str(target), ordered=True)
    assert result["ok"] is True
    assert result["pages"] == 1
    assert result["errors"] == [{"code": "reversed", "token": "5-3"}]


# ---- 标记导出 / 导入 ----


def _make_psign_source(editor, opened, tmp_path):
    from app.core import psign

    instance, _server = editor
    opened(pages=2, images=0, text="base")
    instance.create_highlight(0, 50, 50, 120)
    instance.create_text(0, 60, 90, text="note", style={"font": "msyh"})
    instance.create_highlight(1, 40, 40, 90)
    assert instance.save_document()["ok"] is True
    marks = tmp_path / "marks.psign"
    exported = instance.export_marks("1-2", str(marks))
    assert exported["ok"] is True
    assert exported["pages"] == 2
    payload = psign.read(marks)
    assert psign.page_count(payload) == 2
    assert len(payload["pages"][0]["items"]) == 2
    assert len(payload["pages"][1]["items"]) == 1
    return marks


def test_export_original_strips_marks_but_keeps_page_content(editor, opened, tmp_path):
    from app.core import overlay

    instance, _server = editor
    _make_psign_source(editor, opened, tmp_path)
    original = tmp_path / "original.pdf"

    result = instance.export_original("1-2", str(original))

    assert result["ok"] is True
    assert result["pages"] == 2
    doc = pymupdf.open(original)
    try:
        assert doc.page_count == 2
        for index in range(2):
            assert overlay.read(doc, doc[index]) == []
        assert "base 1" in doc[0].get_text()
        assert "note" not in doc[0].get_text()
    finally:
        doc.close()


def test_export_marks_preserves_empty_pages_and_order(editor, opened, tmp_path):
    from app.core import psign

    instance, _server = editor
    opened(pages=3, images=0, text="base")
    instance.create_highlight(1, 40, 40, 90)
    assert instance.save_document()["ok"] is True

    target = tmp_path / "marks.psign"
    result = instance.export_marks("3,1,2,1", str(target), ordered=True)

    assert result["ok"] is True
    assert result["pages"] == 4
    payload = psign.read(target)
    counts = [len(page["items"]) for page in payload["pages"]]
    assert counts == [0, 0, 1, 0]


def test_import_marks_into_page_and_document(editor, opened, tmp_path):
    instance, _server = editor
    marks = _make_psign_source(editor, opened, tmp_path)
    info = instance.psign_info(str(marks))
    assert info == {"ok": True, "pages": 2, "sizes": [[595.0, 842.0], [595.0, 842.0]]}

    opened("target.pdf", pages=2, images=0, text="target")
    single = instance.import_marks_page(str(marks), 1, 1, "ask")
    assert single["ok"] is True
    assert single["count"] == 1
    page_one = [obj for obj in single["objects"] if obj["page"] == 1]
    assert [obj["kind"] for obj in page_one] == ["highlight"]

    # 目标页已有标记：先要询问，再按合并/替换执行
    ask = instance.import_marks_page(str(marks), 1, 0, "ask")
    assert ask["ok"] is False and ask["needs_choice"] is True
    merged = instance.import_marks_page(str(marks), 1, 0, "merge")
    assert merged["ok"] is True and merged["count"] == 2
    assert len([obj for obj in merged["objects"] if obj["page"] == 1]) == 3
    replaced = instance.import_marks_page(str(marks), 1, 0, "replace")
    assert replaced["ok"] is True and replaced["count"] == 2
    assert sorted(obj["kind"] for obj in replaced["objects"] if obj["page"] == 1) == [
        "highlight",
        "text",
    ]

    # 整份导入：页数一致才允许；已有标记时先询问
    opened("whole.pdf", pages=2, images=0, text="whole")
    first = instance.import_marks_document(str(marks), "ask")
    assert first["ok"] is True and first["count"] == 3
    assert len(first["objects"]) == 3
    second = instance.import_marks_document(str(marks), "ask")
    assert second["ok"] is False and second["needs_choice"] is True
    merged_doc = instance.import_marks_document(str(marks), "merge")
    assert merged_doc["ok"] is True and len(merged_doc["objects"]) == 6
    replaced_doc = instance.import_marks_document(str(marks), "replace")
    assert replaced_doc["ok"] is True and len(replaced_doc["objects"]) == 3


def test_import_marks_document_rejects_page_count_mismatch(editor, opened, tmp_path):
    instance, _server = editor
    marks = _make_psign_source(editor, opened, tmp_path)
    opened("three.pdf", pages=3, images=0, text="three")

    result = instance.import_marks_document(str(marks), "ask")

    assert result["ok"] is False
    assert "不一致" in result["message"]


# ---- 只读打开 .psign ----


def test_open_psign_is_readonly_and_rejects_every_edit(editor, opened, tmp_path, wait):
    instance, _server = editor
    marks = _make_psign_source(editor, opened, tmp_path)

    started = instance.open_path(str(marks), force=True)
    assert started["ok"] is True
    assert wait(instance, started["task"])["state"] == "ready"
    for index in range(2):
        assert instance.load_page(index, 96)["ok"] is True

    state = instance.get_state()
    assert state["doc"]["readonly"] is True
    assert state["doc"]["can_save"] is False
    assert state["doc"]["page_count"] == 2
    assert state["history"] == {"can_undo": False, "can_redo": False, "label": ""}
    kinds = [obj["kind"] for obj in state["objects"]]
    assert kinds.count("highlight") == 2 and kinds.count("text") == 1

    # 允许选中查看，但不能做任何编辑
    selected = instance.select([state["objects"][0]["id"]])
    assert selected["selection"] == [state["objects"][0]["id"]]
    obj = state["objects"][0]
    assert instance.create_highlight(0, 10, 10, 50)["ok"] is False
    assert instance.create_text(0, 10, 10, text="x")["ok"] is False
    assert (
        instance.commit_transform(
            [{"id": obj["id"], "page": 0, "x": 20, "y": 20, "w": 50, "h": 20}]
        )["ok"]
        is False
    )
    assert instance.delete_objects([obj["id"]])["ok"] is False
    assert instance.add_page()["ok"] is False
    assert instance.save_document()["ok"] is False
    assert instance.reload_document(force=True)["ok"] is False
    assert instance.export_pages("1", str(tmp_path / "x.pdf"))["ok"] is False
    assert instance.export_marks("1", str(tmp_path / "x.psign"))["ok"] is False
    assert instance.import_marks_document(str(marks), "merge")["ok"] is False
    assert instance.get_state()["objects"] == state["objects"]

    closed = instance.close_document()
    assert closed["ok"] is True
    assert closed["doc"]["page_count"] == 0


def test_open_invalid_psign_reports_error(editor, tmp_path, wait):
    instance, _server = editor
    broken = tmp_path / "broken.psign"
    broken.write_text("not json", encoding="utf-8")

    started = instance.open_path(str(broken), force=True)
    assert started["ok"] is True
    done = wait(instance, started["task"])
    assert done["state"] == "error"
    assert "标记文件" in done["message"]
    assert instance.get_state()["doc"]["page_count"] == 0


def test_exports_default_to_all_pages_when_page_input_is_empty(editor, opened, tmp_path):
    instance, _server = editor
    opened(pages=3, images=0, text="page")
    instance.create_highlight(1, 40, 40, 90)
    assert instance.save_document()["ok"] is True

    for text in ("", "   ", "\t"):
        pdf_target = tmp_path / f"all-{len(text)}.pdf"
        pdf_result = instance.export_pages(text, str(pdf_target))
        assert pdf_result["ok"] is True and pdf_result["pages"] == 3
        check = pymupdf.open(pdf_target)
        try:
            assert check.page_count == 3
        finally:
            check.close()

        original_target = tmp_path / f"original-{len(text)}.pdf"
        original_result = instance.export_original(text, str(original_target))
        assert original_result["ok"] is True and original_result["pages"] == 3

        marks_target = tmp_path / f"marks-{len(text)}.psign"
        marks_result = instance.export_marks(text, str(marks_target))
        assert marks_result["ok"] is True and marks_result["pages"] == 3

    ordered_target = tmp_path / "all-ordered.pdf"
    ordered_result = instance.export_pages("", str(ordered_target), ordered=True)
    assert ordered_result["ok"] is True and ordered_result["pages"] == 3
