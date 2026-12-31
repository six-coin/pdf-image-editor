/* 导入 .psign 标记。
   当前页导入：只有一页时直接导入，多页时让用户选一页（不预览）。
   整份导入：页数必须与当前文档一致，否则后端直接拒绝。
   目标页已有标记时先问「合并 / 替换」。 */

import { call, T, toast } from './bridge.js';
import { currentPage } from './canvas.js';
import { openModal } from './modal.js';
import { apply } from './render.js';
import { isReadonly, state } from './state.js';

function askExisting(scope) {
  return openModal({
    title: T('import.existing_title'),
    titleKey: 'import.existing_title',
    text: T(scope === 'page' ? 'import.existing_text_page' : 'import.existing_text_doc'),
    narrow: true,
    actions: [
      { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost', i18n: 'dialog.cancel' },
      {
        label: T('import.replace'),
        value: 'replace',
        kind: 'danger-ghost',
        i18n: 'import.replace',
      },
      { label: T('import.merge'), value: 'merge', kind: 'primary', i18n: 'import.merge' },
    ],
  }).then((choice) => (choice === 'merge' || choice === 'replace' ? choice : null));
}

async function pickPsignPage(total) {
  for (;;) {
    const body = document.createElement('div');
    const field = document.createElement('div');
    field.className = 'field';
    const label = document.createElement('label');
    label.textContent = T('import.page_pick_label');
    const input = document.createElement('input');
    input.type = 'number';
    input.min = '1';
    input.max = String(total);
    input.step = '1';
    input.value = '1';
    field.append(label, input);
    body.appendChild(field);

    const pending = openModal({
      title: T('import.page_pick_title'),
      titleKey: 'import.page_pick_title',
      text: T('import.page_pick_text', { total }),
      body,
      narrow: true,
      actions: [
        { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost', i18n: 'dialog.cancel' },
        { label: T('dialog.ok'), value: 'ok', kind: 'primary', i18n: 'dialog.ok' },
      ],
    });
    input.focus();
    input.select();
    const choice = await pending;
    if (choice !== 'ok') return null;
    const value = Number(input.value);
    if (Number.isInteger(value) && value >= 1 && value <= total) return value - 1;
    toast(T('import.invalid_page', { total }), false);
  }
}

export async function importMarksToPage() {
  const data = state.data;
  if (!data || !data.doc.page_count) return;
  if (isReadonly()) {
    toast(T('error.readonly_document'), false);
    return;
  }
  const path = await call('browse_psign');
  if (!path) return;
  const info = await call('psign_info', path);
  if (!info) return;
  if (!info.ok) {
    toast(info.message || T('error.unexpected'), false);
    return;
  }
  let psignPage = 0;
  if (info.pages > 1) {
    psignPage = await pickPsignPage(info.pages);
    if (psignPage === null) return;
  }

  const page = currentPage();
  let result = await call('import_marks_page', path, page, psignPage, 'ask');
  if (!result) return;
  if (!result.ok && result.needs_choice) {
    const mode = await askExisting('page');
    if (!mode) return;
    result = await call('import_marks_page', path, page, psignPage, mode);
    if (!result) return;
  }
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }
  apply(result);
  toast(T('import.done_page', { count: result.count || 0 }));
}

export async function importMarksToDocument() {
  const data = state.data;
  if (!data || !data.doc.page_count) return;
  if (isReadonly()) {
    toast(T('error.readonly_document'), false);
    return;
  }
  const path = await call('browse_psign');
  if (!path) return;

  let result = await call('import_marks_document', path, 'ask');
  if (!result) return;
  if (!result.ok && result.needs_choice) {
    const mode = await askExisting('doc');
    if (!mode) return;
    result = await call('import_marks_document', path, mode);
    if (!result) return;
  }
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }
  apply(result);
  toast(T('import.done_doc', { count: result.count || 0 }));
}
