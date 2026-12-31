/* 前端状态。
   业务数据只信后端快照；这里只放纯视图状态（缩放、已加载的页、主题）。 */

export const BASE_PX_PER_PT = 96 / 72;
export const MIN_ZOOM = 0.1;
export const MAX_ZOOM = 8;

export const state = {
  strings: {},
  data: null,
  generation: -1,
  view: {
    zoom: 1,
    // 预览中的缩放：连续缩放时先用 transform 把画面放大/缩小（用屏幕上已有的
    // 像素，糊一点但立刻到位），停下来再把排版和高清位图补上。null 表示没有预览。
    zoomPreview: null,
    dpr: window.devicePixelRatio || 1,
    dpi: 96,
    theme: 'light',
    // 手势进行中：任何快照都不能落地，否则正在拖的元素会被重建、位置被拉回。
    gesture: false,
    // 保存进行中：画布与快捷键一律不响应，避免改动落到正在重建的文档上。
    busy: false,
  },
  // 最近一次落地快照的版本号；更小的 rev 一律丢弃。
  rev: -1,
  // 手势期间丢掉了快照，结束时需要补一次。
  stale: false,
};

export function pxPerPt() {
  return state.view.zoom * BASE_PX_PER_PT;
}

/** 当前文档是不是只读的（.psign 打开后只读）。 */
export function isReadonly() {
  return Boolean(state.data && state.data.doc && state.data.doc.readonly);
}

//: 页与页之间的空白按纸面高度的固定比例取：跟着纸面大小和缩放一起变，
//: 不同开本的文档（A4、A3、幻灯片）看起来间距比例一致。2% 约等于 A4 的 16.8pt。
export const PAGE_GAP_RATIO = 0.02;

/** 第 index 页（0 起）上方与前一页之间的空白（CSS px）；第一页没有上间距。 */
export function pageGapBefore(index, zoom = state.view.zoom) {
  const pages = (state.data && state.data.pages) || [];
  if (index <= 0 || index >= pages.length) return 0;
  const prev = pages[index - 1];
  const cur = pages[index];
  // 相邻两页高度不同时取较高的一页作基准，大页旁边的间距不会被压扁。
  const heightPt = Math.max(Number(prev.h) || 0, Number(cur.h) || 0);
  return heightPt * PAGE_GAP_RATIO * zoom * BASE_PX_PER_PT;
}

/** 背景图该用多少 DPI：让图片像素正好等于屏幕设备像素，再多就浪费带宽。 */
export function dpiForZoom(zoom = state.view.zoom) {
  const raw = 96 * zoom * state.view.dpr;
  return Math.min(300, Math.max(72, Math.round(raw / 24) * 24));
}

export function clampZoom(zoom) {
  return Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoom));
}

export function objectsOf(index) {
  if (!state.data) return [];
  // 按 z 升序：DOM 顺序就是视觉层级，稳定排序保证同 z 的相对次序不变。
  return state.data.objects.filter((o) => o.page === index).sort((a, b) => a.z - b.z);
}
