/* 入口：装配、事件分发。具体动作在 actions.js，键位在 shortcuts.js。 */

import * as actions from './actions.js';
import { bridgeReady, call, setStrings, T, toast } from './bridge.js';
import { bindCanvas, fitWidth, observePages, pageJump, resetZoom, zoomBy } from './canvas.js';
import { selectBox } from './controls.js';
import { bindDropZone } from './drop.js';
import { openExport, openExportMarks, openExportOriginal } from './export.js';
import { bindGuides } from './guides.js';
import { bindInteract } from './interact.js';
import { importMarksToDocument, importMarksToPage } from './marks.js';
import { renderMarkdown } from './markdown.js';
import { askUnsaved, isOpen, openModal } from './modal.js';
import { bindModes, onModeChange, setMode } from './modes.js';
import { paintRange } from './range.js';
import { apply, applyStrings, applyTheme } from './render.js';
import { state } from './state.js';
import { openSettings } from './settings.js';
import { bindShortcuts } from './shortcuts.js';
import { bindSplit, cancelSplit, fillCell, keepCell, punchCell, splitAll, startSplit } from './split.js';
import { bindText } from './text.js';

const ACTIONS = {
  open: actions.openPdf,
  save: actions.saveDoc,
  'save-as': actions.saveAs,
  'close-doc': actions.closeDoc,
  export: openExport,
  'export-original': openExportOriginal,
  'export-marks': openExportMarks,
  'import-marks-page': importMarksToPage,
  'import-marks-doc': importMarksToDocument,
  preprocess: actions.preprocessPdf,
  reload: actions.reloadDoc,
  'page-jump': pageJump,
  'add-page': actions.addPage,
  settings: openSettings,
  'toggle-theme': async () => {
    const next = state.view.theme === 'dark' ? 'light' : 'dark';
    // 先切界面再落盘：换主题不该等一次桥接往返。
    applyTheme(next);
    const snapshot = await call('update_settings', { theme: next });
    if (snapshot) apply(snapshot);
  },
  'toggle-inspector': actions.toggleInspector,
  undo: actions.undo,
  redo: actions.redo,
  'zoom-in': () => zoomBy(1.2),
  'zoom-out': () => zoomBy(1 / 1.2),
  'zoom-reset': resetZoom,
  'fit-width': fitWidth,
  split: startSplit,
  'keep-cell': keepCell,
  'punch-cell': punchCell,
  'fill-cell': fillCell,
  'mode-select': () => setMode('select'),
  'mode-text': () => setMode('text'),
  'mode-highlight': () => setMode('highlight'),
  'split-all': splitAll,
  'split-cancel': cancelSplit,
  delete: actions.deleteSelection,
  front: () => actions.reorder('front'),
  back: () => actions.reorder('back'),
  merge: actions.mergeImages,
  trim: actions.trimImages,
  paste: actions.pasteImage,
  copy: actions.copyImage,
  external: actions.externalEdit,
  table: actions.straightenTable,
};

/* ---------- 关闭握手 ---------- */

function installHost() {
  window.host = {
    /** 后端状态可能被外部改过（比如打开文件的任务），重新拉一次快照并整体重绘。 */
    reload: async () => {
      const snapshot = await call('get_state');
      if (snapshot) apply(snapshot);
      return Boolean(snapshot);
    },
    askUnsaved: async () => {
      const choice = await askUnsaved({
        title: T('dialog.unsaved_title'),
        text: T('dialog.unsaved_text'),
        save: T('dialog.save'),
        discard: T('dialog.discard'),
        cancel: T('dialog.cancel'),
      });
      if (choice === 'save') {
        const result = await call('save_document');
        if (result && result.ok) {
          await call('answer_close', 'close');
        } else {
          toast((result && result.message) || T('error.unexpected'), false);
        }
        return;
      }
      await call('answer_close', choice);
    },
    /**
     * 拖进窗口的文件。后端只把路径送到这里，打开动作复用「打开」那条路，
     * 所以未保存的修改照样会先问一句。
     */
    dropPath: async (path) => {
      if (!path || isOpen()) return;
      const name = String(path).split(/[\\/]/).pop() || '';
      if (!/\.(pdf|psign)$/i.test(name)) {
        toast(T('drop.not_pdf', { name }), false);
        return;
      }
      await actions.openFile(path);
    },
  };
}

/* ---------- 事件 ---------- */

function bindClicks() {
  document.addEventListener('click', async (event) => {
    const trigger = event.target.closest('[data-act]');
    if (!trigger || trigger.disabled) return;
    // 保存进行中：任何动作都不该插进去，后端此刻已经把文档句柄放掉了。
    if (state.view.busy) return;
    const handler = ACTIONS[trigger.dataset.act];
    if (handler) await handler();
  });

  document.addEventListener('pages:rebuilt', () => observePages());
}

/* ---------- 文件菜单 ---------- */

/** 「更多」下拉：点外面或按 Esc 收起；菜单项仍走统一的 data-act 分发。 */
function bindFileMenu() {
  const trigger = document.getElementById('fileMenuButton');
  const menu = document.getElementById('fileMenu');
  if (!trigger || !menu) return;

  const setOpen = (open) => {
    menu.classList.toggle('open', open);
    trigger.setAttribute('aria-expanded', open ? 'true' : 'false');
  };
  const isOpen = () => menu.classList.contains('open');

  trigger.addEventListener('click', (event) => {
    event.stopPropagation();
    setOpen(!isOpen());
  });

  menu.addEventListener('click', (event) => {
    if (event.target.closest('[data-act]')) setOpen(false);
  });

  document.addEventListener('click', (event) => {
    if (isOpen() && !event.target.closest('.menu-wrap')) setOpen(false);
  });

  // Esc 只收菜单，不再往下触发「取消选择」。
  document.addEventListener(
    'keydown',
    (event) => {
      if (event.key !== 'Escape' || !isOpen()) return;
      event.stopPropagation();
      setOpen(false);
    },
    true
  );
}

/* ---------- 属性栏拖动条 ---------- */

/** 属性栏底部的两条常用拖动条：松手才写盘，写盘后按后端夹取的值回填。 */
function bindQuickRanges() {
  const span = document.getElementById('quickSpan');
  const trim = document.getElementById('quickTrim');
  if (!span || !trim) return;

  // 拖动条是 <input>：聚焦时快捷键会让路。画布和对象上的 pointerdown 会
  // preventDefault（拖拽手势需要），浏览器不会自动把焦点移走，于是调完滑块
  // 再点画布，焦点还停在滑块上，快捷键就一直不响应。这里在捕获阶段补一次：
  // 点到别处就把滑块焦点收掉。
  document.addEventListener(
    'pointerdown',
    (event) => {
      const active = document.activeElement;
      if (!active || active === event.target) return;
      if (active.tagName !== 'INPUT' || active.type !== 'range') return;
      active.blur();
    },
    true
  );

  const bind = (range, key, outputId, format) => {
    const output = document.getElementById(outputId);
    range.addEventListener('input', () => {
      paintRange(range);
      if (output) output.textContent = format(range.value);
    });
    // 鼠标拖完就把焦点交出去：画布上的 pointerdown 会 preventDefault，
    // 不主动 blur 的话焦点会一直留在滑块上，快捷键全部失效。
    // 放到下一帧再 blur，让浏览器先把 change 派发完。
    const release = () => window.setTimeout(() => range.blur(), 0);
    range.addEventListener('pointerup', release);
    range.addEventListener('pointercancel', release);
    range.addEventListener('change', async () => {
      const value = Number(range.value);
      if (!Number.isFinite(value)) return;
      const snapshot = await call('update_settings', { [key]: value });
      if (!snapshot) return;
      if (snapshot.ok === false && snapshot.message) toast(snapshot.message, false);
      apply(snapshot);
    });
  };

  bind(span, 'table_min_span', 'quickSpanValue', (value) => `${value} px`);
  bind(trim, 'trim_threshold', 'quickTrimValue', (value) => String(value));
}

/* ---------- 首次启动 ---------- */

async function runFirstRun() {
  const data = state.data;
  const body = document.createElement('div');

  const intro = document.createElement('p');
  intro.className = 'modal-text';
  intro.dataset.i18n = 'firstrun.text';
  intro.textContent = T('firstrun.text');
  body.appendChild(intro);

  // 与设置页同一个自绘下拉框：语言一多，排成一排按钮会把弹窗撑得很长。
  const names = data.language_names || {};
  let picked = data.language;
  const picker = selectBox(
    (data.languages || []).map((code) => ({ value: code, label: names[code] || code })),
    picked,
    (value) => {
      picked = value;
      previewLanguage(value);
    }
  );
  picker.style.width = '100%';
  body.appendChild(picker);

  const choice = await openModal({
    title: T('firstrun.title'),
    titleKey: 'firstrun.title',
    body,
    narrow: true,
    // 首次运行必须按按钮走完：Esc 和点空白都不关。
    dismissible: false,
    actions: [
      { label: T('firstrun.start'), value: 'go', kind: 'primary', i18n: 'firstrun.start' },
    ],
  });
  if (choice !== 'go') return;

  const snapshot = await call('complete_first_run', picked);
  if (snapshot) {
    apply(snapshot);
    const strings = await call('get_strings');
    if (strings) setStrings(strings);
    applyStrings();
  }

  const readme = await call('get_readme');
  const manual = renderMarkdown((readme && readme.markdown) || '');
  if (!manual.textContent.trim()) manual.textContent = T('about.readme_missing');
  await openModal({
    title: T('firstrun.readme_title'),
    text: T('firstrun.readme_text'),
    body: manual,
    wide: true,
    dismissible: false,
    actions: [
      { label: T('firstrun.readme_close'), value: 'ok', kind: 'primary' },
    ],
  });
}

/* 首次运行的语言下拉框：只换内存里的语言，不落盘，界面立刻跟着变。 */
async function previewLanguage(code) {
  const data = await call('preview_language', code);
  if (!data) return;
  const strings = await call('get_strings');
  if (strings) setStrings(strings);
  applyStrings();
  state.language = data.language;
  document.documentElement.lang = data.language;
}

/* ---------- 启动 ---------- */

async function init() {
  installHost();
  bindCanvas();
  bindInteract();
  bindSplit();
  bindModes();
  // 换工具就清空选择：三个工具的手势语义不同，留着上一个工具的选中只会
  // 让下一次点击做出意料之外的事。双击文本框是「开始编辑」，不算换工具，
  // 用 keepSelection 跳过这一条。
  onModeChange((_value, options) => {
    if (options && options.keepSelection) return;
    actions.clearSelection();
  });
  bindText();
  bindDropZone();
  bindGuides();
  bindShortcuts();
  bindClicks();
  bindFileMenu();
  bindQuickRanges();

  const strings = await call('get_strings');
  if (strings) setStrings(strings);
  applyStrings();

  let theme = 'light';
  try {
    theme = localStorage.getItem('appTheme') || theme;
  } catch (error) {
    /* 隐私模式 */
  }
  applyTheme(theme);

  const snapshot = await call('get_state');
  if (!snapshot) return;
  apply(snapshot);
  if (snapshot.doc.page_count) fitWidth();
  if (snapshot.first_run) await runFirstRun();

  // 右键菜单 / 命令行带进来的文件：打开，或直接开始预处理。
  const startup = await call('take_startup_action');
  if (startup && startup.path) {
    if (startup.preprocess) {
      await actions.preprocessStartup(startup.path);
    } else {
      await actions.openFile(startup.path);
    }
  }
}

if (bridgeReady()) {
  init();
} else {
  window.addEventListener('pywebviewready', init, { once: true });
}
