/* 画布：页面可见性、背景图加载、缩放与滚动。
   背景位图按目标 DPI 由后端渲染，只在"进入加载窗口"或"DPI 档位变化"时重新拉取；
   中间的连续缩放只改 CSS 尺寸，不重传图片。 */

import { call } from './bridge.js';
import { BASE_PX_PER_PT, clampZoom, dpiForZoom, pageGapBefore, state } from './state.js';
import { layoutPages, pageEl, renderPageIndicator, renderZoom } from './render.js';
import { scheduleRefresh } from './sync.js';

// 加载窗口：本页 → 后一页 → 前一页 → 后两页。50 页的文档跳到第 30 页只拉这四页，
// 不会因为滚动经过而把前 29 页全渲染一遍。
const WINDOW = [0, 1, -1, 2];

const visible = new Set();
const inflight = new Set();
// 加载失败的页：同一个 (页, dpi) 不要在 pump 里原地重试，否则会变成死循环。
// 快照落地（layout:done）时清空——那时文档状态可能已经变了，值得再试一次。
const failed = new Set();
let observer = null;
let zoomTimer = 0;
let pumping = false;

function viewport() {
  return document.getElementById('viewport');
}

/* ---------- 可见性与加载 ---------- */

export function observePages() {
  if (observer) observer.disconnect();
  visible.clear();
  failed.clear();
  // 只观察视口本身：留 margin 等于提前加载屏幕外的页，窗口已经由 WINDOW 管了。
  observer = new IntersectionObserver(onIntersect, { root: viewport() });
  document.querySelectorAll('.page').forEach((el) => observer.observe(el));
  pump();
}

function onIntersect(entries) {
  for (const entry of entries) {
    const index = Number(entry.target.dataset.page);
    if (entry.isIntersecting) visible.add(index);
    else visible.delete(index);
  }
  pump();
}

/** 当前该加载哪些页：加载窗口 + 真正压在视口里的页（低倍缩放时可能超出窗口）。 */
function wantedPages() {
  const pages = state.data ? state.data.pages : [];
  if (!pages.length) return [];
  const current = currentPage();
  const wanted = new Set();
  for (const offset of WINDOW) {
    const index = current + offset;
    if (index >= 0 && index < pages.length) wanted.add(index);
  }
  for (const index of visible) wanted.add(index);
  return [...wanted];
}

/** 越小越先加载。窗口内按 WINDOW 的顺序，窗口外的可见页排在最后。 */
function priorityOf(index, current) {
  const rank = WINDOW.indexOf(index - current);
  return rank >= 0 ? rank : WINDOW.length + Math.abs(index - current);
}

/**
 * 逐个加载：同一时刻只发一个请求。
 *
 * 后端的 load_page 要拿同一把锁，并发发出去也只会在锁上排队；串行还能保证
 * 「当前页」一定第一个回来，不会出现先请求的远页堵住近页。
 */
function pump() {
  if (pumping || !state.data) return;
  pumping = true;

  const step = () => {
    const dpi = state.view.dpi;
    const current = currentPage();
    let best = null;
    let bestScore = Infinity;

    for (const index of wantedPages()) {
      if (inflight.has(index)) continue;
      if (failed.has(`${index}:${dpi}`)) continue;
      const el = pageEl(index);
      if (!el) continue;
      if (el.dataset.dpi === String(dpi) && el.dataset.loaded === '1') continue;
      const score = priorityOf(index, current);
      if (score < bestScore) {
        bestScore = score;
        best = index;
      }
    }

    if (best === null) {
      pumping = false;
      return;
    }

    inflight.add(best);
    loadPage(best, dpi).finally(() => {
      inflight.delete(best);
      step();
    });
  };

  step();
}

async function loadPage(index, dpi) {
  const el = pageEl(index);
  if (!el) return;

  const data = await call('load_page', index, dpi);
  if (!data || !data.ok) {
    failed.add(`${index}:${dpi}`);
    return;
  }
  if (state.view.dpi !== dpi) return; // 缩放档位已变，丢弃过期回包

  failed.delete(`${index}:${dpi}`);
  el.dataset.dpi = String(dpi);
  el.dataset.loaded = '1';

  const img = el.querySelector('.page-bg');
  if (img) img.src = data.url;
  el.classList.remove('loading');

  // 页面装载可能带来新对象，交给统一通道去拉快照，前端不自己拼模型。
  scheduleRefresh();
}

function reloadVisible() {
  pump();
}

/* ---------- 缩放 ---------- */

// 缩放分两步走，和 Edge 里按住 Ctrl 滚轮的手感一致：
//
//   1. 立刻用一个 transform 把画面按目标比例放大/缩小。这一步只动合成层，
//      不重排布局、不重画画布、不换位图——所以屏幕上马上就是「用现有像素
//      放大」的样子，糊一点但跟手。
//   2. 停手 SETTLE_MS 之后再把真正的事情做掉：按新比例排版、重新量字号、
//      按新 DPI 取高清位图。这时画面会「变清晰」。
//
// 一步到位（旧做法）的问题是每一格滚轮都要重排整篇文档：页面尺寸、覆盖层
// 画布、参考线画布、每个对象的 px 全要重算，页数一多就卡成 PPT。

const SETTLE_MS = 120;

// 待落地的缩放：{ zoom, ax, ay, page, pxPt, pyPt }。ax/ay 是视口内的锚点，
// page/pxPt/pyPt 是锚点落在哪一页、在那一页里的位置（pt）。
let pendingZoom = null;
let settleTimer = 0;
// 屏幕上实际显示的比例。预览期间它与 state.view.zoom（已排版的比例）不同。
let visualZoom = 1;
// 预览当前施加的位移（transform 的 translate 部分），下一格要按增量算。
let previewShift = { x: 0, y: 0 };

function pagesBox() {
  return document.getElementById('pages');
}

/** #pages 的几何：内边距、页间距、视口宽度、最宽的那一页。一次预览读一次就够。 */
function layoutMetrics() {
  const pages = pagesBox();
  const box = viewport();
  if (!pages || !box) return null;
  const style = getComputedStyle(pages);
  const list = (state.data && state.data.pages) || [];
  return {
    padX: parseFloat(style.paddingLeft) || 0,
    padY: parseFloat(style.paddingTop) || 0,
    // 页间距按纸面高度的比例定值、跟着缩放走，所以每个比例都要单独算
    // （见 state.pageGapBefore）
    width: box.clientWidth,
    height: box.clientHeight,
    widest: list.length ? Math.max(...list.map((page) => page.w)) : 0,
  };
}

/**
 * 这个比例下内容会不会溢出视口。
 *
 * 分轴判断：页比视口窄时是居中的，这时**不该动滚动条**——`transform` 会把可滚动
 * 范围一起放大，不拦的话「页明明装得下」也会被滚出居中位置，表现就是连续缩放
 * 到后半段页开始往一边滑。
 */
function overflows(metrics, zoom) {
  const pages = (state.data && state.data.pages) || [];
  if (!pages.length || !metrics) return { x: false, y: false };
  const k = zoom * BASE_PX_PER_PT;
  const x = metrics.widest * k > metrics.width - metrics.padX * 2;
  let total = metrics.padY * 2;
  for (let i = 0; i < pages.length; i += 1) {
    total += pages[i].h * k;
    if (i > 0) total += pageGapBefore(i, zoom);
  }
  return { x, y: total > metrics.height };
}

/**
 * 某一页在「未变换」的内容坐标里的位置（CSS px）。
 *
 * 页比视口窄时，`.page` 的 `margin-inline: auto` 会把它居中；页间距、内边距
 * 也都是固定像素。这三样都**不跟着缩放走**，所以预览只做 `scale()` 的话，页会
 * 朝着 #pages 的左上角缩过去，落地时才跳回中间。这里把「按新比例排版后页在哪」
 * 直接算出来，预览阶段就摆到位。
 */
function pageFrame(index, zoom, metrics) {
  const pages = state.data && state.data.pages;
  if (!pages || !pages[index] || !metrics) return null;
  const k = zoom * BASE_PX_PER_PT;
  const info = pages[index];
  const content = Math.max(metrics.width - metrics.padX * 2, metrics.widest * k);
  let top = metrics.padY;
  for (let i = 0; i < index; i += 1) {
    top += pages[i].h * k;
    top += pageGapBefore(i + 1, zoom);
  }
  return { left: metrics.padX + Math.max(0, (content - info.w * k) / 2), top };
}

/** 指针压在哪一页上（都不在页内就取竖直距离最近的那页）。坐标一律是视口内 px。 */
function pageNear(clientX, clientY, metrics, shown) {
  const pages = state.data && state.data.pages;
  const box = pagesBox();
  if (!pages || !pages.length || !box || !metrics) return null;
  // 用 #pages 的 rect 当原点：它已经含了滚动量与预览的 translate。
  const origin = box.getBoundingClientRect();
  const k = state.view.zoom * BASE_PX_PER_PT;
  // 内容宽度与页无关，算一次就够；页顶从上往下累加，别每页重算一遍。
  const content = Math.max(metrics.width - metrics.padX * 2, metrics.widest * k);
  let top = metrics.padY;
  let best = null;
  let bestDistance = Infinity;

  for (const info of pages) {
    const width = info.w * k * shown;
    const height = info.h * k * shown;
    const left = origin.left + (metrics.padX + Math.max(0, (content - info.w * k) / 2)) * shown;
    const screenTop = origin.top + top * shown;
    top += info.h * k + pageGapBefore(info.index + 1);
    if (clientX >= left && clientX <= left + width && clientY >= screenTop && clientY <= screenTop + height) {
      return { index: info.index, left, top: screenTop };
    }
    const distance = Math.min(
      Math.abs(clientY - screenTop),
      Math.abs(clientY - (screenTop + height))
    );
    if (distance < bestDistance) {
      bestDistance = distance;
      best = { index: info.index, left, top: screenTop };
    }
  }
  return best;
}

/**
 * 立刻把画面缩到 `next`。
 *
 * 三件事一起做：
 *
 * 1. **页框到位**：把「按新比例排版后这一页会在哪」算出来，用一个 translate 抵消
 *    居中、内边距、页间距这些不随缩放走的偏移。这样预览里的页和落地后的页在同一个
 *    位置，不会先往左上跑再跳回中间。
 * 2. **水平居中**：水平锚点取**视口中心**，不是光标。页本来就是居中的，缩放时让它
 *    继续居中；用户手动横向滚过的话，中心处的内容留在原地，也不会被拉回去。
 *    （早先拿光标当水平锚点：页还装得下时靠居中摆位、一旦装不下改成咬光标，同一次
 *    连续缩放里规则中途换掉，后半段页就朝一边滑。）
 * 3. **竖直咬光标**：页是上下排的，跟着鼠标才自然。只有真的溢出时才滚动，装得下
 *    的时候靠 translate 保持页框位置。
 */
function previewZoom(next, ax, ay) {
  const pages = pagesBox();
  const box = viewport();
  if (!pages || !box) return null;

  const rect = box.getBoundingClientRect();
  const metrics = layoutMetrics();
  const shown = state.view.zoom ? visualZoom / state.view.zoom : 1;
  const scale = state.view.zoom ? next / state.view.zoom : 1;
  const cursorX = rect.left + ax;
  const cursorY = rect.top + ay;
  // 水平锚点固定在视口中心；竖直锚点跟着光标。
  const centerX = rect.left + rect.width / 2;
  const anchorX = rect.width / 2;
  const k1 = state.view.zoom * BASE_PX_PER_PT;

  const near = metrics && state.data ? pageNear(cursorX, cursorY, metrics, shown) : null;
  const from = near ? pageFrame(near.index, state.view.zoom, metrics) : null;
  const to = near ? pageFrame(near.index, next, metrics) : null;
  const tx = from && to ? to.left - from.left * scale : 0;
  const ty = from && to ? to.top - from.top * scale : 0;

  // 改 transform 会改变可滚动范围：缩小的时候内容变矮，浏览器会当场把
  // scrollTop/scrollLeft 往回夹（页尾尤其明显）。所以先记下旧值，改完
  // transform 后按「旧值 + 增量」绝对赋值；用 `+=` 会把增量叠在已经被夹过
  // 的值上，页尾缩小时就会多减一次，画面跳到更上面去。
  const scrollX = box.scrollLeft;
  const scrollY = box.scrollTop;
  pages.style.transformOrigin = '0 0';
  pages.style.transform = `translate(${tx}px, ${ty}px) scale(${scale})`;

  let page = null;
  let pxPt = 0;
  let pyPt = 0;
  if (near && from) {
    // 两个锚点各自落在这一页里的位置（pt），落地时按它们反算滚动位置
    pxPt = (centerX - near.left) / (k1 * shown);
    pyPt = (cursorY - near.top) / (k1 * shown);
    // 锚点在内容坐标里的位置：滚动增量要按它算，translate 的增量也算进去
    const localX = from.left + pxPt * k1;
    const localY = from.top + pyPt * k1;
    // 只有这一轴真的溢出时才滚动。页装得下的时候是靠 translate 保持居中的，
    // 这时候再滚就是把页推出居中位置（transform 让可滚动范围变大了，浏览器
    // 允许滚，但不该滚）。
    const fit = overflows(metrics, next);
    if (fit.x) box.scrollLeft = scrollX + localX * (scale - shown) + (tx - previewShift.x);
    if (fit.y) box.scrollTop = scrollY + localY * (scale - shown) + (ty - previewShift.y);
    page = near.index;
  }

  previewShift = { x: tx, y: ty };
  visualZoom = next;
  state.view.zoomPreview = next;
  renderZoom();
  return { page, pxPt, pyPt, ax: anchorX, ay };
}

/**
 * 把预览中的缩放真正落地：按新比例重排、重取位图。
 *
 * 排版必须用 `state.view.zoom`，而不是屏幕上的比例——预览期间 DOM 还是按
 * 旧比例排的，快照落地时调用的 `layoutPages()` 也照旧比例算，两边才对得上。
 *
 * 滚动位置按「落地后这一页的实际位置」反算：把两个锚点（水平是视口中心、竖直是
 * 光标）在这一页里的位置换算成新的像素坐标，再看它们离目标差多少就滚多少。
 * 居中、内边距、页间距这些不随缩放走的偏移都由排版自己算好，不需要另写一套公式。
 */
export function settleZoom() {
  if (settleTimer) {
    window.clearTimeout(settleTimer);
    settleTimer = 0;
  }
  const pending = pendingZoom;
  if (!pending) return;
  pendingZoom = null;

  const pages = pagesBox();
  const box = viewport();
  if (pages) {
    pages.style.transform = '';
    pages.style.transformOrigin = '';
  }
  previewShift = { x: 0, y: 0 };
  visualZoom = pending.zoom;
  state.view.zoomPreview = null;
  state.view.zoom = pending.zoom;
  state.view.dpi = dpiForZoom(pending.zoom);

  layoutPages();
  renderZoom();

  if (pending.page !== null) {
    const el = pageEl(pending.page);
    if (el) {
      const k = pending.zoom * BASE_PX_PER_PT;
      const rect = el.getBoundingClientRect();
      const boxRect = box.getBoundingClientRect();
      // 两个锚点现在跑到哪儿了，离目标差多少就滚多少
      box.scrollLeft += rect.left + pending.pxPt * k - (boxRect.left + pending.ax);
      box.scrollTop += rect.top + pending.pyPt * k - (boxRect.top + pending.ay);
    }
  }
  reloadVisible();
}

/**
 * 设成绝对比例。
 *
 * `anchor` 只用来定**竖直**锚点（页是上下排的，跟着光标才自然）；水平方向一律
 * 以视口中心为准，页才会在缩放时继续居中——见 `previewZoom` 的说明。
 */
export function setZoom(zoom, anchor = null, force = false) {
  const next = clampZoom(zoom);
  const dpiChanged = dpiForZoom(next) !== state.view.dpi;
  // 没有预览在跑时，「比例没变、档位也没变」就是空操作。
  if (next === state.view.zoom && !force && !dpiChanged && !pendingZoom) return;

  const box = viewport();
  const rect = box.getBoundingClientRect();
  const ax = anchor ? anchor.x : rect.width / 2;
  const ay = anchor ? anchor.y : rect.height / 2;
  state.view.fitWidth = false;

  const point = previewZoom(next, ax, ay);
  pendingZoom = {
    zoom: next,
    // 落地时按这两个目标点对齐：水平是视口中心，竖直是光标
    ax: point ? point.ax : rect.width / 2,
    ay: point ? point.ay : ay,
    page: point ? point.page : null,
    pxPt: point ? point.pxPt : 0,
    pyPt: point ? point.pyPt : 0,
  };
  if (settleTimer) window.clearTimeout(settleTimer);
  settleTimer = window.setTimeout(settleZoom, SETTLE_MS);
}

/**
 * 相对当前**看得见的**比例缩放。
 *
 * 必须用预览中的比例，不能用 `state.view.zoom`（那是已排版的比例）：预览期间
 * 它还没更新，连滚两格滚轮会算出同一个目标值，第二格就白滚了——手感上就是
 * 「缩放一下卡住一百多毫秒」。
 */
export function zoomBy(factor, anchor = null) {
  const current = state.view.zoomPreview ?? state.view.zoom;
  setZoom(current * factor, anchor);
}

/**
 * 适合宽度。
 *
 * `resetScroll` 只在打开新文件时传 true：那时视口还停在上一份文件的滚动位置，
 * 得回到顶部。点按钮、拖窗口大小都必须留在当前页——以前这里无条件
 * `scrollTop = 0`，在第 30 页点一下适合宽度就跳回第 1 页了。
 */
export function fitWidth(resetScroll = false) {
  const pages = state.data && state.data.pages;
  if (!pages || !pages.length) return;
  const box = viewport();
  const widest = Math.max(...pages.map((p) => p.w));
  // 左右各留 48px 的留白（.pages 的 padding），两边必须一样宽。
  const available = Math.max(80, box.clientWidth - 96);
  const zoom = clampZoom(available / (widest * BASE_PX_PER_PT));
  // setZoom 会把 fitWidth 清掉（它代表「用户手动缩放过」），所以缩完再置位。
  setZoom(zoom, null, true);
  // 这是离散动作，直接落地：否则下面的 scrollTop 会被「缩放落地时按锚点恢复
  // 滚动位置」覆盖掉，点一下适合宽度又回到原来那一页。
  settleZoom();
  state.view.fitWidth = true;
  if (resetScroll === true) box.scrollTop = 0;
}

export function resetZoom() {
  state.view.fitWidth = false;
  setZoom(1, null, true);
}

/** 把某一页滚到视口顶部。远距离直接跳：平滑滚动会一路经过中间页，每页都触发加载。 */
export function scrollToPage(index) {
  const box = viewport();
  const el = pageEl(index);
  if (!box || !el) return;
  const top = Math.max(0, el.offsetTop - 24);
  const far = Math.abs(top - box.scrollTop) > box.clientHeight * 1.5;
  box.scrollTo({ top, behavior: far ? 'auto' : 'smooth' });
  // 不等 IntersectionObserver 的下一帧，立刻按新位置排一次加载
  pump();
}

/** 属性栏底部那个"跳转到第 N 页"。 */
export function pageJump() {
  const input = document.getElementById('pageJump');
  if (!input || !state.data) return;
  const total = state.data.pages.length;
  if (!total) return;
  const raw = Number.parseInt(input.value, 10);
  if (!Number.isFinite(raw)) {
    input.value = '';
    return;
  }
  scrollToPage(Math.min(total, Math.max(1, raw)) - 1);
  input.value = '';
  input.blur();
}

/** 缩放百分比输入框：接受 "150"、"150%" 两种写法。 */
function commitZoomInput() {
  const input = document.getElementById('zoomValue');
  if (!input) return;
  const percent = Number.parseFloat(String(input.value).replace(/[^\d.]/g, ''));
  if (!Number.isFinite(percent) || percent <= 0) {
    renderZoom();
    return;
  }
  setZoom(percent / 100, null, true);
  renderZoom();
}

/** 视口中心落在哪一页。粘贴图片时用它决定落到哪页。 */
export function currentPage() {
  if (!state.data || !state.data.pages.length) return 0;
  const box = viewport();
  const rect = box.getBoundingClientRect();
  const centre = rect.top + rect.height / 2;

  let best = 0;
  let bestDistance = Infinity;
  for (const info of state.data.pages) {
    const el = pageEl(info.index);
    if (!el) continue;
    const bounds = el.getBoundingClientRect();
    if (centre >= bounds.top && centre <= bounds.bottom) return info.index;
    const distance = Math.min(Math.abs(centre - bounds.top), Math.abs(centre - bounds.bottom));
    if (distance < bestDistance) {
      bestDistance = distance;
      best = info.index;
    }
  }
  return best;
}

/* ---------- 事件绑定 ---------- */

export function bindCanvas() {
  const box = viewport();

  // 快照落地会重新布局：文档状态可能变了（比如保存完成），失败过的页值得再试一次
  document.addEventListener('layout:done', () => {
    failed.clear();
    pump();
  });

  let scrollFrame = 0;
  box.addEventListener('scroll', () => {
    if (scrollFrame) return;
    scrollFrame = window.requestAnimationFrame(() => {
      scrollFrame = 0;
      renderPageIndicator(currentPage());
      // 当前页变了，加载窗口跟着挪；不停留在上一次的窗口上
      pump();
    });
  });

  box.addEventListener(
    'wheel',
    (event) => {
      if (!event.ctrlKey) return; // 普通滚轮交给浏览器，deltaMode 由它处理
      event.preventDefault();
      const rect = box.getBoundingClientRect();
      const factor = event.deltaY < 0 ? 1.1 : 1 / 1.1;
      zoomBy(factor, { x: event.clientX - rect.left, y: event.clientY - rect.top });
    },
    { passive: false }
  );

  // 缩放百分比可以直接输入
  const zoomInput = document.getElementById('zoomValue');
  if (zoomInput) {
    zoomInput.addEventListener('focus', () => zoomInput.select());
    zoomInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        commitZoomInput();
        zoomInput.blur();
      } else if (event.key === 'Escape') {
        event.preventDefault();
        zoomInput.value = `${Math.round(state.view.zoom * 100)}%`;
        zoomInput.blur();
      }
    });
    zoomInput.addEventListener('blur', commitZoomInput);
  }

  const jumpInput = document.getElementById('pageJump');
  if (jumpInput) {
    jumpInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        pageJump();
      }
    });
  }

  window.addEventListener('resize', () => {
    const dpr = window.devicePixelRatio || 1;
    if (dpr !== state.view.dpr) {
      state.view.dpr = dpr;
      state.view.dpi = dpiForZoom();
      layoutPages();
      reloadVisible();
      return;
    }
    if (state.view.fitWidth) {
      clearTimeout(zoomTimer);
      zoomTimer = window.setTimeout(fitWidth, 120);
    }
  });
}
