/* 文本框：渲染、编辑、浮动工具栏。
 *
 * 屏幕上的位置与 PDF 里的位置来自同一份排版数据——后端算出「第几行、基线在
 * 哪儿、每个字段从哪个 x 开始」，这里只负责照着画。所以不存在「屏幕换行、
 * PDF 不换行」的偏差。
 *
 * 工具栏钉在文本框左上角：选中就出现。编辑时改的是选区与整框样式，未编辑时
 * 改的是整框样式。
 *
 * 编辑层本身在 `textedit.js`：那边是「模型 → DOM」的单向投影，换行、粘贴、
 * 撤销都在模型上做。这里只负责开/关编辑层、把结果交回后端、以及工具栏。
 */

import { call, T } from './bridge.js';
import { selectBox } from './controls.js';
import { mountFloat, placeFloat } from './floatbar.js';
import { MODE_SELECT, setMode } from './modes.js';
import { apply, applySelection, objectEl, pageEl, updateLiveTextSize } from './render.js';
import { isReadonly, pxPerPt, state } from './state.js';
import { createEditor } from './textedit.js';

const MIN_SIZE = 6;
const MAX_SIZE = 200;
const MIN_LINE_HEIGHT = 0.8;
const MAX_LINE_HEIGHT = 6;

let editing = null; // { id, obj, node, editor, page, style }
let bar = null; // { el, id, live, target }
// 「当前默认值」：上一个编辑过的文本框的样式。打开新文档时清空，用户看不见。
let currentDefault = null;

/* ---------- 小工具 ---------- */

function paletteHex(kind, key) {
  const palette = (state.data && state.data.palette) || {};
  const list = palette[kind] || [];
  const hit = list.find((item) => item.key === key);
  return hit ? hit.hex : '#000000';
}

function cssFont(key) {
  const fonts = (state.data && state.data.fonts) || [];
  const hit = fonts.find((item) => item.key === key);
  // 用后端给的整条字体栈，不只写主字体名：微软雅黑没有 ₀₁₂₃₄₅₆₇₈₉，浏览器
  // 自己去挑回退字体就会和落盘的字形分叉（PDF 里是衬线下标）。
  return hit ? hit.stack || hit.css : 'sans-serif';
}

function defaults() {
  const data = (state.data && state.data.defaults) || {};
  return {
    font: data.text_font || 'msyh',
    size: data.text_size_px || 14,
    color: data.text_color || 'blue',
    line_height: data.text_line_height || 1.15,
    width: ((data.text_width_mm || 45) * 72) / 25.4,
  };
}

/** 文本框第一段的字体；没有段时用新建默认值。 */
function boxFont(obj) {
  return (obj.runs && obj.runs[0] && obj.runs[0][1]) || defaults().font;
}

/* ---------- 渲染 ---------- */

export function textNode(obj, k) {
  const node = document.createElement('div');
  node.className = 'obj text-box';
  node.dataset.id = obj.id;
  node.dataset.kind = 'text';
  node.style.left = `${obj.x * k}px`;
  node.style.top = `${obj.y * k}px`;
  node.style.width = `${obj.w * k}px`;
  node.style.height = `${obj.h * k}px`;
  node.style.color = obj.hex;

  const sizePx = obj.size * 0.75 * k;
  const lineHeight = obj.line_height * obj.size * 0.75 * k;
  (obj.lines || []).forEach((line, index) => {
    const row = document.createElement('div');
    row.className = 'text-line';
    row.style.top = `${index * lineHeight}px`;
    row.style.height = `${lineHeight}px`;
    row.style.lineHeight = `${lineHeight}px`;
    row.style.fontSize = `${sizePx}px`;
    for (const [text, font, x] of line.runs || []) {
      const span = document.createElement('span');
      span.textContent = text;
      span.style.left = `${x * k}px`;
      span.style.fontFamily = cssFont(font);
      row.appendChild(span);
    }
    node.appendChild(row);
  });

  const handles = document.createElement('div');
  handles.className = 'handles';
  // 文本框只能改宽度：左右各一个手柄，上下不给。
  for (const corner of ['w', 'e']) {
    const grip = document.createElement('i');
    grip.className = 'grip';
    grip.dataset.corner = corner;
    handles.appendChild(grip);
  }
  node.appendChild(handles);

  if ((state.data.selection || []).includes(obj.id)) node.classList.add('selected');
  return node;
}

/** 缩放时只改内部尺寸，不重建 DOM——否则每滚一下滚轮所有文字都要重新排版。 */
export function updateTextMetrics(node, obj, k) {
  const sizePx = obj.size * 0.75 * k;
  const lineHeight = obj.line_height * obj.size * 0.75 * k;
  const rows = node.querySelectorAll('.text-line');
  rows.forEach((row, index) => {
    row.style.top = `${index * lineHeight}px`;
    row.style.height = `${lineHeight}px`;
    row.style.lineHeight = `${lineHeight}px`;
    row.style.fontSize = `${sizePx}px`;
  });
  const lines = obj.lines || [];
  rows.forEach((row, index) => {
    const line = lines[index];
    if (!line) return;
    row.querySelectorAll('span').forEach((span, slot) => {
      const run = (line.runs || [])[slot];
      if (run) span.style.left = `${run[2] * k}px`;
    });
  });
}

/* ---------- 编辑 ---------- */

export function isEditing() {
  return Boolean(editing);
}

export function editingId() {
  return editing ? editing.id : null;
}

/** 编辑中的实时高度（pt）。属性栏的尺寸一行用它，别停在提交前的旧值上。 */
export function editingHeight() {
  return editing ? editing.height : null;
}

/** 编辑层高度变了：同步属性栏的尺寸，并让工具栏跟着走。 */
function onEditorHeight(id, heightPt) {
  if (!editing || editing.id !== id) return;
  editing.height = heightPt;
  updateLiveTextSize(id, editing.obj.w, heightPt);
  placeBar();
}

export async function beginEdit(obj) {
  if (isReadonly()) return;
  if (!obj || obj.kind !== 'text') return;
  if (editing && editing.id === obj.id) return;
  await commitEdit();
  if (editing) return; // 等待期间又开了另一个，别抢

  const node = objectEl(obj.id);
  if (!node) return;
  const baseFont = boxFont(obj);
  const style = {
    size: obj.size,
    color: obj.color,
    line_height: obj.line_height,
  };
  const editor = mountEditor(obj, node, { runs: obj.runs || [], style, baseFont });

  editing = {
    id: obj.id,
    obj,
    node,
    editor,
    page: obj.page,
    baseFont,
    height: editor.height() / pxPerPt(),
    style,
  };
  // 「当前默认值」跟着这个框走：下一个新建的文本框就用这一套。
  currentDefault = {
    font: baseFont,
    size: obj.size,
    color: obj.color,
    line_height: obj.line_height,
    width: obj.w,
  };

  editor.focus();
  editor.caretToEnd();
  syncTextBar();
}

/** 在对象节点里挂一个编辑层。节点原有内容会被清掉。 */
function mountEditor(obj, node, { runs, style, baseFont }) {
  node.classList.add('editing');
  return createEditor({
    host: node,
    runs,
    baseFont,
    style,
    k: pxPerPt(),
    fontCss: cssFont,
    colorHex: (key) => paletteHex('text', key),
    onHeight: (height) => onEditorHeight(obj.id, height),
    onEscape: exitEditToSelect,
    onCommit: () => commitEdit(),
  });
}

/** 编辑完还是设置里的默认文本：这个框只是占位，删掉。 */
function defaultText() {
  return String((state.data && state.data.defaults && state.data.defaults.text_default) || '');
}

function sameRuns(left, right) {
  if (left.length !== right.length) return false;
  return left.every(
    (run, index) => run.text === right[index][0] && run.font === right[index][1]
  );
}

export async function commitEdit() {
  if (!editing) return;
  const current = editing;
  editing = null;

  const runs = current.editor.runs();
  const style = current.editor.style();
  const joined = runs.map((run) => run.text).join('');

  // 内容还是默认文本：这个框没被真正编辑过，交回后端删掉。
  const preset = defaultText();
  const placeholder = Boolean(preset.trim()) && joined.trim() === preset.trim();

  // 进去看一眼又出来不该留下一条撤销记录。空框（runs 为空）仍然要走一次，
  // 让后端把它删掉。
  const unchanged =
    runs.length &&
    sameRuns(runs, current.obj.runs || []) &&
    style.size === current.obj.size &&
    style.color === current.obj.color &&
    style.line_height === current.obj.line_height;
  if (unchanged && !placeholder) {
    restoreTextNode(current);
    syncTextBar();
    return;
  }

  const snapshot = await call('update_text', current.id, runs, style, true);
  if (snapshot) {
    apply(snapshot);
    // 回包没重建这一页（例如签名没变）：编辑层要自己收掉，否则界面会停在
    // 「看着还在编辑、其实 editing 已经是 null」的状态。
    if (current.node.isConnected && current.node.classList.contains('editing')) {
      restoreTextNode(current);
    }
  } else {
    restoreTextNode(current);
  }
}

/**
 * Esc：结束编辑 → 切到选择模式 → 选中这个框。
 *
 * 直接提交再取消选中会让人愣一下：想接着拖这个框，还得再点一次。切到选择模式
 * 之后框就带着手柄，方向键、拖动立刻可用。
 */
async function exitEditToSelect() {
  const current = editing;
  if (!current) return;
  const id = current.id;
  await commitEdit();
  setMode(MODE_SELECT);
  if (!state.data) return;
  // 内容还是默认文本时框已经被删掉了，没什么可选。
  const alive = (state.data.objects || []).some((obj) => obj.id === id);
  if (!alive) return;
  const snapshot = await call('select', [id]);
  if (snapshot) apply(snapshot);
}

/** 把编辑层换回按模型渲染的普通文本框。 */
function restoreTextNode(current) {
  if (current.editor) current.editor.destroy();
  current.node.classList.remove('editing');
  if (!current.node.isConnected) return;
  current.node.replaceWith(textNode(current.obj, pxPerPt()));
}

/* ---------- 浮动工具栏 ---------- */

function selectedText() {
  if (!state.data) return null;
  const ids = state.data.selection || [];
  if (ids.length !== 1) return null;
  const obj = state.data.objects.find((item) => item.id === ids[0]);
  return obj && obj.kind === 'text' ? obj : null;
}

/** 工具栏现在该跟着谁：编辑中的框优先，否则是唯一选中的文本框。 */
function barTarget() {
  if (isReadonly()) return null;
  if (editing) {
    return {
      id: editing.id,
      obj: editing.obj,
      live: true,
      font: editing.editor.caretFont(),
      style: editing.style,
    };
  }
  const obj = selectedText();
  if (!obj) return null;
  return {
    id: obj.id,
    obj,
    live: false,
    font: boxFont(obj),
    style: { size: obj.size, color: obj.color, line_height: obj.line_height },
  };
}

function hideBar() {
  if (bar) {
    bar.el.remove();
    bar = null;
  }
}

function placeBar() {
  if (!bar || !bar.target) return;
  // 编辑中框的高度是随内容实时变的，不能再用快照里的旧 h。
  const obj = bar.target.obj;
  const height = bar.target.live && editing ? editing.height : obj.h;
  placeFloat(bar.el, { page: obj.page, x: obj.x, y: obj.y, w: obj.w, h: height });
}

function tapButton(label, title, onClick) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'step';
  button.textContent = label;
  if (title) button.title = title;
  // mousedown 不抢焦点：否则点一下工具条，编辑框里的选区就没了。
  button.addEventListener('mousedown', (event) => event.preventDefault());
  button.addEventListener('click', onClick);
  return button;
}

function numberInput(value, min, max, step, onCommit) {
  const input = document.createElement('input');
  input.type = 'number';
  input.className = 'num';
  input.min = String(min);
  input.max = String(max);
  input.step = String(step);
  input.value = String(value);
  input.addEventListener('mousedown', (event) => event.stopPropagation());
  const commit = () => {
    const parsed = Number(input.value);
    input.value = String(onCommit(Number.isFinite(parsed) ? parsed : null));
  };
  input.addEventListener('change', commit);
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      event.preventDefault();
      commit();
      input.blur();
    }
  });
  return input;
}

function buildBar(target) {
  const page = pageEl(target.obj.page);
  if (!page) return;

  const el = document.createElement('div');
  el.className = 'float-bar';
  el.dataset.role = 'text-bar';
  el.addEventListener('mousedown', (event) => event.preventDefault());

  const fonts = ((state.data && state.data.fonts) || []).map((font) => ({
    value: font.key,
    label: T(`font.${font.key}`),
  }));
  // 工具条会跨多次快照复用；回调里不能再用 buildBar 时捕获的旧对象，
  // 否则改完文字再改字体/字号，会把旧内容一起写回去。
  const liveTarget = () => (bar && bar.id === target.id ? bar.target : target);
  const picker = selectBox(
    fonts,
    target.font,
    async (value) => {
      const current = liveTarget();
      try {
        const changed = current.live
          ? await applyFont(value)
          : await applyFontToBox(current.obj, value);
        // 一个字符都换不了时，把下拉框退回真实字体，别停在一个没生效的选项上。
        if (!changed && bar && bar.picker) {
          bar.picker.setValue(current.live ? current.font : boxFont(current.obj));
        }
      } catch (error) {
        if (bar && bar.picker) {
          bar.picker.setValue(current.live ? current.font : boxFont(current.obj));
        }
      }
    },
    // 选中项和显示值相同时也要执行：下拉框显示的是「光标处的字体」，全选一段
    // 混排文字时它可能正好是目标字体，但选区里还有别的字体的字符。
    { reapply: true }
  );
  picker.addEventListener('mousedown', (event) => event.stopPropagation());
  el.appendChild(picker);

  // 字号：一点一点调，整数。
  const sizeInput = numberInput(target.style.size, MIN_SIZE, MAX_SIZE, 1, (value) => {
    const current = liveTarget();
    return setSize(current, value === null ? current.style.size : value);
  });
  const minus = tapButton('−', T('text.size'), () => {
    const current = liveTarget();
    sizeInput.value = String(setSize(current, current.style.size - 1));
  });
  const plus = tapButton('+', T('text.size'), () => {
    const current = liveTarget();
    sizeInput.value = String(setSize(current, current.style.size + 1));
  });
  const sizeBox = document.createElement('div');
  sizeBox.style.display = 'flex';
  sizeBox.style.alignItems = 'center';
  sizeBox.style.gap = '2px';
  sizeBox.append(minus, sizeInput, plus);
  el.appendChild(sizeBox);

  // 行高：字号倍数，允许两位小数。
  const lineInput = numberInput(
    target.style.line_height,
    MIN_LINE_HEIGHT,
    MAX_LINE_HEIGHT,
    0.05,
    (value) => {
      const current = liveTarget();
      return setLineHeight(current, value === null ? current.style.line_height : value);
    }
  );
  lineInput.title = T('text.line_height');
  lineInput.classList.add('line-height');
  el.appendChild(lineInput);

  const sep = document.createElement('span');
  sep.className = 'sep';
  el.appendChild(sep);

  for (const color of ((state.data && state.data.palette) || {}).text || []) {
    const swatch = document.createElement('button');
    swatch.type = 'button';
    swatch.className = 'swatch' + (color.key === target.style.color ? ' active' : '');
    swatch.style.background = color.hex;
    swatch.dataset.color = color.key;
    swatch.title = T(`color.${color.key}`);
    swatch.addEventListener('mousedown', (event) => event.preventDefault());
    swatch.addEventListener('click', () => setColor(liveTarget(), color.key));
    el.appendChild(swatch);
  }

  mountFloat(el);
  bar = { el, id: target.id, live: target.live, target, picker, sizeInput, lineInput };
  placeBar();
}

export function syncTextBar() {
  const target = barTarget();
  if (!target) {
    hideBar();
    return;
  }
  if (bar && bar.id === target.id && bar.live === target.live) {
    bar.target = target;
    if (bar.picker && bar.picker.dataset.value !== target.font) bar.picker.setValue(target.font);
    // 撤销/重做或外部改动会换掉样式；输入框没在编辑时跟着回填，别停在旧值上。
    if (bar.sizeInput && document.activeElement !== bar.sizeInput) {
      bar.sizeInput.value = String(target.style.size);
    }
    if (bar.lineInput && document.activeElement !== bar.lineInput) {
      bar.lineInput.value = String(Number(target.style.line_height.toFixed(2)));
    }
    bar.el.querySelectorAll('.swatch').forEach((node) => {
      node.classList.toggle('active', node.dataset.color === target.style.color);
    });
    placeBar();
    return;
  }
  hideBar();
  buildBar(target);
}

/* ---------- 改样式 ---------- */

function setSize(target, value) {
  const next = Math.min(MAX_SIZE, Math.max(MIN_SIZE, Math.round(Number(value) || 0)));
  target.style.size = next;
  // 编辑层可能刚好在这一次点击之前被收掉了，用 target.live 当唯一依据不够。
  if (target.live && editing) editing.editor.setStyle({ size: next });
  else applyStyleToBox(target.obj, { size: next });
  return next;
}

function setLineHeight(target, value) {
  const raw = Number(value);
  if (!Number.isFinite(raw)) return Number(target.style.line_height.toFixed(2));
  const next = Math.min(MAX_LINE_HEIGHT, Math.max(MIN_LINE_HEIGHT, raw));
  target.style.line_height = Math.round(next * 100) / 100;
  if (target.live && editing) {
    editing.editor.setStyle({ line_height: target.style.line_height });
  } else {
    applyStyleToBox(target.obj, { line_height: target.style.line_height });
  }
  return Number(target.style.line_height.toFixed(2));
}

function setColor(target, key) {
  target.style.color = key;
  if (target.live && editing) editing.editor.setStyle({ color: key });
  else applyStyleToBox(target.obj, { color: key });
  if (bar) {
    bar.el.querySelectorAll('.swatch').forEach((node) => {
      node.classList.toggle('active', node.dataset.color === key);
    });
  }
}

async function applyStyleToBox(obj, patch) {
  const snapshot = await call('update_text', obj.id, obj.runs, {
    size: patch.size ?? obj.size,
    color: patch.color ?? obj.color,
    line_height: patch.line_height ?? obj.line_height,
  });
  if (snapshot) apply(snapshot);
}

async function applyFontToBox(obj, key) {
  const snapshot = await call('set_text_font', obj.id, key);
  if (snapshot) apply(snapshot);
  return Boolean(snapshot && snapshot.changed);
}

/**
 * 给选区（或光标后面要敲的字）换字体。返回是否真的改了。
 *
 * 选区里逐段问后端有没有目标字体的字形：能换的换，缺字形的保留原字体。
 * 不能直接给整段套新字体——MuPDF 保存时会静默回退，屏幕和落盘的字形就对不上。
 */
async function applyFont(key) {
  if (!editing) return false;
  const editor = editing.editor;
  const picked = editor.selectionRuns();
  const hasText = picked.some((run) => run.text);
  if (!hasText) {
    // 光标塌着：记下字体，下一个字用它。模型里还没有文字，所以不动撤销栈。
    editor.setPendingFont(key);
    if (bar && bar.picker) bar.picker.setValue(key);
    return true;
  }

  const result = await call(
    'retarget_runs',
    key,
    picked.map((run) => [run.text, run.font])
  );
  if (!result || !result.ok) return false;
  const retargeted = (result.runs || []).filter(([text]) => text);
  if (!retargeted.length) return false;
  // 一个字符都换不了（比如整段中文选 Times）：不动 DOM，让工具栏退回原字体。
  if (!retargeted.some(([, family]) => family === result.font)) return false;
  // 等回包期间编辑层可能已经关了。
  if (!editing || editing.editor !== editor) return false;

  editor.replaceSelection(retargeted.map(([text, font]) => ({ text, font })));
  return true;
}

/* ---------- 对外动作 ---------- */

export function resetTextDefaults() {
  currentDefault = null;
}

/** 新建一个文本框，落点由调用方给（文本模式下单击空白）。 */
export async function createTextAt(pageIndex, x, y, { blank = false } = {}) {
  if (isReadonly()) return;
  await commitEdit();
  const style = currentDefault || defaults();
  const preset = (state.data && state.data.defaults && state.data.defaults.text_default) || '';
  const text = blank ? '' : String(preset);
  const snapshot = await call('create_text', pageIndex, x, y, style, text);
  if (!snapshot) return;
  apply(snapshot);
  const obj = snapshot.created
    ? snapshot.objects.find((item) => item.id === snapshot.created)
    : null;
  if (obj) beginEdit(obj);
}

export function bindText() {
  // 点了框外面就提交：比监听 blur 可靠——点工具条、拖滚动条都不该结束编辑。
  document.addEventListener(
    'pointerdown',
    (event) => {
      if (!editing) return;
      if (editing.node.contains(event.target)) return;
      if (bar && bar.el.contains(event.target)) return;
      // 属性栏里的删除等动作要依赖当前选择，不能先把选择清掉。
      if (event.target.closest && event.target.closest('#inspector')) {
        commitEdit();
        return;
      }
      const inViewport = event.target.closest && event.target.closest('#viewport');
      if (inViewport) {
        // 拦的只是画布上的那一下：否则「文本模式点空白建新框」会跟着触发，
        // 点一下空白就多出一个空文本框。左栏、顶栏的按钮不在画布里，不能被拦。
        event.stopPropagation();
      }
      // 点文本框以外：结束编辑并取消选中。不新建文本框，也不把手势留给画布。
      commitEdit().then(() => {
        applySelection([]);
        call('select', []).then((snapshot) => snapshot && apply(snapshot));
      });
    },
    true
  );

  document.addEventListener('selection:changed', syncTextBar);

  // 选中一个文本框（没在编辑）时按 Ctrl+C：把整框文字放进剪贴板。
  //
  // 不这么做的话，这个动作在画布上完全没有响应——页面是 user-select: none，
  // 浏览器没有可复制的选区，剪贴板一个字节都不会变，用户看到的就是「复制
  // 了，但粘贴不出来、剪贴板历史里也没有」。编辑中的复制由编辑层自己处理。
  document.addEventListener('copy', (event) => {
    if (editing) return;
    // 焦点在输入框里时，复制的是输入框自己的内容，别抢。
    const active = document.activeElement;
    if (
      active &&
      (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.isContentEditable)
    ) {
      return;
    }
    const obj = selectedText();
    if (!obj) return;
    const selection = window.getSelection();
    if (selection && selection.rangeCount && !selection.isCollapsed) return; // 有真实选区，交给浏览器
    const text = (obj.runs || []).map((run) => run[0]).join('');
    if (!text || !event.clipboardData) return;
    event.preventDefault();
    event.clipboardData.setData('text/plain', text);
  });

  // 光标在混排文字里移动时，工具栏的字体要跟着走，不能一直停在第一段的字体上。
  document.addEventListener('selectionchange', () => {
    if (!editing || !bar || !bar.picker) return;
    const font = editing.editor.caretFont();
    if (bar.picker.dataset.value !== font) bar.picker.setValue(font);
  });

  // 滚动、缩放窗口时工具栏要跟着对象走：它是 fixed 的，不会自己动。
  const viewport = document.getElementById('viewport');
  if (viewport) viewport.addEventListener('scroll', placeBar, { passive: true });
  window.addEventListener('resize', placeBar);

  document.addEventListener('layout:done', () => {
    if (editing) {
      if (!editing.node.isConnected) {
        // 页面被整体重建过（对象节点换了一批）：把编辑层挂回新节点，正在敲的
        // 内容不能丢。模型在编辑层里，重新挂一次就还在。
        const node = objectEl(editing.id);
        if (!node) {
          editing.editor.destroy();
          editing = null;
          hideBar();
          return;
        }
        const runs = editing.editor.runs();
        const style = editing.editor.style();
        editing.editor.destroy();
        Object.assign(editing.style, style);
        editing.node = node;
        editing.editor = mountEditor(editing.obj, node, {
          runs,
          style: editing.style,
          baseFont: editing.baseFont,
        });
        editing.editor.focus();
        editing.editor.caretToEnd();
        syncTextBar();
      }
      // 缩放会同时改页面和对象尺寸，编辑层的字号与行高必须跟着重算，
      // 否则字还是旧的 px、框已经是新的 pt，看着就错位了。
      editing.editor.metrics(pxPerPt());
    }
    placeBar();
  });

  document.addEventListener('pages:rebuilt', () => {
    resetTextDefaults();
    if (editing) editing.editor.destroy();
    editing = null;
    hideBar();
  });
}
