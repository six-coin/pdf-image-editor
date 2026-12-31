/* 渲染：把后端快照铺到 DOM 上。
   前端不维护业务数据，快照变了就整体重绘；只有纯视图状态留在这边。 */

import { T } from './bridge.js';
import { bandNode } from './highlight.js';
import { accelFor, setBindings } from './keymap.js';
import { MODE_SELECT, currentMode, setMode } from './modes.js';
import { paintRange } from './range.js';
import { isReadonly, objectsOf, pageGapBefore, pxPerPt, state } from './state.js';
import { editingHeight, editingId, textNode, updateTextMetrics } from './text.js';

const $ = (id) => document.getElementById(id);

// 最近一次滚动到的页。快照落地时不能把页码重置成第 1 页。
let lastPageIndex = 0;

// 角手柄改长宽比（默认等比），边手柄只动一个方向，本来就是为了改长宽比。
const CORNERS = ['tl', 'tr', 'bl', 'br'];
const EDGES = ['n', 's', 'w', 'e'];

export function pageEl(index) {
  return document.querySelector(`.page[data-page="${index}"]`);
}

export function objectEl(id) {
  return document.querySelector(`.obj[data-id="${id}"]`);
}

/* ---------- 文案 ---------- */

export function applyStrings() {
  const table = state.strings;
  document.querySelectorAll('[data-i18n]').forEach((node) => {
    const text = table[node.dataset.i18n];
    if (text !== undefined) node.textContent = text;
  });
  document.querySelectorAll('[data-i18n-title]').forEach((node) => {
    const text = table[node.dataset.i18nTitle];
    if (text !== undefined) node.title = text;
  });
  document.querySelectorAll('[data-i18n-placeholder]').forEach((node) => {
    const text = table[node.dataset.i18nPlaceholder];
    if (text !== undefined) node.placeholder = text;
  });
  document.querySelectorAll('[data-i18n-aria]').forEach((node) => {
    const text = table[node.dataset.i18nAria];
    if (text !== undefined) node.setAttribute('aria-label', text);
  });
}

/* ---------- 主题 ---------- */

export function applyTheme(theme) {
  const next = theme === 'dark' ? 'dark' : 'light';
  state.view.theme = next;
  document.documentElement.dataset.theme = next;
  try {
    localStorage.setItem('appTheme', next);
  } catch (error) {
    /* 隐私模式下写不进去，不影响使用 */
  }
}

/* ---------- 主入口 ---------- */

// 签名决定要不要重建 DOM。图片要带 image（外部编辑只换内容、不动几何），
// 文本框要带文字与样式（改一个字也得重排），荧光带只认几何与颜色。
function signature(objects) {
  return objects
    .map((o) => {
      const box = `${o.x},${o.y},${o.w},${o.h},${o.z},${o.page}`;
      if (o.kind === 'text') {
        const runs = (o.runs || []).map((run) => run.join('\u0001')).join('\u0002');
        return `t${o.id}:${box}:${o.size}:${o.line_height}:${o.color}:${runs}`;
      }
      if (o.kind === 'highlight') return `h${o.id}:${box}:${o.color}`;
      return `i${o.id}:${o.image}:${box}`;
    })
    .join('|');
}

export function apply(data) {
  if (!data) return;
  // 只认更新的版本：晚到的旧回包直接作废，不会把已经删掉的对象复活。
  if (typeof data.rev === 'number') {
    if (data.rev < state.rev) return;
    state.rev = data.rev;
  }
  if (state.view.gesture) {
    // 拖拽/缩放过程中不重建 DOM（会把正在拖的节点换掉），结束时统一补一次。
    state.stale = true;
    return;
  }
  const previous = state.data;
  const rebuilt =
    !previous ||
    previous.doc.generation !== data.doc.generation ||
    previous.pages.length !== data.pages.length;
  const changed = !previous || signature(previous.objects) !== signature(data.objects);
  const selectionChanged =
    !previous || previous.selection.join() !== data.selection.join();

  state.data = data;
  setBindings(data.keybindings);
  applyTheme(data.theme);
  if (data.doc && data.doc.readonly && currentMode() !== MODE_SELECT) setMode(MODE_SELECT);
  if (data.language) document.documentElement.lang = data.language;
  applyChrome();

  if (rebuilt) {
    buildPages();
    layoutPages();
    renderObjects();
    document.dispatchEvent(new CustomEvent('pages:rebuilt'));
  } else {
    layoutPages();
    if (changed) renderObjects();
    else if (selectionChanged) applySelection();
  }

  renderInspector();
  applyShortcutHints();
  renderGroupBox();
  document.dispatchEvent(new CustomEvent('selection:changed'));
}

function applyChrome() {
  const doc = state.data.doc;
  const hasDoc = doc.page_count > 0;
  const readonly = Boolean(doc.readonly);

  $('empty').hidden = hasDoc;
  $('pages').hidden = !hasDoc;

  document.querySelectorAll('[data-act="save"]').forEach((b) => {
    b.disabled = !hasDoc || !doc.can_save || readonly;
  });
  document
    .querySelectorAll(
      '[data-act="save-as"], [data-act="export"], [data-act="reload"], ' +
        '[data-act="export-original"], [data-act="export-marks"], ' +
        '[data-act="import-marks-page"], [data-act="import-marks-doc"]'
    )
    .forEach((b) => {
      b.disabled = !hasDoc || readonly;
    });
  document.querySelectorAll('[data-act="add-page"]').forEach((b) => {
    b.disabled = !hasDoc || readonly;
  });
  document.querySelectorAll('[data-act="close-doc"]').forEach((b) => {
    b.disabled = !hasDoc;
  });
  document.querySelectorAll('[data-act="undo"]').forEach((b) => {
    b.disabled = !state.data.history.can_undo || readonly;
  });
  document.querySelectorAll('[data-act="redo"]').forEach((b) => {
    b.disabled = !state.data.history.can_redo || readonly;
  });
  // 只读文档只保留选择工具；文本与荧光笔工具会新建/修改内容，直接禁用。
  document.querySelectorAll('[data-act="mode-text"], [data-act="mode-highlight"]').forEach((b) => {
    b.disabled = readonly;
  });

  const nameBox = $('docName');
  nameBox.hidden = !hasDoc;
  $('docTitle').textContent = doc.name || '';
  $('docTitle').title = doc.path || '';
  $('dirtyDot').classList.toggle('hidden', !doc.dirty);
  const badge = $('readonlyBadge');
  if (badge) badge.classList.toggle('hidden', !readonly);

  const showInspector = hasDoc && Boolean(state.data.show_inspector);
  const app = $('app');
  app.classList.toggle('inspector-hidden', !showInspector);
  // 八个手柄与多选都是纯样式开关：手柄始终在 DOM 里，靠 class 决定显示哪些。
  app.classList.toggle('eight-handles', Boolean(state.data.eight_handles));
  app.classList.toggle('multi-select', (state.data.selection || []).length > 1);
  const toggle = $('btnInspector');
  if (toggle) {
    toggle.disabled = !hasDoc;
    toggle.setAttribute('aria-pressed', showInspector ? 'true' : 'false');
  }

  renderZoom();
  renderPageIndicator(lastPageIndex);
  syncQuickRanges();
}

/** 属性栏底部的两条常用拖动条：值、范围和填充比例都跟快照走。 */
function syncQuickRanges() {
  if (!state.data) return;
  const span = $('quickSpan');
  const trim = $('quickTrim');
  if (!span || !trim) return;

  const limits = state.data.limits || {};
  const defaults = state.data.defaults || {};
  const spanLimits = limits.table_min_span || [20, 340];
  const trimLimits = limits.trim_threshold || [64, 255];
  const spanValue = Number(state.data.table_min_span ?? defaults.table_min_span ?? 170);
  const trimValue = Number(state.data.trim_threshold ?? defaults.trim_threshold ?? 227);

  span.min = String(spanLimits[0]);
  span.max = String(spanLimits[1]);
  trim.min = String(trimLimits[0]);
  trim.max = String(trimLimits[1]);
  span.value = String(spanValue);
  trim.value = String(trimValue);
  paintRange(span);
  paintRange(trim);

  const spanOutput = $('quickSpanValue');
  const trimOutput = $('quickTrimValue');
  if (spanOutput) spanOutput.textContent = `${spanValue} px`;
  if (trimOutput) trimOutput.textContent = String(trimValue);
}

/** 底部页码浮标 + 属性栏底部的页码。视口滚动时由 canvas.js 调用。 */
export function renderPageIndicator(index) {
  lastPageIndex = index;
  const total = state.data ? state.data.pages.length : 0;
  const text = total
    ? T('page.indicator', { current: Math.min(total, Math.max(1, index + 1)), total })
    : '';

  const chip = $('pageChip');
  if (chip) {
    chip.hidden = total === 0;
    if (total) chip.textContent = text;
  }

  const footer = $('inspectorPage');
  if (footer) footer.textContent = text;

  const jump = $('pageJump');
  if (jump) jump.max = String(Math.max(1, total));
}

export function renderZoom() {
  const input = $('zoomValue');
  if (!input) return;
  // 正在输入时不要覆盖用户敲的内容
  if (document.activeElement === input) return;
  // 缩放预览期间显示的是屏幕上的比例，不是已排版的比例——否则滚轮还在滚，
  // 输入框里的数字要等落地才跟得上。
  const zoom = state.view.zoomPreview ?? state.view.zoom;
  input.value = `${Math.round(zoom * 100)}%`;
}

/* ---------- 语言切换后的动态文案 ---------- */

/** 页上的「本页有 N 张旋转图片」提示（挂在页元素本身，没有可见角标）。 */
function applyPageTitles() {
  if (!state.data) return;
  for (const info of state.data.pages) {
    if (!info.locked) continue;
    const section = pageEl(info.index);
    if (section) section.title = T('page.locked', { count: info.locked });
  }
}

/**
 * 把用 T() 现算的文案全部重建一遍。
 *
 * 带 data-i18n 的静态节点由 applyStrings() 处理；属性栏按钮、页码浮标、分割条
 * 键位提示、页面角标都是渲染时现查表的，字符串表换了不会自己更新——不重建的话
 * 它们会一直停在上一种语言，切两次就成了「和当前语言相反」。
 */
export function refreshTexts() {
  if (!state.data) return;
  renderInspector();
  applyShortcutHints();
  renderPageIndicator(lastPageIndex);
  applyPageTitles();
}

/* ---------- 页面 ---------- */

function buildPages() {
  const box = $('pages');
  box.innerHTML = '';
  for (const info of state.data.pages) {
    const section = document.createElement('section');
    section.className = 'page loading';
    section.dataset.page = String(info.index);

    const img = document.createElement('img');
    img.className = 'page-bg';
    img.alt = '';
    img.draggable = false;

    const objects = document.createElement('div');
    objects.className = 'objects';

    const overlay = document.createElement('canvas');
    overlay.className = 'overlay';

    const guides = document.createElement('canvas');
    guides.className = 'guides';

    // 页与页之间不画页码：页码在底部的浮标和属性栏里都有，页间只留空白。
    // 旋转图片被保留的页仍然可查——提示挂在页本身，鼠标停上去能看到。
    section.append(img, objects, guides, overlay);
    if (info.locked > 0) {
      section.classList.add('locked');
      section.title = T('page.locked', { count: info.locked });
    }
    box.appendChild(section);
  }
}

export function layoutPages() {
  if (!state.data) return;
  const k = pxPerPt();
  // 页间距按纸面高度的固定比例定值、跟着缩放走：每页用自己的上外边距，
  // 相邻页高度不同时也能各自算准，不用 flex 的 rowGap（它只能是一个值）。
  const box = $('pages');
  if (box) box.style.rowGap = '0px';
  for (const info of state.data.pages) {
    const el = pageEl(info.index);
    if (!el) continue;
    el.style.marginTop = info.index === 0 ? '0px' : `${pageGapBefore(info.index)}px`;
    el.style.width = `${info.w * k}px`;
    el.style.height = `${info.h * k}px`;
    resizeOverlay(el, info);
  }
  positionObjects();
  positionGroupBox();
  document.dispatchEvent(new CustomEvent('layout:done'));
}

/** 只改已有节点的位置，不重建 DOM——缩放时用，避免图片反复重新解码。 */
export function positionObjects() {
  if (!state.data) return;
  const k = pxPerPt();
  for (const obj of state.data.objects) {
    const el = objectEl(obj.id);
    if (!el) continue;
    el.style.left = `${obj.x * k}px`;
    el.style.top = `${obj.y * k}px`;
    el.style.width = `${obj.w * k}px`;
    el.style.height = `${obj.h * k}px`;
    // 文本框的行内尺寸是写死的 px，缩放时要跟着重算，否则文字不跟着放大。
    if (obj.kind === 'text') updateTextMetrics(el, obj, k);
  }
}

function resizeOverlay(el, info) {
  const canvas = el.querySelector('.overlay');
  if (!canvas) return;
  const dpr = state.view.dpr;
  const width = Math.max(1, Math.round(info.w * pxPerPt() * dpr));
  const height = Math.max(1, Math.round(info.h * pxPerPt() * dpr));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  canvas.style.width = '100%';
  canvas.style.height = '100%';
}

export function renderObjects(onlyIndex = null) {
  if (!state.data) return;
  const k = pxPerPt();
  for (const info of state.data.pages) {
    if (onlyIndex !== null && info.index !== onlyIndex) continue;
    const el = pageEl(info.index);
    if (!el) continue;
    const box = el.querySelector('.objects');
    if (!box) continue;
    box.innerHTML = '';
    for (const obj of objectsOf(info.index)) {
      box.appendChild(objectNode(obj, k));
    }
  }
}

function objectNode(obj, k) {
  if (obj.kind === 'text') return textNode(obj, k);
  if (obj.kind === 'highlight') return bandNode(obj, k);

  const node = document.createElement('div');
  node.className = 'obj';
  node.dataset.id = obj.id;
  node.style.left = `${obj.x * k}px`;
  node.style.top = `${obj.y * k}px`;
  node.style.width = `${obj.w * k}px`;
  node.style.height = `${obj.h * k}px`;

  const img = document.createElement('img');
  img.src = obj.src;
  img.alt = '';
  img.draggable = false;
  node.appendChild(img);

  const handles = document.createElement('div');
  handles.className = 'handles';
  // 八个都建出来：四个角 + 四条边的中点。关掉「八个手柄」时由 CSS 藏掉边手柄，
  // 不用重建 DOM，切换是即时的。
  for (const corner of [...CORNERS, ...EDGES]) {
    const grip = document.createElement('i');
    grip.className = 'grip';
    grip.dataset.corner = corner;
    handles.appendChild(grip);
  }
  node.appendChild(handles);

  if (state.data.selection.includes(obj.id)) node.classList.add('selected');
  return node;
}

/* ---------- 选择 ---------- */

export function applySelection(ids = null) {
  const selected = new Set(ids || (state.data && state.data.selection) || []);
  document.querySelectorAll('.obj').forEach((el) => {
    el.classList.toggle('selected', selected.has(el.dataset.id));
  });
  // 多选时小框不放手柄，只有外面的大框有——类名跟着选择走，拖框选时也一致。
  const app = document.getElementById('app');
  if (app) app.classList.toggle('multi-select', selected.size > 1);
}

export function selectedIds() {
  return (state.data && state.data.selection) || [];
}

/** 当前选中的对象，按文档顺序返回。 */
export function selectedObjects() {
  if (!state.data) return [];
  const ids = new Set(state.data.selection || []);
  return state.data.objects.filter((o) => ids.has(o.id));
}

/** 选中对象的并集包围盒（pt）。少于两个对象时返回 null——单个对象用手柄就够。 */
export function selectionBounds() {
  const objects = selectedObjects();
  if (objects.length < 2) return null;
  return boundsOf(objects);
}

/** 编辑中的文本框高度变了：只改属性栏的尺寸一行，不重建整个面板。 */
export function updateLiveTextSize(id, w, h) {
  if (!state.data) return;
  const selection = state.data.selection || [];
  if (selection.length !== 1 || selection[0] !== id) return;
  const cell = document.querySelector('#inspectorBody dd[data-live="size"]');
  if (cell) cell.textContent = `${w.toFixed(1)} × ${h.toFixed(1)}`;
}

function boundsOf(objects) {
  let x0 = Infinity;
  let y0 = Infinity;
  let x1 = -Infinity;
  let y1 = -Infinity;
  for (const obj of objects) {
    x0 = Math.min(x0, obj.x);
    y0 = Math.min(y0, obj.y);
    x1 = Math.max(x1, obj.x + obj.w);
    y1 = Math.max(y1, obj.y + obj.h);
  }
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0, page: objects[0].page };
}

/* ---------- 多选组框 ---------- */

function placeGroupBox(box, bounds) {
  const k = pxPerPt();
  box.style.left = `${bounds.x * k}px`;
  box.style.top = `${bounds.y * k}px`;
  box.style.width = `${bounds.w * k}px`;
  box.style.height = `${bounds.h * k}px`;
}

/** 多选时的大框：每张图保留自己的小框，外面再套一个可整体缩放的组框。 */
export function renderGroupBox() {
  document.querySelectorAll('.group-box').forEach((el) => el.remove());
  if (!state.data) return;
  const bounds = selectionBounds();
  if (!bounds) return;
  const page = pageEl(bounds.page);
  if (!page) return;

  const box = document.createElement('div');
  box.className = 'group-box';
  box.id = 'groupBox';
  for (const corner of [...CORNERS, ...EDGES]) {
    const grip = document.createElement('i');
    grip.className = 'grip';
    grip.dataset.corner = corner;
    box.appendChild(grip);
  }
  page.appendChild(box);
  placeGroupBox(box, bounds);
}

/** 缩放页面时只挪组框，不重建。 */
export function positionGroupBox() {
  const box = document.getElementById('groupBox');
  if (!box) return;
  const bounds = selectionBounds();
  if (bounds) placeGroupBox(box, bounds);
}

/** 手势期间临时藏起来，免得挡住对象的实时位置。 */
export function setGroupBoxVisible(visible) {
  const box = document.getElementById('groupBox');
  if (box) box.style.display = visible ? '' : 'none';
}

/* ---------- 属性面板 ---------- */

function renderInspector() {
  const body = $('inspectorBody');
  if (!body) return;
  const selection = state.data.selection || [];
  const readonly = isReadonly();

  body.hidden = false;
  body.innerHTML = '';

  if (!selection.length) {
    const note = document.createElement('p');
    note.className = 'empty-hint';
    note.textContent = T('inspector.empty');
    body.append(note);
    if (!readonly) body.appendChild(actionRow(['paste']));
    return;
  }

  if (selection.length > 1) {
    const chosen = selectedObjects();
    // 合并只对图片开放：文本框和荧光带是覆盖层，没有「分辨率」可言，
    // 也不该被压进一张位图。混选时仍然只给删除。
    const imagesOnly = chosen.length > 1 && chosen.every((item) => item.kind === 'image');
    const note = document.createElement('p');
    note.className = 'empty-hint';
    note.textContent = imagesOnly
      ? T('inspector.multi_images', { count: chosen.length })
      : T('inspector.multi');
    body.appendChild(note);
    if (!readonly) {
      body.appendChild(actionRow(imagesOnly ? ['merge', 'trim', 'delete'] : ['delete']));
    }
    return;
  }

  const obj = state.data.objects.find((o) => o.id === selection[0]);
  if (!obj) {
    body.hidden = true;
    return;
  }

  if (obj.kind === 'text' || obj.kind === 'highlight') {
    // 编辑中的文本框高度是实时长的，快照里的 h 还停在提交前，别拿它显示。
    const live = editingId() === obj.id ? editingHeight() : null;
    const height = live === null ? obj.h : live;
    const rows = [
      [T('inspector.page'), String(obj.page + 1)],
      [T('inspector.position'), `${obj.x.toFixed(1)}, ${obj.y.toFixed(1)}`],
      [T('inspector.size'), `${obj.w.toFixed(1)} × ${height.toFixed(1)}`],
    ];
    const table = document.createElement('dl');
    table.className = 'kv';
    for (const [key, value] of rows) {
      const dt = document.createElement('dt');
      dt.textContent = key;
      const dd = document.createElement('dd');
      dd.textContent = value;
      table.append(dt, dd);
    }
    // 文本框编辑时高度随内容变，属性栏的尺寸要能跟着改；其它行不需要。
    const sizeCell = table.querySelectorAll('dd')[2];
    if (sizeCell) sizeCell.dataset.live = 'size';
    body.appendChild(table);
    if (!readonly) body.appendChild(actionRow(['delete']));
    return;
  }

  const thumb = document.createElement('img');
  thumb.className = 'thumb';
  thumb.src = obj.thumb;
  thumb.alt = '';
  body.appendChild(thumb);

  const list = document.createElement('dl');
  list.className = 'kv';
  const rows = [
    [T('inspector.page'), String(obj.page + 1)],
    [T('inspector.position'), `${obj.x.toFixed(1)}, ${obj.y.toFixed(1)}`],
    [T('inspector.size'), `${obj.w.toFixed(1)} × ${obj.h.toFixed(1)}`],
  ];
  for (const [key, value] of rows) {
    const dt = document.createElement('dt');
    dt.textContent = key;
    const dd = document.createElement('dd');
    dd.textContent = value;
    list.append(dt, dd);
  }
  body.appendChild(list);
  if (!readonly) {
    body.appendChild(
      actionRow(['table', 'trim', 'split', 'front', 'back', 'external', 'copy', 'delete'])
    );
  }
}

const ACTIONS = {
  table: ['inspector.table_lines', 'btn sm', 'table'],
  trim: ['inspector.trim', 'btn sm', 'trim'],
  merge: ['inspector.merge', 'btn sm', 'merge'],
  split: ['toolbar.split', 'btn sm', 'split'],
  front: ['toolbar.front', 'btn sm', 'front'],
  back: ['toolbar.back', 'btn sm', 'back'],
  external: ['inspector.external', 'btn sm', 'external'],
  copy: ['inspector.copy_image', 'btn sm', 'copy'],
  delete: ['toolbar.delete', 'btn sm danger-ghost', 'delete'],
  paste: ['edit.paste', 'btn sm', 'paste'],
};

const SPLIT_ACTIONS = {
  'keep-cell': 'split_keep',
  'punch-cell': 'split_punch',
  'fill-cell': 'split_fill',
  'split-all': 'split_all',
  'split-cancel': 'split_cancel',
};

function shortcutTag(accel) {
  if (!accel) return null;
  const kbd = document.createElement('kbd');
  kbd.textContent = accel;
  return kbd;
}

function actionRow(keys) {
  const row = document.createElement('div');
  row.className = 'inspector-actions';
  for (const key of keys) {
    const [label, className, command] = ACTIONS[key];
    const button = document.createElement('button');
    button.className = className;
    button.dataset.act = key;
    button.textContent = T(label);
    const tag = shortcutTag(accelFor('global', command));
    if (tag) button.appendChild(tag);
    row.appendChild(button);
  }
  return row;
}

/** 分割工具条上的按键提示。键位可改，所以每次快照都重刷一遍。 */
export function applyShortcutHints() {
  document.querySelectorAll('#splitBar [data-act]').forEach((button) => {
    const kbd = button.querySelector('kbd');
    if (!kbd) return;
    const command = SPLIT_ACTIONS[button.dataset.act];
    const accel = command ? accelFor('split', command) : '';
    kbd.textContent = accel || '';
    kbd.hidden = !accel;
  });

  // 「更多」菜单里的快捷键提示：键位可改，每次快照重刷一遍。
  document.querySelectorAll('#fileMenu [data-command]').forEach((kbd) => {
    const accel = accelFor('global', kbd.dataset.command);
    kbd.textContent = accel || '';
    kbd.hidden = !accel;
  });
}

/* ---------- 供其它模块使用 ---------- */
