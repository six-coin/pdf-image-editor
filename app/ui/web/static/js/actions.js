/* 动作：所有会改后端状态的操作集中在这里，点击与快捷键共用同一份实现。 */

import { call, T, toast } from './bridge.js';
import { scrollToPage } from './canvas.js';
import { askUnsaved, openModal } from './modal.js';
import { currentMode } from './modes.js';
import { apply, selectedIds, selectedObjects } from './render.js';
import { refresh } from './sync.js';
import { isReadonly, state } from './state.js';

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/** 只读文档上任何编辑动作都统一弹同一句提示并拒绝。 */
function blockedByReadonly() {
  if (!isReadonly()) return false;
  toast(T('error.readonly_document'), false);
  return true;
}

/** 保存期间那条常驻状态；保存结束时由 setSaving(false) 收掉。 */
let savingToast = null;

/* ---------- 任务 ---------- */

function showBusy(status) {
  const box = $('busy');
  if (!box) return;
  if (!status) {
    box.classList.add('hidden');
    return;
  }
  box.classList.remove('hidden');
  const progress = status.progress || {};
  const total = progress.total || 0;
  const done = progress.done || 0;
  const label = status.label === 'open' ? T('status.loading') : T('status.working');
  $('busyText').textContent = total ? `${label} ${done}/${total}` : label;
  $('busyBar').style.width = total ? `${Math.round((100 * done) / total)}%` : '35%';
}

async function waitTask(taskId) {
  if (!taskId) return null;
  for (;;) {
    const status = await call('poll_task', taskId);
    if (!status) {
      showBusy(null);
      return null;
    }
    if (status.state === 'unknown') {
      // 任务表只留最近若干条，轮询到已被挤掉的 id 时必须收手，否则会一直转。
      showBusy(null);
      return { state: 'error', message: T('error.task_lost') };
    }
    showBusy(status);
    if (status.state === 'ready' || status.state === 'error') {
      showBusy(null);
      return status;
    }
    await sleep(80);
  }
}

/* ---------- 文档 ---------- */

/** 打开一个已知路径的 PDF：处理未保存修改、等任务、刷新、适合宽度。 */
export async function openFile(path) {
  let started = await call('open_path', path);
  if (!started) return false;
  if (!started.ok) {
    // 有未保存修改时后端会拒绝。这里必须给出「保存 / 不保存 / 取消」三条路，
    // 只弹一条提示的话用户选完文件就卡住了，还得自己回去保存再重来一遍。
    if (started.reason !== 'dirty') {
      toast(started.message || T('error.unexpected'), false);
      return false;
    }
    const choice = await askUnsaved({
      title: T('dialog.unsaved_title'),
      text: T('dialog.unsaved_text'),
      save: T('dialog.save'),
      discard: T('dialog.discard'),
      cancel: T('dialog.cancel'),
    });
    if (choice === 'cancel') return false;
    if (choice === 'save') {
      const saved = await call('save_document');
      if (!saved || !saved.ok) {
        toast((saved && saved.message) || T('error.unexpected'), false);
        return false;
      }
      await refresh();
    }
    started = await call('open_path', path, true);
    if (!started || !started.ok) {
      toast((started && started.message) || T('error.unexpected'), false);
      return false;
    }
  }

  const done = await waitTask(started.task);
  if (!done || done.state !== 'ready') {
    if (done && done.message) toast(done.message, false);
    return false;
  }
  const { fitWidth } = await import('./canvas.js');
  const snapshot = await refresh();
  // 新文件要回到顶部，否则会继承上一份文件的滚动位置
  if (snapshot && snapshot.doc.page_count) fitWidth(true);
  return true;
}

export async function openPdf() {
  const path = await call('browse_pdf');
  if (!path) return;
  await openFile(path);
}

/** 在末尾加一页空白页，尺寸跟最后一页一致；加完滚过去看它。 */
export async function addPage() {
  if (blockedByReadonly()) return;
  const snapshot = await call('add_page');
  if (!snapshot) return;
  apply(snapshot);
  if (snapshot.ok === false) {
    if (snapshot.message) toast(snapshot.message, false);
    return;
  }
  const total = snapshot.pages ? snapshot.pages.length : 0;
  if (total) scrollToPage(total - 1);
}

const WARNING_KEYS = {
  redact_failed: 'save.warning_redact_failed',
  insert_failed: 'save.warning_insert_failed',
  image_skipped: 'save.warning_image_skipped',
  annots_lost: 'save.warning_annots_lost',
  reopen_failed: 'save.warning_reopen_failed',
  backup_failed: 'save.warning_backup_failed',
  overlay_failed: 'save.warning_overlay_failed',
  overlay_kept: 'save.warning_overlay_kept',
  overlay_lost: 'save.warning_overlay_lost',
  glyph_missing: 'save.warning_glyph_missing',
};

async function showWarnings(report) {
  const warnings = report.warnings || [];
  if (!warnings.length) return;

  const body = document.createElement('div');
  body.className = 'warning-list';
  for (const warning of warnings) {
    const row = document.createElement('div');
    row.className = 'warning-row';
    // 整份文档级别的警告（保存成功但界面没能刷新）没有页号，就不显示页码徽标。
    if (typeof warning.page === 'number') {
      const page = document.createElement('span');
      page.className = 'chip warn';
      page.textContent = T('save.warning_page', { page: warning.page + 1 });
      row.appendChild(page);
    }
    const text = document.createElement('span');
    text.textContent = T(WARNING_KEYS[warning.code] || 'error.unexpected', {
      detail: warning.detail || '',
    });
    row.appendChild(text);
    body.appendChild(row);
  }

  await openModal({
    title: T('save.warnings', { count: warnings.length }),
    body,
    actions: [{ label: T('dialog.close'), value: 'ok', kind: 'primary' }],
  });
}

/** 保存期间：状态栏一条常驻提示 + 锁住画布与快捷键，避免改动落到正在重建的文档上。 */
function setSaving(on) {
  state.view.busy = Boolean(on);
  document.body.classList.toggle('saving', Boolean(on));
  if (on) {
    if (!savingToast) savingToast = toast(T('status.saving'), true, { sticky: true, busy: true });
    return;
  }
  if (savingToast) {
    savingToast.close();
    savingToast = null;
  }
}

async function commitSave(path) {
  if (state.view.busy) return null;
  // 正在编辑的文本框先落地：保存会重建 DOM，编辑框会跟着一起没。
  const { commitEdit } = await import('./text.js');
  await commitEdit();
  setSaving(true);
  let result = null;
  try {
    result = await call('save_document', path || null);
  } finally {
    setSaving(false);
  }
  if (!result) return null;
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return null;
  }
  await refresh();
  await showWarnings(result);
  toast(T('save.done', { path: result.path }));
  return result;
}

export async function saveDoc() {
  if (!state.data || !state.data.doc.page_count || state.view.busy) return;
  if (blockedByReadonly()) return;
  await commitSave(null);
}

export async function saveAs() {
  const data = state.data;
  if (!data || !data.doc.page_count || state.view.busy) return;
  if (blockedByReadonly()) return;

  const stem = (data.doc.name || 'output.pdf').replace(/\.pdf$/i, '');
  const path = await call('browse_save', `${stem}-edited.pdf`);
  if (!path) return;
  await commitSave(path);
}

/** 从磁盘重新加载当前文件。有未保存修改时先确认。 */
export async function reloadDoc() {
  const data = state.data;
  if (!data || !data.doc.page_count) return;
  if (blockedByReadonly()) return;

  let result = await call('reload_document');
  if (!result) return;

  if (!result.ok && result.needs_confirm) {
    const choice = await openModal({
      title: T('toolbar.reload'),
      text: T('dialog.reload_text'),
      narrow: true,
      actions: [
        { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost' },
        { label: T('toolbar.reload'), value: 'ok', kind: 'danger' },
      ],
    });
    if (choice !== 'ok') return;
    result = await call('reload_document', true);
    if (!result) return;
  }

  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }
  apply(result);
}

/** 关闭当前 PDF，回到空状态。有未保存修改时先问一句。 */
export async function closeDoc() {
  const data = state.data;
  if (!data || !data.doc.page_count || state.view.busy) return;

  // 正在编辑的文本框先落地：否则刚敲的字还没进模型，脏标记看不出来，
  // 关掉就真的没了。
  const { commitEdit } = await import('./text.js');
  await commitEdit();

  let result = await call('close_document');
  if (!result) return;

  if (!result.ok && result.needs_confirm) {
    const choice = await askUnsaved({
      title: T('dialog.unsaved_title'),
      text: T('dialog.unsaved_text'),
      save: T('dialog.save'),
      discard: T('dialog.discard'),
      cancel: T('dialog.cancel'),
    });
    if (choice === 'cancel') return;
    if (choice === 'save') {
      const saved = await commitSave(null);
      if (!saved) return;
    }
    result = await call('close_document', true);
    if (!result) return;
  }

  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }

  const { cancelSplit, isSplitActive } = await import('./split.js');
  if (isSplitActive()) cancelSplit();
  apply(result);
}

/* ---------- 编辑 ---------- */

export async function selectIds(ids) {
  const snapshot = await call('select', ids);
  if (snapshot) apply(snapshot);
}

export async function deleteSelection() {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (!ids.length) return;
  const snapshot = await call('delete_objects', ids);
  if (snapshot) apply(snapshot);
}

export async function reorder(mode) {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (!ids.length) return;
  const snapshot = await call('reorder_objects', ids, mode);
  if (snapshot) apply(snapshot);
}

let merging = false;

/** 把多选中的图片压成一张：分辨率取最高那张，按上下层关系合成。 */
export async function mergeImages() {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (ids.length < 2 || !state.data || state.view.busy || merging) return;
  merging = true;
  const busy = toast(T('status.merging'), true, { sticky: true, busy: true });
  let snapshot = null;
  try {
    snapshot = await call('merge_images', ids);
  } finally {
    merging = false;
    if (busy) busy.close();
  }
  if (!snapshot) return;
  apply(snapshot);
  if (snapshot.ok === false) {
    toast(snapshot.message || T('error.unexpected'), false);
    return;
  }
  const report = snapshot.report || {};
  toast(
    T(report.scaled ? 'status.merge_scaled' : 'status.merge_done', {
      count: snapshot.count || ids.length,
      width: report.width ?? 0,
      height: report.height ?? 0,
    })
  );
}

/* ---------- 图片 ---------- */

let trimming = false;

/** 把选中图片四周的纯白边裁掉，内容在页面上的位置不变。 */
export async function trimImages() {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (!ids.length || !state.data || state.view.busy || trimming) return;
  trimming = true;
  try {
    const snapshot = await call('trim_images', ids);
    if (!snapshot) return;
    apply(snapshot);
    if (snapshot.ok === false) {
      toast(snapshot.message || T('error.unexpected'), false);
      return;
    }
    toast(T('status.trim_done', { count: snapshot.count || ids.length }));
  } finally {
    trimming = false;
  }
}

export async function undo() {
  if (blockedByReadonly()) return;
  const snapshot = await call('undo');
  if (snapshot) apply(snapshot);
}

export async function redo() {
  if (blockedByReadonly()) return;
  const snapshot = await call('redo');
  if (snapshot) apply(snapshot);
}

export async function selectAll() {
  // Ctrl+A 只在选择工具里有意义：文本/荧光笔工具下它该留给浏览器或什么都不做。
  if (!state.data || state.view.busy || currentMode() !== 'select') return;
  // 多选只能同页：全选取当前视口所在的这一页，不跨页。
  const { currentPage } = await import('./canvas.js');
  const page = currentPage();
  await selectIds(state.data.objects.filter((o) => o.page === page).map((o) => o.id));
}

export async function clearSelection() {
  if (!state.data || !state.data.selection.length) return;
  await selectIds([]);
}

export async function pasteImage() {
  if (!state.data || !state.data.doc.page_count) return;
  if (blockedByReadonly()) return;
  const { currentPage } = await import('./canvas.js');
  const result = await call('paste_image', currentPage());
  if (!result) return;
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }
  apply(result);
}

/** 选中一张图片时才能复制像素；文本选中或正在编辑时把 Ctrl+C 留给浏览器。 */
export function canCopyImage() {
  if (!state.data || state.view.busy) return false;
  const chosen = selectedObjects();
  return chosen.length === 1 && chosen[0].kind === 'image';
}

export async function copyImage() {
  if (!canCopyImage()) return false;
  const obj = selectedObjects()[0];
  const result = await call('copy_image', obj.id);
  if (!result) return false;
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return false;
  }
  toast(T('status.copy_image_done'));
  return true;
}

export async function externalEdit() {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (ids.length !== 1) return;

  const opened = await call('edit_external', ids[0]);
  if (!opened || !opened.ok) {
    toast((opened && opened.message) || T('error.unexpected'), false);
    return;
  }

  const choice = await openModal({
    title: T('edit.external_title'),
    text: T('edit.external_hint'),
    narrow: true,
    actions: [
      { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost' },
      { label: T('dialog.ok'), value: 'ok', kind: 'primary' },
    ],
  });
  if (choice !== 'ok') return;

  const result = await call('replace_image', ids[0], opened.path);
  if (result) apply(result);
}

/** 表格框线处理：识别图片里的框线并拉成水平/竖直。 */
export async function straightenTable() {
  if (blockedByReadonly()) return;
  const ids = selectedIds();
  if (ids.length !== 1 || !state.data || state.view.busy) return;
  const snapshot = await call('straighten_table', ids[0]);
  if (!snapshot) return;
  apply(snapshot);
  if (snapshot.ok === false) {
    toast(snapshot.message || T('error.unexpected'), false);
    return;
  }
  if (snapshot.report) {
    toast(
      T('status.table_lines_done', {
        horizontal: snapshot.report.horizontal,
        vertical: snapshot.report.vertical,
        thickness: snapshot.report.thickness,
      }),
      true
    );
  }
}

/* ---------- 预处理 ---------- */

/**
 * 黑白化预处理：先解释清楚，再让用户选处理哪个文档。
 *
 * 已经打开文档时多给一个「处理当前打开的文档」——省掉重新选一遍文件；
 * 没有打开文档时只剩「处理其他文档」。
 */
export async function preprocessPdf() {
  const hasDoc = Boolean(state.data && state.data.doc.page_count) && !isReadonly();
  const actions = [{ label: T('dialog.cancel'), value: 'cancel', kind: 'ghost' }];
  if (hasDoc) {
    actions.push({ label: T('preprocess.other'), value: 'other', kind: 'ghost' });
  }
  actions.push({
    label: T(hasDoc ? 'preprocess.current' : 'preprocess.other'),
    value: hasDoc ? 'current' : 'other',
    kind: 'primary',
  });

  const choice = await openModal({
    title: T('preprocess.title'),
    text: T('preprocess.text'),
    narrow: true,
    actions,
  });
  if (choice !== 'current' && choice !== 'other') return;

  const started = await call('preprocess_pdf', choice);
  if (!started) return;
  if (!started.ok) {
    // 在选择框里点了取消不是错误，不弹提示。
    if (started.reason !== 'cancel') toast(started.message || T('error.unexpected'), false);
    return;
  }

  const done = await waitTask(started.task);
  if (!done || done.state !== 'ready') {
    if (done && done.message) toast(done.message, false);
    return;
  }

  const result = done.result || {};
  toast(T('status.preprocess_done', { count: result.count ?? 0, path: result.path ?? '' }));
  if (!result.path) return;

  const open = await openModal({
    title: T('preprocess.open_title'),
    text: T('preprocess.open_ask', { count: result.count ?? 0, path: result.path }),
    narrow: true,
    actions: [
      { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost' },
      { label: T('toolbar.open'), value: 'open', kind: 'primary' },
    ],
  });
  if (open === 'open') await openFile(result.path);
}

/**
 * 右键菜单「预处理」进来的：实例是空的，源文件用传进来的路径，
 * 目标文件照旧让用户选，处理完直接把结果打开。
 */
export async function preprocessStartup(path) {
  const started = await call('preprocess_pdf', 'other', path);
  if (!started) return;
  if (!started.ok) {
    if (started.reason !== 'cancel') toast(started.message || T('error.unexpected'), false);
    return;
  }

  const done = await waitTask(started.task);
  if (!done || done.state !== 'ready') {
    if (done && done.message) toast(done.message, false);
    return;
  }

  const result = done.result || {};
  toast(T('status.preprocess_done', { count: result.count ?? 0, path: result.path ?? '' }));
  if (result.path) await openFile(result.path);
}

/* ---------- 界面 ---------- */

export async function toggleInspector() {
  if (!state.data) return;
  const next = !state.data.show_inspector;
  // 先改界面再落盘：属性栏的收放不该等一次桥接往返。
  state.data.show_inspector = next;
  const app = document.getElementById('app');
  if (app) app.classList.toggle('inspector-hidden', !next);
  const button = document.getElementById('btnInspector');
  if (button) button.setAttribute('aria-pressed', next ? 'true' : 'false');

  const snapshot = await call('update_settings', { show_inspector: next });
  if (snapshot) apply(snapshot);
}
