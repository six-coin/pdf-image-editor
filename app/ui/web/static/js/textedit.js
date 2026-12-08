/* 文本编辑层：模型是唯一真相，DOM 只是它的投影。
 *
 * 编辑期间的内容只有一份表示：一串「文字 + 字体」的段（runs）。用户敲的每个
 * 字符、粘贴的每段文字、每次删除，都先落到模型上，再由 render() 重画 DOM。
 * 浏览器只负责画光标、跑输入法、上报指针；DOM 结构由我们说了算。所以不存在
 * 「粘贴带进来 <div>、末尾换行不画行盒、零宽哨兵被删掉、块级边界丢换行」
 * 这一类结构性问题——它们都是「让浏览器直接改 DOM」的后果。
 *
 * 两条关键规则：
 *
 * 1. **换行是普通字符。** 回车、粘贴里的换行都只是模型里的 "\n"，渲染时落在
 *    文本节点里，靠 `white-space: pre-wrap` 显示。不用 <div>、不用 <br>。
 * 2. **末尾空行靠一个零宽占位撑出来。** CSS 里块末尾的换行不画行盒，而模型里
 *    它就是一行。占位符只在渲染时补（文字以 "\n" 结尾或框是空的），不在模型
 *    里，所以它删不掉、不会进正文、也不会被算进高度。
 *
 * 撤销栈也建在模型上：每次改动压一份「runs + 选区」快照。粘贴、回车、删除、
 * 换字体因此都是可撤销的一步，和 Ctrl+Z 的预期一致（浏览器的原生撤销栈在
 * 我们接管 DOM 之后本来就不可信）。
 */

const ZWSP = '\u200b';
const MAX_HISTORY = 200;
// 连续打字的合并窗口：这段时间内的击键算一步撤销，超出就另起一步。
const TYPE_COALESCE_MS = 600;

// 块级元素：粘贴、输入法偶尔会带进来，它们的边界在 textContent 里看不见，
// 必须当成换行。正常路径（我们自己插入）不会产生这些节点。
const BLOCKS = new Set([
  'ADDRESS',
  'ARTICLE',
  'ASIDE',
  'BLOCKQUOTE',
  'DD',
  'DIV',
  'DL',
  'DT',
  'FIGCAPTION',
  'FIGURE',
  'FOOTER',
  'FORM',
  'H1',
  'H2',
  'H3',
  'H4',
  'H5',
  'H6',
  'HEADER',
  'LI',
  'MAIN',
  'NAV',
  'OL',
  'P',
  'PRE',
  'SECTION',
  'TABLE',
  'TR',
  'UL',
]);

/* ---------- 模型 ---------- */

/** 段有两种写法：快照里是 `[文字, 字体]`，内部统一成 `{text, font}`。 */
function asRun(run) {
  if (Array.isArray(run)) return { text: String(run[0] ?? ''), font: String(run[1] ?? '') };
  return { text: String(run?.text ?? ''), font: String(run?.font ?? '') };
}

function clone(runs) {
  return (runs || []).map(asRun);
}

/** 空段去掉、同字体的相邻段合并——模型的不变式，所有写操作都过这里。 */
function normalize(runs) {
  const out = [];
  for (const run of runs || []) {
    const { text, font } = asRun(run);
    if (!text) continue;
    const last = out[out.length - 1];
    if (last && last.font === font) last.text += text;
    else out.push({ text, font });
  }
  return out;
}

function textOf(runs) {
  return runs.map((run) => run.text).join('');
}

/** 取一段区间里的段，字体原样保留（跨段的区间会切成多段）。 */
function sliceRuns(runs, start, end) {
  const out = [];
  let acc = 0;
  for (const run of runs) {
    const runStart = acc;
    const runEnd = acc + run.text.length;
    acc = runEnd;
    const from = Math.max(start, runStart);
    const to = Math.min(end, runEnd);
    if (to > from) {
      out.push({ text: run.text.slice(from - runStart, to - runStart), font: run.font });
    }
  }
  return out;
}

/** 把 [start, end) 换成 insert，返回新的段列表。 */
function spliceRuns(runs, start, end, insert) {
  const total = textOf(runs).length;
  const from = Math.max(0, Math.min(start, total));
  const to = Math.max(from, Math.min(end, total));
  return normalize([...sliceRuns(runs, 0, from), ...insert, ...sliceRuns(runs, to, total)]);
}

/** 光标处的字体：优先取光标左边那个字（接着打字沿用左边的字体）。 */
function fontAt(runs, offset, fallback) {
  let acc = 0;
  for (const run of runs) {
    const len = run.text.length;
    if (offset > acc && offset <= acc + len) return run.font;
    acc += len;
  }
  if (runs.length && offset <= 0) return runs[0].font;
  return fallback;
}

/* ---------- DOM → 文字 ---------- */

/**
 * 把任意 DOM 片段摊平成「文字 + 字体」的段。
 *
 * 这是唯一的 DOM 读取口：偏移换算、撤销前的兜底读回、粘贴内容都走它。
 * 零宽占位被剔掉，块级边界与 <br> 都算换行，所以它读出来的文字和模型同一套
 * 约定——两边可以直接比。
 */
function flatten(root, baseFont) {
  const runs = [];
  let pendingBreak = false;

  const add = (text, font) => {
    if (!text) return;
    const last = runs[runs.length - 1];
    if (last && last.font === font) last.text += text;
    else runs.push({ text, font });
  };
  const atLineStart = () => {
    const last = runs[runs.length - 1];
    return !last || last.text.endsWith('\n');
  };
  const emit = (text, font) => {
    if (!text) return;
    if (pendingBreak) {
      pendingBreak = false;
      if (!atLineStart()) add('\n', font);
    }
    add(text, font);
  };

  const walk = (node, font) => {
    for (const child of node.childNodes) {
      if (child.nodeType === 3) {
        emit(child.nodeValue.split(ZWSP).join(''), font);
        continue;
      }
      if (child.nodeType !== 1) continue;
      if (child.tagName === 'BR') {
        // 块末尾的 <br> 只是撑行占位，前面已经是换行就不算多一行。
        if (!atLineStart()) emit('\n', font);
        continue;
      }
      const own = (child.dataset && child.dataset.font) || font;
      const block = BLOCKS.has(child.tagName);
      if (block && !atLineStart()) add('\n', font);
      walk(child, own);
      if (block) pendingBreak = true;
    }
  };

  walk(root, baseFont);
  return runs;
}

/** 一个 DOM 位置在「纯文字」里的偏移。零宽占位不计数。 */
function offsetOf(root, node, offset) {
  if (!node) return 0;
  const range = document.createRange();
  try {
    range.selectNodeContents(root);
    range.setEnd(node, offset);
  } catch (error) {
    return 0;
  }
  return textOf(flatten(range.cloneContents(), '')).length;
}

/** 模型偏移 → DOM 位置。渲染出来的结构是「若干 span + 可能一个尾部占位」。 */
function locate(root, offset) {
  let acc = 0;
  const children = [...root.childNodes];
  for (const child of children) {
    if (child.nodeType === 3) {
      // 尾部零宽占位：真实长度为 0，光标落在它前面（也就是最后一行的行首）。
      return { node: child, offset: 0 };
    }
    if (child.nodeType !== 1) continue;
    const text = child.firstChild;
    if (!text || text.nodeType !== 3) continue;
    const len = text.nodeValue.length;
    if (offset <= acc + len) return { node: text, offset: offset - acc };
    acc += len;
  }
  const last = children[children.length - 1];
  if (last && last.nodeType === 3) return { node: last, offset: 0 };
  return null;
}

/* ---------- 纯文本归一化 ---------- */

/** 外部来的文本一律当纯文本：统一换行、去控制字符、制表符展开。 */
function plainText(raw) {
  return String(raw ?? '')
    .replace(/\r\n?/g, '\n')
    .replace(/\u00a0/g, ' ')
    .replace(/\u200b/g, '')
    .replace(/\t/g, '    ')
    .replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, '');
}

/** 纯文本 → 剪贴板用的 HTML：只保留换行，不带任何样式。 */
function toHtml(text) {
  return text
    .split('&')
    .join('&amp;')
    .split('<')
    .join('&lt;')
    .split('>')
    .join('&gt;')
    .split('\n')
    .join('<br>');
}

/* ---------- 编辑层 ---------- */

/**
 * 在一个对象节点里开一个编辑层。
 *
 * options:
 *   host        容器节点（`.obj.text-box`），编辑层会被塞进去并清空原有内容
 *   runs        初始内容，`[{text, font}]`
 *   baseFont    没有段时用的字体
 *   style       `{size, line_height, color}`（size 是 px，与快照同一套单位）
 *   k           缩放系数（px per pt）
 *   fontCss     字体键 → CSS family
 *   colorHex    颜色键 → 色值
 *   onHeight    (高度 pt) => void，每次内容或字号变化后调用
 *   onEscape    Esc
 *   onCommit    Ctrl+Enter
 *
 * 返回的对象是编辑层唯一的对外接口；销毁前一直有效。
 */
export function createEditor(options) {
  const host = options.host;
  const fontCss = options.fontCss;
  const colorHex = options.colorHex;
  const onHeight = options.onHeight || (() => {});
  const onEscape = options.onEscape || (() => {});
  const onCommit = options.onCommit || (() => {});

  const el = document.createElement('div');
  el.className = 'text-editor';
  el.contentEditable = 'true';
  el.spellcheck = false;

  const session = {
    el,
    host,
    k: options.k || 1,
    baseFont: options.baseFont || 'msyh',
    runs: normalize(clone(options.runs || [])),
    style: {
      size: Number(options.style?.size) || 14,
      line_height: Number(options.style?.line_height) || 1.15,
      color: options.style?.color || 'blue',
    },
    sel: { start: 0, end: 0 },
    // 光标塌着时选的字体：下一次插入的文字用它。模型里还没有文字，所以只能
    // 记在这里，等第一个字符落下去才进模型。
    pendingFont: null,
    composing: false,
    height: 0,
    history: { entries: [], index: -1, stamp: 0, kind: '' },
    dead: false,
  };

  session.sel = { start: textOf(session.runs).length, end: textOf(session.runs).length };

  /* ----- 度量 ----- */

  function lineHeightPx() {
    return session.style.line_height * session.style.size * 0.75 * session.k;
  }

  function applyMetrics() {
    el.style.fontFamily = fontCss(session.baseFont);
    el.style.fontSize = `${session.style.size * 0.75 * session.k}px`;
    el.style.lineHeight = `${lineHeightPx()}px`;
    el.style.color = colorHex(session.style.color);
  }

  function measure() {
    if (session.dead) return;
    const previousHeight = el.style.height;
    const previousBottom = el.style.bottom;
    // 量之前先让高度跟着内容走：inset:0 会把高度锁在容器上，scrollHeight
    // 就永远等于容器高度，内容变短时量不出来。
    el.style.height = 'auto';
    el.style.bottom = 'auto';
    // 用 clientHeight 而不是 scrollHeight：后者还会算上字形墨迹溢出行盒的那
    // 一点点（中文字体的 ascent + descent 常比行高略大），量出来会比「行数 ×
    // 行高」高出一两个像素，和后端算出来的高度对不上。
    const content = Math.max(lineHeightPx(), el.clientHeight);
    el.style.height = previousHeight;
    el.style.bottom = previousBottom;
    host.style.height = `${content}px`;
    session.height = content;
    onHeight(content / session.k);
  }

  /* ----- 渲染 ----- */

  function needsRender() {
    const spans = el.querySelectorAll('span');
    if (spans.length !== session.runs.length) return true;
    // 段间的 <wbr> 是断行点，数量和段数对不上就说明结构被动过了。
    if (el.querySelectorAll('wbr').length !== Math.max(0, session.runs.length - 1)) return true;
    const text = textOf(session.runs);
    const wantTail = !text || text.endsWith('\n');
    const last = el.lastChild;
    const hasTail = Boolean(last && last.nodeType === 3 && last.nodeValue === ZWSP);
    return wantTail !== hasTail;
  }

  function render() {
    if (session.dead) return;
    el.textContent = '';
    session.runs.forEach((run, index) => {
      // 段边界插一个 <wbr>：后端把每个字体段当成独立 token，段与段之间可以断行，
      // 浏览器默认不会在 inline 边界断词。不加它，「两个字符换了字体」就会让编辑
      // 时的换行点和落盘后的换行点对不上。
      if (index) el.appendChild(document.createElement('wbr'));
      const span = document.createElement('span');
      span.dataset.font = run.font;
      span.style.fontFamily = fontCss(run.font);
      span.textContent = run.text;
      el.appendChild(span);
    });
    const text = textOf(session.runs);
    // 空框或以换行结尾：补一个零宽占位。它撑出末尾那一行的行盒（否则光标
    // 会被画在上一行行尾），也顺手给空框一个能落光标的位置。
    if (!text || text.endsWith('\n')) el.appendChild(document.createTextNode(ZWSP));
    placeSelection(session.sel.start, session.sel.end);
  }

  function placeSelection(start, end) {
    const a = locate(el, start);
    const b = locate(el, end);
    const selection = window.getSelection();
    if (!a || !b || !selection) return;
    const range = document.createRange();
    range.setStart(a.node, a.offset);
    range.setEnd(b.node, b.offset);
    selection.removeAllRanges();
    selection.addRange(range);
  }

  /* ----- 选区 ----- */

  /** 从 DOM 读回选区（模型偏移）。不在编辑层里时返回 null。 */
  function readSelection() {
    const selection = window.getSelection();
    if (!selection || !selection.rangeCount) return null;
    const range = selection.getRangeAt(0);
    if (!el.contains(range.commonAncestorContainer)) return null;
    const start = offsetOf(el, range.startContainer, range.startOffset);
    const end = offsetOf(el, range.endContainer, range.endOffset);
    return { start: Math.min(start, end), end: Math.max(start, end) };
  }

  /** 取最新选区并记到模型上：所有编辑动作都以它为准。 */
  function currentSelection(restore = false) {
    const live = readSelection();
    if (live) {
      session.sel = live;
      return session.sel;
    }
    // 选区丢了（点了工具条、拖了滚动条）：按模型里记的位置放回去，否则接下来
    // 的插入/删除会落到浏览器自己记的那个位置上。
    if (restore) placeSelection(session.sel.start, session.sel.end);
    return session.sel;
  }

  function selectedText() {
    const sel = currentSelection();
    return textOf(sliceRuns(session.runs, sel.start, sel.end));
  }

  /* ----- 撤销栈 ----- */

  function snapshot() {
    return { runs: clone(session.runs), sel: { ...session.sel } };
  }

  /**
   * 压一条撤销记录。
   *
   * `kind` 决定「和上一步合并成一步」的边界：连续打字算一步，连续退格算一步，
   * 粘贴、回车、剪切各算一步。合并只在同一种 kind 之间发生——否则「剪切之后
   * 删选区」会被并进剪切那一步，撤销一次跳两步。
   */
  function record(kind) {
    const history = session.history;
    const entry = snapshot();
    const now = Date.now();
    const merge =
      kind !== 'command' &&
      history.kind === kind &&
      history.index === history.entries.length - 1 &&
      now - history.stamp < TYPE_COALESCE_MS;
    if (merge) {
      history.entries[history.index] = entry;
    } else {
      history.entries.length = history.index + 1;
      history.entries.push(entry);
      if (history.entries.length > MAX_HISTORY) history.entries.shift();
      history.index = history.entries.length - 1;
    }
    history.stamp = now;
    history.kind = kind;
  }

  function restore(entry) {
    session.runs = clone(entry.runs);
    session.sel = { ...entry.sel };
    session.pendingFont = null;
    render();
    measure();
  }

  function undo() {
    const history = session.history;
    if (history.index <= 0) return false;
    history.index -= 1;
    history.kind = '';
    restore(history.entries[history.index]);
    return true;
  }

  function redo() {
    const history = session.history;
    if (history.index >= history.entries.length - 1) return false;
    history.index += 1;
    history.kind = '';
    restore(history.entries[history.index]);
    return true;
  }

  /* ----- 改内容 ----- */

  function commit(nextRuns, caret, kind = 'command') {
    session.runs = normalize(nextRuns);
    const total = textOf(session.runs).length;
    const at = Math.max(0, Math.min(caret, total));
    session.sel = { start: at, end: at };
    session.pendingFont = null;
    render();
    measure();
    record(kind);
  }

  /** 用一段文字替换选区。字体沿用光标处（或用户刚选的）字体。 */
  function insertText(raw, kind = 'command') {
    const text = String(raw ?? '');
    if (!text) return;
    const sel = currentSelection(true);
    const font = session.pendingFont || fontAt(session.runs, sel.start, session.baseFont);
    commit(
      spliceRuns(session.runs, sel.start, sel.end, [{ text, font }]),
      sel.start + text.length,
      kind
    );
  }

  function deleteRange(start, end) {
    const sel = currentSelection();
    const from = start ?? sel.start;
    const to = end ?? sel.end;
    if (from === to) return false;
    commit(spliceRuns(session.runs, from, to, []), from, 'delete');
    return true;
  }

  function deleteBackward() {
    const sel = currentSelection(true);
    if (sel.start !== sel.end) return deleteRange(sel.start, sel.end);
    if (sel.start <= 0) return false;
    // 光标前是换行也一样：换行只是普通字符，删掉它就是「上一行接过来」，
    // 不需要另写一套「末尾空行」的特例。
    commit(spliceRuns(session.runs, sel.start - 1, sel.start, []), sel.start - 1, 'delete');
    return true;
  }

  function deleteForward() {
    const sel = currentSelection(true);
    if (sel.start !== sel.end) return deleteRange(sel.start, sel.end);
    const total = textOf(session.runs).length;
    if (sel.end >= total) return false;
    commit(spliceRuns(session.runs, sel.end, sel.end + 1, []), sel.end, 'delete');
    return true;
  }

  /** 选区被浏览器改过之后（原生删除、拖放、输入法），按差异回填模型。 */
  function syncFromDom(domText, caret) {
    const previous = textOf(session.runs);
    let prefix = 0;
    const limit = Math.min(previous.length, domText.length);
    while (prefix < limit && previous[prefix] === domText[prefix]) prefix += 1;
    let suffix = 0;
    while (
      suffix < previous.length - prefix &&
      suffix < domText.length - prefix &&
      previous[previous.length - 1 - suffix] === domText[domText.length - 1 - suffix]
    ) {
      suffix += 1;
    }
    const removedEnd = previous.length - suffix;
    const inserted = domText.slice(prefix, domText.length - suffix);
    if (!inserted && removedEnd <= prefix) return false;
    const font = session.pendingFont || fontAt(session.runs, prefix, session.baseFont);
    session.runs = spliceRuns(
      session.runs,
      prefix,
      removedEnd,
      inserted ? [{ text: inserted, font }] : []
    );
    session.pendingFont = null;
    const at = Math.max(0, Math.min(caret ?? prefix + inserted.length, textOf(session.runs).length));
    session.sel = { start: at, end: at };
    return true;
  }

  /* ----- 事件 ----- */

  function onKeyDown(event) {
    // 输入法组字期间的回车/退格属于输入法：拦下来会把候选词吃掉。
    if (session.composing || event.isComposing || event.keyCode === 229) return;
    const meta = event.ctrlKey || event.metaKey;

    if (event.key === 'Escape') {
      event.preventDefault();
      onEscape();
      return;
    }
    if (event.key === 'Enter') {
      event.preventDefault();
      if (meta) {
        onCommit();
        return;
      }
      insertText('\n');
      return;
    }
    if (event.key === 'Backspace') {
      const sel = currentSelection(true);
      // 有选区时交给浏览器删：它会把选区里的 span 一起收拾掉，input 里再回填。
      if (sel.start === sel.end) {
        event.preventDefault();
        deleteBackward();
      }
      return;
    }
    if (event.key === 'Delete') {
      const sel = currentSelection(true);
      if (sel.start === sel.end) {
        event.preventDefault();
        deleteForward();
      }
      return;
    }
    if (meta && !event.altKey && (event.key === 'z' || event.key === 'Z')) {
      event.preventDefault();
      if (event.shiftKey) redo();
      else undo();
      return;
    }
    if (meta && !event.altKey && (event.key === 'y' || event.key === 'Y')) {
      event.preventDefault();
      redo();
      return;
    }
    if (meta && !event.altKey && (event.key === 'a' || event.key === 'A')) {
      event.preventDefault();
      const total = textOf(session.runs).length;
      session.sel = { start: 0, end: total };
      placeSelection(0, total);
    }
  }

  function onInput() {
    if (session.dead) return;
    // 组字期间 DOM 里的内容是「候选」，还不是用户的正文：不动模型，等
    // compositionend 之后那一次 input 再统一收。
    if (session.composing) {
      measure();
      return;
    }
    const domText = textOf(flatten(el, ''));
    const live = readSelection();
    if (domText !== textOf(session.runs)) {
      syncFromDom(domText, live ? live.end : domText.length);
      record('type');
      render();
      measure();
      return;
    }
    // 文字没变：多半只是浏览器动了零宽占位或拆了节点。结构不对就重画。
    if (live) session.sel = live;
    if (needsRender()) render();
    measure();
  }

  function onPaste(event) {
    const data = event.clipboardData;
    event.preventDefault();
    event.stopPropagation();
    if (!data) return;
    insertText(plainText(data.getData('text/plain')));
  }

  function onDrop(event) {
    const data = event.dataTransfer;
    const raw = data ? data.getData('text/plain') : '';
    if (!raw) return; // 文件、图片交给画布
    event.preventDefault();
    event.stopPropagation();
    if (document.caretRangeFromPoint) {
      const point = document.caretRangeFromPoint(event.clientX, event.clientY);
      if (point && el.contains(point.startContainer)) {
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(point);
      }
    }
    insertText(plainText(raw));
  }

  /** 复制/剪切自己写剪贴板：模型里的文字是干净的，不带零宽占位和 DOM 结构。 */
  function writeClipboard(event, text) {
    const data = event.clipboardData;
    if (!data) return;
    data.setData('text/plain', text);
    data.setData('text/html', toHtml(text));
  }

  function onCopy(event) {
    const text = selectedText();
    if (!text) return; // 没有选区：交给浏览器（复制整个编辑层没意义）
    event.preventDefault();
    event.stopPropagation();
    writeClipboard(event, text);
  }

  function onCut(event) {
    const text = selectedText();
    if (!text) return;
    event.preventDefault();
    event.stopPropagation();
    writeClipboard(event, text);
    const sel = currentSelection(true);
    deleteRange(sel.start, sel.end);
  }

  /* ----- 装配 ----- */

  host.textContent = '';
  host.appendChild(el);
  applyMetrics();
  render();
  measure();
  session.history.entries = [snapshot()];
  session.history.index = 0;
  session.history.kind = 'init';

  el.addEventListener('keydown', onKeyDown);
  el.addEventListener('input', onInput);
  el.addEventListener('paste', onPaste);
  el.addEventListener('drop', onDrop);
  el.addEventListener('copy', onCopy);
  el.addEventListener('cut', onCut);
  el.addEventListener('compositionstart', () => {
    session.composing = true;
  });
  el.addEventListener('compositionend', () => {
    session.composing = false;
    // 有的输入法在 compositionend 之后才发 input；这里先收一次，input 里
    // 发现文字没变就什么都不做，两条路是幂等的。
    onInput();
  });

  return {
    el,

    focus() {
      el.focus({ preventScroll: true });
    },

    caretToEnd() {
      const total = textOf(session.runs).length;
      session.sel = { start: total, end: total };
      placeSelection(total, total);
    },

    runs() {
      return clone(session.runs);
    },

    text() {
      return textOf(session.runs);
    },

    height() {
      return session.height;
    },

    /** 当前字号 / 行高 / 颜色（工具条改过之后以这里为准）。 */
    style() {
      return { ...session.style };
    },

    /** 光标处（或用户刚选的）字体，工具栏显示它。 */
    caretFont() {
      const sel = currentSelection();
      return session.pendingFont || fontAt(session.runs, sel.end, session.baseFont);
    },

    /** 光标塌着时换字体：先记下来，下一个字用它。 */
    setPendingFont(font) {
      session.pendingFont = font;
    },

    /** 选区里的段，给后端按字形覆盖拆分用。 */
    selectionRuns() {
      const sel = currentSelection();
      const picked = sliceRuns(session.runs, sel.start, sel.end);
      if (picked.length) return picked;
      return [{ text: '', font: this.caretFont() }];
    },

    /** 用后端拆好的段替换选区（换字体）。 */
    replaceSelection(runs) {
      const next = normalize(clone(runs || []));
      if (!next.length) return;
      const sel = currentSelection();
      commit(
        spliceRuns(session.runs, sel.start, sel.end, next),
        sel.start + textOf(next).length
      );
      // 换完字体保持选中，用户接着还能改字号、颜色。
      session.sel = { start: sel.start, end: sel.start + textOf(next).length };
      placeSelection(session.sel.start, session.sel.end);
    },

    selectAll() {
      const total = textOf(session.runs).length;
      session.sel = { start: 0, end: total };
      placeSelection(0, total);
    },

    /** 改字号 / 行高 / 颜色：只动样式，内容与撤销栈都不碰（由调用方提交后端）。 */
    setStyle(patch) {
      if (patch.size !== undefined) session.style.size = patch.size;
      if (patch.line_height !== undefined) session.style.line_height = patch.line_height;
      if (patch.color !== undefined) session.style.color = patch.color;
      applyMetrics();
      measure();
    },

    /** 缩放后重算字号与行高（pt 没变，屏幕像素变了）。 */
    metrics(k) {
      session.k = k;
      applyMetrics();
      measure();
    },

    /** 文本框宽度变了：重新换行、重新量高。 */
    reflow() {
      measure();
    },

    undo,
    redo,
    canUndo() {
      return session.history.index > 0;
    },
    canRedo() {
      return session.history.index < session.history.entries.length - 1;
    },

    destroy() {
      session.dead = true;
      el.removeEventListener('keydown', onKeyDown);
      el.removeEventListener('input', onInput);
      el.removeEventListener('paste', onPaste);
      el.removeEventListener('drop', onDrop);
      el.removeEventListener('copy', onCopy);
      el.removeEventListener('cut', onCut);
      if (el.isConnected) el.remove();
    },
  };
}
