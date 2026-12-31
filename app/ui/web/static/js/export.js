/* 导出：普通导出页、仅导出原内容、仅导出标记共用一套页码输入与提示。
   页码解析以后端为准，这里只做输入时的即时预览。 */

import { call, T, toast } from './bridge.js';
import { openModal } from './modal.js';
import { state } from './state.js';

/**
 * 输入时的页码预览。
 * ordered 为假时与后端一致：去重、升序；为真时保留输入顺序与重复，
 * 倒序区间（如 5-3）仍视为无效片段。
 */
export function parsePages(text, max, ordered = false) {
  const pages = [];
  const seen = new Set();
  const add = (page) => {
    if (ordered) pages.push(page);
    else seen.add(page);
  };
  const source = String(text || '');
  // 什么都不填时默认导出全部页。
  if (!source.trim()) {
    for (let page = 1; page <= max; page += 1) add(page);
    return ordered ? pages : [...seen].sort((a, b) => a - b);
  }
  // 中文逗号与全角空格都要认，否则预览说「没有可用的页码」而导出却成功。
  const normalized = source
    .replace(/，/g, ',')
    .replace(/[\s\u3000]/g, '');
  for (const raw of normalized.split(',')) {
    if (!raw) continue;
    const range = raw.match(/^(\d+)-(\d+)$/);
    if (range) {
      const start = Number(range[1]);
      const end = Number(range[2]);
      if (start <= end && start >= 1 && end <= max) {
        for (let page = start; page <= end; page += 1) add(page);
      }
    } else if (/^\d+$/.test(raw)) {
      const page = Number(raw);
      if (page >= 1 && page <= max) add(page);
    }
  }
  return ordered ? pages : [...seen].sort((a, b) => a - b);
}

const PROBLEM_KEYS = {
  reversed: 'error.page_range_reversed',
  out_of_range: 'error.page_range_out_of_bounds',
  bad_token: 'error.page_range_bad',
};

/** 被跳过的片段必须列出来：少导了页却不吭声，用户要等打开文件才发现。 */
async function showProblems(problems, total) {
  if (!problems.length) return;

  const body = document.createElement('div');
  body.className = 'warning-list';
  for (const problem of problems) {
    const row = document.createElement('div');
    row.className = 'warning-row';
    const token = document.createElement('span');
    token.className = 'chip warn';
    token.textContent = problem.token;
    const text = document.createElement('span');
    text.textContent = T(PROBLEM_KEYS[problem.code] || 'error.unexpected', {
      token: problem.token,
      total,
    });
    row.append(token, text);
    body.appendChild(row);
  }

  await openModal({
    title: T('export.skipped', { count: problems.length }),
    body,
    narrow: true,
    actions: [{ label: T('dialog.close'), value: 'ok', kind: 'primary' }],
  });
}

const MODES = {
  pages: {
    title: 'export.title',
    hint: 'export.hint',
    action: 'toolbar.export',
    kind: 'pdf',
    call: 'export_pages',
    done: 'export.done',
    filename: (stem) => `${stem}-pages.pdf`,
  },
  original: {
    title: 'export.original_title',
    hint: 'export.original_hint',
    action: 'export.action',
    kind: 'pdf',
    call: 'export_original',
    done: 'export.original_done',
    filename: (stem) => `${stem} - ${T('export.original_suffix')}.pdf`,
  },
  marks: {
    title: 'export.marks_title',
    hint: 'export.marks_hint',
    action: 'export.action',
    kind: 'psign',
    call: 'export_marks',
    done: 'export.marks_done',
    filename: (stem) => `${stem} - ${T('export.marks_suffix')}.psign`,
  },
};

async function openExportDialog(mode) {
  const data = state.data;
  if (!data || !data.doc.page_count) return;
  if (data.doc.readonly) {
    toast(T('error.readonly_document'), false);
    return;
  }
  if (data.doc.dirty) {
    toast(T('error.save_first'), false);
    return;
  }
  const cfg = MODES[mode] || MODES.pages;

  const body = document.createElement('div');
  body.className = 'export-form';

  const input = document.createElement('input');
  input.type = 'text';
  input.placeholder = '1-3,5,7-9';

  const preview = document.createElement('p');
  preview.className = 'hint';

  const refresh = () => {
    const pages = parsePages(input.value, data.doc.page_count, ordered.checked);
    preview.textContent = pages.length
      ? T('export.preview', { count: pages.length, pages: pages.join(', ') })
      : T('export.empty');
  };

  const field = document.createElement('div');
  field.className = 'field';
  const label = document.createElement('label');
  label.textContent = T('export.range');
  field.append(label, input, preview);
  body.appendChild(field);

  const orderedField = document.createElement('div');
  orderedField.className = 'field';
  const switchLabel = document.createElement('label');
  switchLabel.className = 'switch';
  const ordered = document.createElement('input');
  ordered.type = 'checkbox';
  const track = document.createElement('span');
  track.className = 'switch-track';
  const switchText = document.createElement('span');
  switchText.className = 'switch-label';
  switchText.textContent = T('export.ordered');
  switchLabel.append(ordered, track, switchText);
  orderedField.appendChild(switchLabel);
  body.appendChild(orderedField);

  input.addEventListener('input', refresh);
  ordered.addEventListener('change', refresh);
  refresh();

  const choice = await openModal({
    title: T(cfg.title),
    titleKey: cfg.title,
    text: T(cfg.hint),
    body,
    narrow: true,
    actions: [
      { label: T('dialog.cancel'), value: 'cancel', kind: 'ghost', i18n: 'dialog.cancel' },
      { label: T(cfg.action), value: 'ok', kind: 'primary', i18n: cfg.action },
    ],
  });
  if (choice !== 'ok') return;

  const text = input.value.trim();
  const inOrder = ordered.checked;
  if (!parsePages(text, data.doc.page_count, inOrder).length) {
    toast(T('export.empty'), false);
    return;
  }

  const stem = (data.doc.name || 'output.pdf').replace(/\.(pdf|psign)$/i, '');
  const path = await call('browse_save', cfg.filename(stem), cfg.kind);
  if (!path) return;

  const result = await call(cfg.call, text, path, inOrder);
  if (!result) return;
  if (!result.ok) {
    toast(result.message || T('error.unexpected'), false);
    return;
  }
  toast(T(cfg.done, { count: result.pages, path: result.path }));
  await showProblems(result.errors || [], data.doc.page_count);
}

export function openExport() {
  return openExportDialog('pages');
}

export function openExportOriginal() {
  return openExportDialog('original');
}

export function openExportMarks() {
  return openExportDialog('marks');
}
