"use strict";

const $ = id => document.getElementById(id);
const viewport = $("viewport");
const world = $("world");
const icon = name => `<svg aria-hidden="true"><use href="icons.svg#${name}"></use></svg>`;
const phoneArt = "phone.svg";
const tabletArt = "tablet.svg";
const modelName = model => model === "ipad" ? "iPad" : "iPhone";
const busyStates = new Set(["starting", "running", "stopping"]);
const sessionId = /^[a-f0-9]{32}$/;
const reduce = (value, min, max) => Math.max(min, Math.min(max, value));
const text = (id, value) => { $(id).textContent = value; };
const showText = (id, value) => { text(id, value); $(id).hidden = !value; };
const freshId = () => crypto.randomUUID();
const elapsed = seconds => {
  const amount = Math.max(0, Math.floor(seconds));
  return `${Math.floor(amount / 60)}:${String(amount % 60).padStart(2, "0")}`;
};

const fragment = new URLSearchParams(location.hash.slice(1));
let token = fragment.get("token") || "";
if (fragment.has("token")) {
  history.replaceState(null, "", location.pathname + location.search);
  try {
    if (token) sessionStorage.setItem("apploop.sessionToken", token);
    else sessionStorage.removeItem("apploop.sessionToken");
  } catch {}
} else {
  try { token = sessionStorage.getItem("apploop.sessionToken") || ""; } catch {}
}

async function request(path, args, timeout = 15000, keepalive = false) {
  if (!token) throw new Error("请用 apploop 命令打开 Studio 以连接本地服务。");
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  try {
    const result = await fetch(path, {
      method: args === undefined ? "GET" : "POST",
      headers: { "X-AppLoop-Token": token, ...(args === undefined ? {} : { "Content-Type": "application/json" }) },
      body: args === undefined ? undefined : JSON.stringify(args),
      // WebKit otherwise sends Origin: null on same-origin POSTs when the
      // document uses no-referrer. Keep strict Host, Origin, and token checks.
      referrerPolicy: "same-origin",
      credentials: "omit", mode: "same-origin", redirect: "error", cache: "no-store", signal: ctrl.signal, keepalive
    });
    const data = await result.json();
    if (!result.ok || !data.ok) {
      const error = new Error(data.error?.message || `本地服务返回 ${result.status}`);
      error.code = data.error?.code;
      throw error;
    }
    return data;
  } catch (error) {
    if (error.name === "AbortError") throw new Error("本地服务响应超时。");
    if (error instanceof TypeError || error instanceof SyntaxError) throw new Error("无法连接本地服务。");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}
const bridgeCalls = new Set(["tap", "snapshot", "runtime", "gatt", "pencil"]);
const api = (action, args, timeout = bridgeCalls.has(action) ? 24000 : 15000) => request(`/api/${action}`, args, timeout);
const evidence = createStudioEvidence({ api, onLegacy: () => { renderTimeline(); loadEvents(); } });

let devices = [
  { key: "demo-phone", model: "iphone", name: "iPhone · 相机测试", demo: true, x: 0, y: 0, template: true },
  { key: "demo-pad", model: "ipad", name: "iPad · 画笔工作台", demo: true, x: 283, y: 53, template: true }
];
const maxConfigurations = 100;
const positionLimit = 1_000_000;
const panLimit = 10_000_000;
let layoutSaved;
let layoutWanted;
let layoutWriting = false;
let layoutTimer;
let projectInfo = null;
let firstSessionScan = true;
let persistedLayout = false;
let selected = devices[0].key;
let online = false;
let pollBusy = false;
let order = 1;
let mode = "select";
let space = false;
let tx = 0, ty = 0, zoom = 1;
let autoFrame = true;
let gesture = null;
const pointers = new Map();
const entries = new Map();
const hiddenSessions = new Set();
const previewState = new Map();
const commands = new Map();
const pencils = new Map();
const drafts = new Map();
const targetLists = new Map();
const eventLists = new Map();
const runtimeStates = new Map();
let runtimeStreamFocus;
const gattStates = new Map();
const galleryStates = new Map();
let overviewRect;
let noticeTimer;
let editing;
let collapsedByUser = false;
let inspectorPreview = null;
const chosen = () => devices.find(device => device.key === selected);
const live = device => device?.session?.state === "running" && device.session.stage !== "diagnose_exit";
const isBusy = device => busyStates.has(device?.session?.state);
const getPencil = key => {
  if (!pencils.has(key)) pencils.set(key, { strokes: [], overlays: [], error: "", receipt: null, pending: false, queued: [], hover: null });
  return pencils.get(key);
};
const dimensions = device => {
  if (device.model !== "ipad") {
    return { width: 205, height: device.ratio ? 16 + 189 / device.ratio : 416 };
  }
  return device.ratio && device.ratio < 1 ? { width: 287, height: 22 + 265 / device.ratio } :
    { width: 451, height: device.ratio ? 22 + 429 / device.ratio : 313 };
};
const statusLabels = { starting: "启动中", running: "运行中", stopping: "停止中", stopped: "已停止", error: "出错" };
const stageLabels = {
  queued: "等待启动", accepted: "已接受请求", starting: "正在启动", build: "正在构建", building: "正在构建",
  boot: "正在启动模拟器", booting: "正在启动模拟器", install: "正在安装", installing: "正在安装",
  diagnose_exit: "进程已退出，正在核对崩溃报告", launch: "正在打开应用", launching: "正在打开应用", ready: "已就绪", running: "实时会话",
  stopping: "资源清理中", stopped: "资源已停止", error: "运行出错", preparing: "正在准备"
};

function say(message) {
  clearTimeout(noticeTimer);
  showText("notice", message);
  noticeTimer = setTimeout(() => { $("notice").hidden = true; }, 4700);
}
function layoutSnapshot() {
  const sorted = [...devices].sort((a, b) => (a.depth || 0) - (b.depth || 0));
  const depths = new Map(sorted.map((device, index) => [device.key, index + 1]));
  const configurations = devices.map(device => ({
    key: device.key,
    model: device.model,
    name: device.name,
    demo: Boolean(device.demo),
    x: reduce(device.x ?? 0, -positionLimit, positionLimit),
    y: reduce(device.y ?? 0, -positionLimit, positionLimit),
    depth: depths.get(device.key),
    path: device.path || "",
    scheme: device.scheme || "",
    link: device.link || null,
    imported: Boolean(device.imported),
    template: Boolean(device.template),
    manual: Boolean(device.manual)
  }));
  return JSON.stringify({
    version: 1,
    configurations,
    selected: chosen()?.key ?? null,
    hidden: [...hiddenSessions].slice(-100),
    view: autoFrame ? null : {
      x: reduce(tx, -panLimit, panLimit), y: reduce(ty, -panLimit, panLimit), zoom
    },
    inspector: collapsedByUser ? !$("shell").classList.contains("collapsed") : null,
    timeline: !$("timeline-body").hidden
  });
}

function save() {
  if (layoutSaved === undefined) return;
  const body = layoutSnapshot();
  if (body === layoutWanted) return;
  layoutWanted = body;
  clearTimeout(layoutTimer);
  layoutTimer = setTimeout(flushLayout, 240);
}

async function flushLayout() {
  clearTimeout(layoutTimer);
  layoutTimer = undefined;
  if (layoutWriting || layoutWanted === layoutSaved) return;
  const body = layoutWanted;
  layoutWriting = true;
  try {
    await request("/api/layout", { layout: JSON.parse(body) }, 5000, body.length < 16000);
    layoutSaved = body;
  } catch {
    if (layoutWanted === body && !document.hidden) say("无法保存画布布局。");
  } finally {
    layoutWriting = false;
    if (layoutTimer === undefined && layoutWanted !== body) flushLayout();
  }
}

function restore(layout) {
  if (!layout) return;
  persistedLayout = true;
  devices = layout.configurations;
  selected = layout.selected;
  order = Math.max(0, ...devices.map(device => device.depth));
  layout.hidden.forEach(id => hiddenSessions.add(id));
  if (layout.inspector !== null) {
    collapsedByUser = true;
    setInspector(layout.inspector, null);
  }
  $("timeline-body").hidden = !layout.timeline;
  $("timeline-toggle").setAttribute("aria-expanded", String(layout.timeline));
  if (layout.view) {
    ({ x: tx, y: ty, zoom } = layout.view);
    autoFrame = false;
  }
}

function statusOf(device) {
  if (inventory.accepts(device)) return inventory.status(device);
  const state = device.session?.state;
  if (commands.get(device.key) === "start" && !busyStates.has(state)) return ["starting", "提交启动"];
  if (commands.get(device.key) === "stop") return ["stopping", "正在停止"];
  return [state || "", statusLabels[state] || "未启动"];
}
function setStatus(node, device) {
  const [state, label] = statusOf(device);
  node.className = `device-status ${state}`;
  node.lastElementChild.textContent = label;
}
function newEntry(device) {
  const node = document.createElement("article");
  node.className = "device";
  node.tabIndex = 0;
  node.dataset.key = device.key;
  node.innerHTML = `<div class="device-header"><span class="node-icon"></span><span class="device-label"></span><span class="device-status"><i></i><span></span></span></div>
    <div class="device-frame">
      <div class="device-screen">
        <img class="offline-art" alt="" draggable="false">
        <img class="live-image" alt="" draggable="false" hidden>
        <canvas class="ink" aria-hidden="true"></canvas>
        <span class="empty-preview" hidden></span>
        <span class="preview-badge"></span>
      </div>
      <i class="island"></i>
      <div class="selection" aria-hidden="true">${"<i class='handle'></i>".repeat(4)}</div>
    </div>`;
  const query = selector => node.querySelector(selector);
  const entry = {
    node, glyph: query(".node-icon"), label: query(".device-label"), status: query(".device-status"),
    screen: query(".device-screen"), art: query(".offline-art"), img: query(".live-image"),
    ink: query(".ink"), empty: query(".empty-preview"), badge: query(".preview-badge"), model: null
  };
  node.addEventListener("keydown", event => {
    if (event.key === "Enter") {
      selectDevice(device.key);
      if (narrow.matches) setInspector(true, device);
      event.preventDefault();
    }
  });
  entry.img.addEventListener("load", () => review.markLive(device, entry));
  entries.set(device.key, entry);
  world.append(node);
  return entry;
}
function renderDevice(device) {
  const entry = entries.get(device.key) || newEntry(device);
  const size = dimensions(device);
  entry.node.style.setProperty("--device-width", `${size.width}px`);
  entry.node.style.setProperty("--device-height", `${size.height}px`);
  entry.node.style.transform = `translate(${device.x}px,${device.y}px)`;
  entry.node.classList.toggle("selected", selected === device.key);
  entry.node.style.zIndex = device.depth || 0;
  entry.node.setAttribute("aria-label", device.name + " · " + statusOf(device)[1]);
  entry.label.textContent = device.name;
  entry.node.dataset.sessionId = device.session?.id || "";
  entry.node.dataset.demo = String(Boolean(device.session?.demo));
  if (entry.model !== device.model) {
    entry.model = device.model;
    entry.glyph.innerHTML = icon(device.model === "ipad" ? "tablet" : "phone");
    entry.node.classList.toggle("tablet", device.model === "ipad");
    entry.node.classList.toggle("phone", device.model !== "ipad");
    entry.node.classList.toggle("attached", inventory.accepts(device));
    entry.art.src = device.model === "ipad" ? tabletArt : phoneArt;
  }
  setStatus(entry.status, device);
  renderPreview(device, entry);
  drawInk(device);
}
function renderPreview(device, entry) {
  if (inventory.accepts(device)) {
    inventory.preview(device, entry);
    review.markLive(device, entry);
    return;
  }
  const state = previewState.get(device.session?.id);
  const permitted = online && live(device) && device.session.allowPreview;
  const url = permitted ? state?.url : null;
  if (url && entry.img.getAttribute("src") !== url) entry.img.src = url;
  if (!url && entry.img.hasAttribute("src")) entry.img.removeAttribute("src");
  entry.img.hidden = !url;
  review.markLive(device, entry);
  const running = live(device);
  entry.art.hidden = running;
  entry.empty.hidden = !running || !!url;
  const previewError = permitted ? state?.error : "";
  entry.empty.textContent = !online ? "本地连接已断开" : !device.session?.allowPreview ? "此会话未授权屏幕预览" :
    previewError || "正在等待屏幕预览…";
  entry.badge.hidden = running && !url;
  entry.badge.classList.toggle("real-preview", !!url);
  const stateLabel = statusOf(device)[1];
  entry.badge.textContent = url ? "应用画面 · 实时" : `插画预览 · ${device.model === "ipad" && getPencil(device.key).strokes.length ? "本地笔迹" : stateLabel}`;
  entry.art.alt = device.model === "ipad" ? "预览插画：暖色纸面上的天文台墨线速写" : "预览插画：山间湖泊取景画面";
}
function selectDevice(key) {
  if (selected !== key) endHover(chosen());
  selected = key;
  const device = chosen();
  if (device) {
    device.depth = ++order;
    $("options-menu").hidden = true;
    $("options").setAttribute("aria-expanded", "false");
  }
  render();
  save();
  if (live(device) && !getPencil(key).receipt && !getPencil(key).checked) readPencil(device);
  if (shouldLoadEvents()) loadEvents();
}
function render() {
  const keys = new Set(devices.map(d => d.key));
  for (const [key, entry] of entries) if (!keys.has(key)) {
    entry.node.remove();
    entries.delete(key);
  }
  devices.forEach(renderDevice);
  $("empty").hidden = devices.length > 0;
  text("device-count", `${devices.length} 台设备`);
  renderInspector();
  renderOverview();
  renderTimeline();
}
function renderView() {
  world.style.transform = `translate(${tx}px,${ty}px) scale(${zoom})`;
  const spacing = narrow.matches ? Math.max(20, 22 * zoom) : 22 * zoom;
  viewport.style.setProperty("--label-size", `${reduce(11 / zoom, 12, 18)}px`);
  viewport.style.setProperty("--status-size", `${reduce(9 / zoom, 9, 14)}px`);
  viewport.style.backgroundSize = `${spacing}px ${spacing}px`;
  viewport.style.backgroundPosition = `${tx % spacing}px ${ty % spacing}px`;
  text("zoom-reset", `${Math.round(zoom * 100)}%`);
  renderOverview();
}
function deviceBounds(device, x = device.x, y = device.y) {
  const { width, height } = dimensions(device);
  return { left: x - 5, top: y - 4, right: x + width + 5, bottom: y + height + 40 };
}
function bounds(items = devices) {
  if (!items.length) return { left: -120, top: -120, right: 120, bottom: 120 };
  const boxes = items.map(device => deviceBounds(device));
  return {
    left: Math.min(...boxes.map(b => b.left)), top: Math.min(...boxes.map(b => b.top)),
    right: Math.max(...boxes.map(b => b.right)), bottom: Math.max(...boxes.map(b => b.bottom))
  };
}
function viewMargins() {
  const small = narrow.matches;
  return {
    left: small ? 26 : viewport.clientWidth < 675 ? 62 : 80,
    right: small ? 15 : viewport.clientWidth < 675 ? 22 : 51,
    top: review.annotating() ? 85 : small ? 47 : viewport.clientHeight < 500 ? 60 : 77,
    bottom: small ? 60 : viewport.clientHeight < 500 ? 64 : 90
  };
}
function frame(items, limit = 1.1) {
  const b = bounds(items);
  const width = viewport.clientWidth;
  const height = viewport.clientHeight;
  const { left, right, top, bottom } = viewMargins();
  zoom = reduce(Math.min((width - left - right) / (b.right - b.left),
    (height - top - bottom) / (b.bottom - b.top)), 0.12, limit);
  tx = (left + width - right) / 2 - (b.right + b.left) * zoom / 2;
  ty = (top + height - bottom) / 2 - (b.bottom + b.top) * zoom / 2;
  renderView();
}
function fit() {
  inspectorPreview = null;
  autoFrame = true;
  frame(devices);
}
function refreshView() {
  const focused = devices.find(device => device.key === inspectorPreview);
  if (focused) frame([focused]);
  else if (autoFrame) fit();
  else renderView();
}
function showDevice(device) {
  if (viewContains(deviceBounds(device))) return;
  autoFrame = false;
  frame([device], zoom);
  save();
}
function zoomAt(next, x = viewport.clientWidth / 2, y = viewport.clientHeight / 2) {
  const updated = reduce(next, 0.12, 4);
  tx = x - (x - tx) * updated / zoom;
  ty = y - (y - ty) * updated / zoom;
  zoom = updated;
  autoFrame = false;
  inspectorPreview = null;
  renderView();
  save();
}
function box(parent, { x, y, width, height, fill, stroke, rx = 1 }) {
  const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
  for (const [key, value] of Object.entries({ x, y, width, height, fill, stroke, rx })) rect.setAttribute(key, value);
  parent.append(rect);
}
function renderOverview() {
  const map = $("overview-map");
  const b = bounds();
  const vx = -tx / zoom, vy = -ty / zoom;
  const vw = viewport.clientWidth / zoom, vh = viewport.clientHeight / zoom;
  const left = Math.min(vx, b.left), top = Math.min(vy, b.top);
  const right = Math.max(vx + vw, b.right), bottom = Math.max(vy + vh, b.bottom);
  const scale = Math.min(122 / (right - left), 51 / (bottom - top));
  const ox = (132 - (right - left) * scale) / 2;
  const oy = (60 - (bottom - top) * scale) / 2;
  overviewRect = { left, top, scale, ox, oy };
  map.replaceChildren();
  if (!Number.isFinite(scale) || scale <= 0) return;
  devices.forEach(device => {
    const size = dimensions(device);
    box(map, { x: ox + (device.x - left) * scale, y: oy + (device.y + 35 - top) * scale,
      width: size.width * scale, height: size.height * scale, fill: device.key === selected ? "#b8bbf4" : "#dadedf", stroke: "#9299c3" });
  });
  box(map, { x: ox + (vx - left) * scale, y: oy + (vy - top) * scale, width: vw * scale, height: vh * scale,
    fill: "#6b70ef0d", stroke: "#797ee1", rx: 2 });
}

function previewClear(state) {
  state.ctrl?.abort();
  if (state.url) URL.revokeObjectURL(state.url);
  state.url = null;
  state.error = "";
}
function screenVisible(device) {
  if (virtualPencil.showing(device)) return true;
  const bounds = entries.get(device.key)?.screen.getBoundingClientRect();
  const area = viewport.getBoundingClientRect();
  return bounds && bounds.right > area.left && bounds.left < area.right && bounds.bottom > area.top && bounds.top < area.bottom;
}
async function refreshPreview(device, state) {
  const id = device.session.id;
  const started = Date.now();
  const ctrl = new AbortController();
  state.ctrl = ctrl;
  const timer = setTimeout(() => ctrl.abort(), 7900);
  try {
    const result = await fetch(`/api/preview/${id}`, {
      headers: { "X-AppLoop-Token": token }, signal: ctrl.signal, cache: "no-store",
      credentials: "omit", mode: "same-origin", redirect: "error"
    });
    if (!result.ok || !result.headers.get("content-type")?.startsWith("image/jpeg")) {
      let hint = "屏幕预览暂不可用";
      if (result.headers.get("content-type")?.includes("application/json")) {
        const data = await result.json();
        hint = data.error?.message || hint;
      }
      throw new Error(hint);
    }
    const blob = await result.blob();
    if (ctrl.signal.aborted || !online || !live(device) || device.session.id !== id || !screenVisible(device) || document.hidden) return;
    const url = URL.createObjectURL(blob);
    const test = new Image();
    test.src = url;
    try { await test.decode(); } catch { URL.revokeObjectURL(url); throw new Error("屏幕预览无法解码"); }
    if (ctrl.signal.aborted || !online || !live(device) || device.session.id !== id || !screenVisible(device) || document.hidden) {
      URL.revokeObjectURL(url);
      return;
    }
    const ratio = test.naturalWidth / test.naturalHeight;
    if (!review.holds(device) && Number.isFinite(ratio) && ratio > .23 && ratio < 4 && device.ratio !== ratio) {
      resizeDevice(device, ratio);
    }
    if (state.url) URL.revokeObjectURL(state.url);
    state.url = url;
    state.error = "";
    const ink = getPencil(device.key);
    ink.overlays = ink.overlays.filter(overlay => !overlay.until || started < overlay.until);
  } catch (error) {
    if (!ctrl.signal.aborted) {
      if (state.url) URL.revokeObjectURL(state.url);
      state.url = null;
      state.error = error.message;
    }
  } finally {
    clearTimeout(timer);
    state.ctrl = null;
    state.next = state.refreshPending ? 0 : Date.now() + (state.error ? 1800 : 520);
    state.refreshPending = false;
    const entry = entries.get(device.key);
    if (entry) {
      renderPreview(device, entry);
      drawInk(device);
      if (virtualPencil.showing(device)) virtualPencil.sync();
    }
  }
}
// An acknowledgement may arrive while the previous preview is still in flight.
// Do not let that stale request postpone the next capture by a full poll interval.
function refreshAfterInput(device) {
  const state = previewState.get(device.session?.id);
  if (!state) return;
  state.next = 0;
  if (state.ctrl) state.refreshPending = true;
  else previewTick();
}

function previewTick() {
  inventory.watchTick();
  const wanted = new Set();
  for (const device of devices) {
    if (!online || document.hidden || !live(device) || !device.session.allowPreview || !sessionId.test(device.session.id) || !screenVisible(device)) continue;
    const id = device.session.id;
    wanted.add(id);
    if (!previewState.has(id)) previewState.set(id, { ctrl: null, url: null, error: "", next: 0 });
    const state = previewState.get(id);
    if (!review.holds(device) && !state.ctrl && Date.now() >= state.next) refreshPreview(device, state);
  }
  for (const [id, state] of previewState) if (!wanted.has(id)) {
    previewClear(state);
    if (!state.ctrl) previewState.delete(id);
    const device = devices.find(d => d.session?.id === id);
    if (device && entries.has(device.key)) renderPreview(device, entries.get(device.key));
  }
}

const sourceFields = ["camera", "microphone", "duration", "fps", "seed", "tone"];
const mediaNames = { off: "关闭", synthetic: "合成", device: "Mac 实时输入" };
const actionErrors = new Map();
let inspectorKey;
let targetView;
let timelineView;
let connecting = false;
let sessionRevision = 0;
let permissionBusy = false;

const placementGap = 44;

function intersects(a, b, gap = 0) {
  return a.left < b.right + gap && a.right + gap > b.left &&
    a.top < b.bottom + gap && a.bottom + gap > b.top;
}

function viewContains(box) {
  const margin = viewMargins();
  return box.left * zoom + tx >= margin.left - 1 && box.right * zoom + tx <= viewport.clientWidth - margin.right + 1 &&
    box.top * zoom + ty >= margin.top - 1 && box.bottom * zoom + ty <= viewport.clientHeight - margin.bottom + 1;
}

function arrangeTemplates() {
  const phone = devices.find(device => device.model === "iphone");
  const pad = devices.find(device => device.model === "ipad");
  if (devices.length !== 2 || !phone?.template || !pad?.template) return false;
  const phoneSize = dimensions(phone);
  const padSize = dimensions(pad);
  if (narrow.matches) {
    phone.x = (Math.max(phoneSize.width, padSize.width) - phoneSize.width) / 2;
    pad.x = (Math.max(phoneSize.width, padSize.width) - padSize.width) / 2;
    phone.y = 0;
    pad.y = phoneSize.height + 94;
  } else {
    phone.x = 0;
    pad.x = phoneSize.width + 78;
    phone.y = Math.max(0, (padSize.height - phoneSize.height) / 2);
    pad.y = Math.max(0, (phoneSize.height - padSize.height) / 2);
  }
  return true;
}

function placeDevice(device, near = null) {
  const { width, height } = dimensions(device);
  const target = near ? { x: near.x, y: near.y } : { x: (viewport.clientWidth / 2 - tx) / zoom - width / 2,
    y: (viewport.clientHeight / 2 - ty) / zoom - (height + 35) / 2 };
  const occupied = devices.filter(other => other !== device).map(other => deviceBounds(other));
  const candidates = [target];
  for (const box of occupied) {
    const left = box.left - width - placementGap - 5;
    const right = box.right + placementGap + 5;
    const above = box.top - height - placementGap - 40;
    const below = box.bottom + placementGap + 4;
    for (const x of [left, right]) {
      candidates.push({ x, y: target.y }, { x, y: box.top + 4 }, { x, y: above }, { x, y: below });
    }
    for (const y of [above, below]) {
      candidates.push({ x: target.x, y }, { x: box.left + 5, y });
    }
  }
  const score = ({ x, y }, box) => {
    const dx = x - target.x;
    const dy = y - target.y;
    const distance = narrow.matches ? Math.hypot(dx * 1.45, dy) : Math.hypot(dx, dy * 1.35);
    return (near || viewContains(box) ? 0 : 1e9) + distance;
  };
  let bestScore = Infinity;
  for (const candidate of candidates) {
    const x = Math.round(candidate.x);
    const y = Math.round(candidate.y);
    const box = deviceBounds(device, x, y);
    if (occupied.some(other => intersects(box, other, placementGap - 1))) continue;
    const value = score(candidate, box);
    if (value >= bestScore) continue;
    bestScore = value;
    device.x = x;
    device.y = y;
  }
}

function resizeDevice(device, ratio) {
  if (device.ratio === ratio) return;
  if (gesture?.kind === "draw" && gesture.device === device) {
    const interrupted = gesture;
    gesture = null;
    releaseStroke(interrupted, null, true);
  }
  device.ratio = ratio;
  if (arrangeTemplates()) {
    render();
    refreshView();
    return;
  }
  const box = deviceBounds(device);
  const crowded = devices.filter(other => other !== device && intersects(box, deviceBounds(other), 10));
  if (device.manual) {
    for (const other of crowded) {
      if (!other.manual) placeDevice(other, other);
    }
  } else if (crowded.length) {
    placeDevice(device, device);
  }
  render();
  refreshView();
  save();
}

function adoptSession(device, session) {
  if (device.session?.id !== session.id) {
    // The scratch sheet belongs to this tab, never to a simulator session.
    const prior = pencils.get(device.key);
    clearTimeout(prior?.hoverTimer);
    pencils.delete(device.key);
    if (prior) getPencil(device.key).strokes = prior.strokes;
    drafts.delete(device.key);
    targetLists.delete(device.key);
    runtimeStates.delete(device.key);
    gattStates.delete(device.key);
    galleryStates.delete(device.key);
    actionErrors.delete(device.key);
    if (selected === device.key) inspectorKey = null;
  }
  device.session = session;
  device.link = session.id;
  if (!live(device) && device.ratio) resizeDevice(device, null);
  if (session.pencil?.layer) getPencil(device.key).receipt = session.pencil;
}

async function poll() {
  if (!online || pollBusy || document.hidden) return;
  pollBusy = true;
  const revision = sessionRevision;
  try {
    const result = await api("list", {}, 6400);
    if (!online || revision !== sessionRevision) return;
    const initial = firstSessionScan;
    firstSessionScan = false;
    let added = 0;
    let preferred;
    let reusedTemplate = false;
    const known = result.sessions.filter(session => sessionId.test(session.id) && ["iphone", "ipad"].includes(session.model));
    for (const session of known) {
      let device = devices.find(d => d.link === session.id);
      if (!device) {
        if (!busyStates.has(session.state) || hiddenSessions.has(session.id) ||
          [...commands.values()].includes("start")) continue;
        const template = initial && devices.find(d => d.template && !d.link && d.model === session.model);
        if (template) {
          device = template;
          reusedTemplate = true;
          Object.assign(device, { name: session.name, demo: session.demo, imported: true });
        } else {
          if (devices.length >= maxConfigurations) continue;
          device = { key: session.id, name: session.name, model: session.model, demo: session.demo, imported: true };
          placeDevice(device);
          devices.push(device);
        }
        added++;
      }
      adoptSession(device, session);
      if (initial && isBusy(device) && (!preferred || live(device) && !live(preferred) ||
        live(device) === live(preferred) && device.model === "iphone" && preferred.model !== "iphone")) preferred = device;
    }
    if (initial && preferred && (!persistedLayout || reusedTemplate || !chosen())) {
      selected = preferred.key;
      preferred.depth = ++order;
    } else if (!selected && added) {
      selected = devices.at(-1)?.key;
    }
    if (initial || added) arrangeTemplates();
    render();
    if (initial || added) {
      if (autoFrame) refreshView();
      save();
    }
    previewTick();
    if (shouldLoadEvents()) loadEvents();
  } catch (error) {
    setConnection(false, error.message);
  } finally {
    pollBusy = false;
  }
}

function setConnection(state, message = "") {
  online = state;
  if (!state) inventory.stopWatches();
  const button = $("connection");
  button.classList.toggle("online", state);
  const pending = connecting && !message;
  button.classList.toggle("offline", !state && !pending);
  button.title = message || (state ? "本地服务已连接，点按刷新" : "重新连接");
  button.lastElementChild.textContent = state ? "本地已连接" : pending ? "正在连接" : "本地未连接";
  render();
  previewTick();
}

const labCheckCases = [
  { key: "login", label: "登录与账号切换", steps: 9, checks: 35 },
  { key: "recovery", label: "异常恢复", steps: 11, checks: 45 }
];
const labCheckPlatforms = ["ios", "android"];
let labCheckRunning = false;
let labCheckReceipt = null;

function labCheckRow(test, platform, state, message) {
  const row = $(`lab-check-${test.key}-${platform}`);
  row.dataset.state = state;
  row.textContent = message;
}

function labCheckTarget(target, test) {
  if (!Array.isArray(target.steps) || target.steps.length > test.steps ||
      ![0, 1, 2, 3, 4].includes(target.exitCode) ||
      !["passed", "failed", "not-started"].includes(target.cleanup?.status)) {
    throw new Error("回归报告格式无效。");
  }
  const checks = [];
  for (const [index, step] of target.steps.entries()) {
    if (step?.index !== index + 1 || typeof step.passed !== "boolean" ||
        typeof step.step !== "string" || step.checks !== undefined && !Array.isArray(step.checks) ||
        step.passed && !step.checks?.length) {
      throw new Error("回归步骤格式无效。");
    }
    const stepChecks = step.checks || [];
    if (stepChecks.some(check => typeof check?.passed !== "boolean" || typeof check.field !== "string") ||
        new Set(stepChecks.map(check => check.field)).size !== stepChecks.length) {
      throw new Error("回归检查格式无效。");
    }
    checks.push(...stepChecks);
  }
  if (checks.length > test.checks || new Set(target.steps.map(step => step.step)).size !== target.steps.length) {
    throw new Error("回归检查数量无效。");
  }
  const measured = checks.filter(check => check.passed).length;
  const reset = target.cleanup.status;
  const passed = target.exitCode === 0 && !target.failure && reset === "passed" &&
    target.steps.length === test.steps && target.steps.every(step => step.passed) && measured === test.checks;
  let message = `${measured} / ${test.checks} 项通过\n${target.steps.length} / ${test.steps} 步`;
  const failedStep = target.steps.find(step => !step.passed);
  if (failedStep) {
    message += ` · 第 ${failedStep.index} 步失败（${failedStep.step}）`;
  } else if (target.failure?.stage === "setup") {
    message += " · 初始重置失败";
  }
  if (target.failure?.code) message += ` · ${target.failure.code}`;
  const resetLabel = { passed: "重置通过", failed: "重置失败", "not-started": "未执行结束重置" };
  message += " · " + resetLabel[reset];
  return { measured, passed, reset, message, exitCode: target.exitCode };
}

function labCheckReport(response, name, test) {
  const report = response.report;
  if (response.ok !== true || response.exitCode !== 0 || report?.journey !== name ||
      report.bundled !== true || !Array.isArray(report.targets) || report.targets.length !== labCheckPlatforms.length) {
    throw new Error("回归报告格式无效。");
  }
  const results = labCheckPlatforms.map(platform => {
    const target = report.targets.find(target => target?.platform === platform);
    if (!target) throw new Error("回归报告缺少平台结果。");
    return { platform, ...labCheckTarget(target, test) };
  });
  const exitCode = Math.max(...results.map(result => result.exitCode));
  if (report.exitCode !== exitCode || report.ok !== (exitCode === 0) ||
      report.ok !== results.every(result => result.passed)) {
    throw new Error("回归报告状态不一致。");
  }
  for (const result of results) {
    labCheckRow(test, result.platform, result.passed ? "passed" : "failed", result.message);
  }
  return {
    report,
    measured: results.reduce((count, result) => count + result.measured, 0),
    reset: results.every(result => result.reset === "passed")
  };
}

function invalidateLabChecks() {
  let staleStill = false;
  for (const device of devices) {
    if (device.model === "android") {
      delete device.message;
      delete device.nodes;
      if (device.still && !device.watchFrame) {
        delete device.still;
        device.message = "回归前的单帧已清除，请重新读取屏幕。";
        staleStill = true;
      }
    } else if (device.session?.demo) {
      runtimeStates.delete(device.key);
      const errors = actionErrors.get(device.key);
      if (errors) delete errors.runtime;
      if (selected === device.key) inspectorKey = null;
    }
  }
  render();
  showText("lab-check-refresh", staleStill ? "Android 回归前的单帧已清除。关闭后可重新读取屏幕。" : "");
}

async function runLabChecks() {
  if (labCheckRunning || $("lab-check").hidden || !$("lab-check-dialog").open) return;
  const summary = $("lab-check-summary");
  if (!online || commands.size || devices.some(device => device.model === "android" && inventory.status(device)[0] === "starting")) {
    summary.dataset.state = "failed";
    summary.textContent = "请确认本地服务已连接，设备操作已完成。";
    $("lab-check-save").hidden = true;
    return;
  }
  labCheckRunning = true;
  labCheckReceipt = null;
  $("lab-check-run").disabled = $("lab-check-close").disabled = true;
  $("lab-check-save").hidden = true;
  showText("lab-check-refresh", "");
  summary.dataset.state = "";
  summary.focus();
  for (const test of labCheckCases) {
    for (const platform of labCheckPlatforms) labCheckRow(test, platform, "", "未运行");
  }
  const reports = [];
  let measured = 0;
  let problem = "";
  try {
    for (const test of labCheckCases) {
      const name = `runtime-${test.key}`;
      summary.textContent = `正在运行${test.label}…`;
      for (const platform of labCheckPlatforms) labCheckRow(test, platform, "", "运行中…");
      try {
        const response = await api("lab_check", { name, requestId: freshId().replaceAll("-", "") }, 240000);
        const result = labCheckReport(response, name, test);
        reports.push(result.report);
        measured += result.measured;
        if (!result.reset) {
          problem = `${test.label}的结束重置未确认，已停止回归。`;
          break;
        }
      } catch (error) {
        for (const platform of labCheckPlatforms) labCheckRow(test, platform, "failed", "结果未确认");
        problem = `${test.label}的结果未确认。 ${error.message}`;
        break;
      }
    }

    const expected = labCheckCases.reduce((count, test) => count + test.checks, 0) * labCheckPlatforms.length;
    const passed = reports.length === labCheckCases.length && reports.every(report => report.ok) && measured === expected;
    summary.dataset.state = passed ? "passed" : "failed";
    summary.textContent = passed ? `${measured} / ${expected} 项检查通过 · 两端重置通过` :
      (problem || "回归未全部通过，请查看各平台结果。");
    if (reports.length) labCheckReceipt = { ok: passed, measured, expected, reports };
  } finally {
    labCheckRunning = false;
    $("lab-check-close").disabled = $("lab-check-run").disabled = false;
    $("lab-check-save").hidden = !labCheckReceipt;
    invalidateLabChecks();
  }
}

function saveLabChecks() {
  if (labCheckRunning || !labCheckReceipt) return;
  const blob = new Blob([JSON.stringify(labCheckReceipt, null, 2) + "\n"], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = "apploop-lab-check.json";
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function showMobileLab(seconds) {
  for (const id of ["add", "attached-remove-group", "options", "session-action", "permissions"]) $(id).hidden = true;
  for (const id of ["camera", "microphone"]) $(id).querySelector('[value="device"]')?.remove();
  $("lab-check").hidden = $("lab-end").hidden = false;
  document.title = "双端演示 · TouchRig Studio";
  const deadline = Date.now() + seconds * 1000;
  const update = () => {
    const left = Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
    text("workspace", "双端演示 · " + elapsed(left) + " 后回收");
    if (left > 0 && !$("lab-end").disabled) setTimeout(update, 1000);
  };
  update();
}

async function endMobileLab() {
  if (projectInfo?.mobileLabSeconds == null || labCheckRunning || !await confirmAction("结束双端演示",
    "停止两台临时模拟器，清除本次演示的应用数据和画布。", "结束并回收")) return;
  $("lab-check").disabled = $("lab-end").disabled = true;
  try {
    await api("lab_end", {});
    setConnection(false);
    $("connection").disabled = true;
    text("workspace", "双端演示已结束");
    text("lab-end", "已请求回收");
    showText("notice", "已提交回收请求。请在启动窗口确认清理结果，然后关闭此页。");
  } catch (error) {
    $("lab-check").disabled = $("lab-end").disabled = false;
    say("无法结束演示。请在启动窗口按 Control-C。");
  }
}

async function connect() {
  if (connecting) return;
  connecting = true;
  $("connection").disabled = true;
  if (!online) setConnection(false);
  try {
    const info = await request("/api/info", undefined, 5000);
    const firstLabOpen = !projectInfo && Number.isInteger(info.mobileLabSeconds);
    const openPencil = !projectInfo && fragment.get("pencil") === "1";
    if (!projectInfo) {
      const { layout } = await request("/api/layout", undefined, 5000);
      restore(layout);
      arrangeTemplates();
      refreshView();
      layoutSaved = layoutWanted = layoutSnapshot();
    } else {
      flushLayout();
    }
    projectInfo = info;
    if (firstLabOpen) showMobileLab(info.mobileLabSeconds);
    else if (info.mobileLabSeconds == null) text("workspace", info.projectName);
    setConnection(true);
    await poll();
    if (firstLabOpen && online) await inventory.openDemo();
    else if (openPencil && online) virtualPencil.open();
  } catch (error) {
    connecting = false;
    setConnection(false, error.message);
    say(error.message);
  } finally {
    connecting = false;
    $("connection").disabled = false;
  }
}

function draft(device) {
  if (!drafts.has(device.key)) {
    const media = device.session?.media;
    const config = {
      camera: media?.camera || "off", microphone: media?.microphone || "off",
      duration: media?.endsAt > media?.startedAt ? reduce(Math.round(media.endsAt - media.startedAt), 1, 300) : 60,
      fps: media?.fps ?? 8, seed: media?.seed ?? 1, tone: media?.tone ?? 440
    };
    drafts.set(device.key, config);
  }
  return drafts.get(device.key);
}

function countPair(media, key, sent) {
  if (!media) return "—";
  return `${media[key] ?? 0} / ${media[sent] ?? 0}`;
}

function renderInspector() {
  virtualPencil.sync();
  const device = chosen();
  $("inspector-empty").hidden = !!device;
  const attached = inventory.accepts(device);
  const reviewing = review.render(device);
  $("device-inspector").hidden = reviewing || !device || attached;
  $("attached-inspector").hidden = reviewing || !attached;
  syncRuntimeStream(attached ? null : device);
  if (!attached) inventory.syncRuntime(null);
  if (padPairing && (!live(device) || device.session.id !== padPairing.sessionId)) closePad();
  if (!device) return;

  if (attached) {
    inspectorKey = null;
    inventory.inspector(device);
    return;
  }
  const s = device.session;
  const key = device.key;
  const m = s?.media;
  const cmd = commands.get(key);
  const running = online && live(device);
  const ready = running && !cmd;
  const p = getPencil(key);
  const receipt = p.receipt;
  const origin = device.demo ? "内置演示 · InputLab" : "当前项目应用";
  const changed = inspectorKey !== key;
  if (changed) {
    inspectorKey = key;
    $("device-glyph").innerHTML = icon(device.model === "ipad" ? "tablet" : "phone");
    const config = draft(device);
    sourceFields.forEach(field => { $(field).value = config[field]; });
    text("permission-status", "");
  }

  text("device-name", device.name);
  $("device-name").title = device.name;
  text("device-origin", `${modelName(device.model)} · ${origin}`);
  setStatus($("device-state"), device);
  text("device-stage", !online ? "等待本地连接" : stageLabels[s?.stage] || "");
  const crash = s?.error?.crash;
  const frame = crash?.frames?.[0];
  const termination = crash ? "应用崩溃 · " + crash.signal +
    (frame ? " · " + frame.file + ":" + frame.line : " · 未能定位源码行") :
    s?.error?.code === "APP_EXITED" ? "应用已退出，未找到匹配的崩溃报告。" : s?.error?.message;
  showText("session-error", termination || actionErrors.get(key)?.session);
  const action = $("session-action");
  const stopping = s?.state === "stopping" || cmd === "stop";
  const canStop = isBusy(device);
  const actionLabel = stopping ? "正在停止…" : cmd === "start" ? "正在提交…" :
    canStop ? "停止会话" : "启动会话";
  if (action.dataset.label !== actionLabel) {
    action.innerHTML = icon(canStop ? "stop" : "play");
    action.append(document.createTextNode(actionLabel));
    action.dataset.label = actionLabel;
  }
  action.classList.toggle("primary", !canStop);
  action.classList.toggle("secondary", canStop);
  action.disabled = !online || !!cmd || stopping;
  $("edit").disabled = canStop || !!cmd || !!device.imported;
  $("remove").disabled = canStop || !!cmd;

  let mediaHint = "启动设备后可应用输入源。";
  if (m && running) {
    const remaining = m.endsAt > 0 ? Math.max(0, Math.ceil(m.endsAt - Date.now() / 1000)) : 0;
    const sources = `相机 ${mediaNames[m.camera]} · 麦克风 ${mediaNames[m.microphone]}`;
    const progress = !m.startedAt ? "正在准备" : remaining ? `剩余 ${elapsed(remaining)}` : "等待回执";
    mediaHint = m.active ? `${sources} · ${progress}`
      : m.endsAt ? "本轮输入已结束。可重新应用输入。" : "当前无输入。";
  }
  text("media-hint", mediaHint);
  sourceFields.forEach(field => { $(field).disabled = !ready; });
  $("permissions").disabled = !online || permissionBusy;
  $("apply-source").disabled = !ready;
  $("stop-source").disabled = !ready || (!m?.active && m?.camera === "off" && m?.microphone === "off");
  showText("media-error", actionErrors.get(key)?.media || m?.error?.message);

  const local = !canStop && device.model === "ipad";
  let pencilStatus = "启动应用后读取 PencilKit 画布。";
  if (local) pencilStatus = "本地试画 · 启动后可向应用内画布送达笔划。";
  if (running) {
    if (!receipt?.canvasFound) pencilStatus = receipt?.canvasFound === false ? "应用中未找到 PencilKit 画布。" : "打开画布后选择画笔模式以读取。";
    else if (!s.allowPreview) pencilStatus = "此会话未授权预览。仍可执行测试、撤销和清除。";
    else {
      pencilStatus = `已送达 ${receipt.injectedStrokeCount ?? 0} 笔 · PencilKit 文档`;
      if (device.model === "ipad" && Number.isInteger(s.lab?.nativePencilCount)) {
        pencilStatus += ` · 原生触控 ${s.lab.nativePencilCount}`;
      }
    }
  }
  if (mode === "pencil" && (local || (running && receipt?.canvasFound && s.allowPreview))) {
    pencilStatus += ` 鼠标压力 ${$("vp-force").value}% · 滚轮调压。`;
  }
  text("pencil-status", pencilStatus);
  $("pencil-open").hidden = device.model !== "ipad" && !(running && (!device.demo || pencilRect(device)));
  $("pencil-mode").disabled = !local && !running;
  $("pencil-mode").setAttribute("aria-pressed", String(mode === "pencil"));
  for (const id of ["pencil-clear", "pencil-undo", "pencil-test"]) {
    $(id).disabled = !(local || (ready && receipt?.canvasFound)) || p.pending;
  }
  $("pencil-undo").disabled ||= local && p.strokes.length === 0;
  $("pencil-clear").disabled ||= local && p.strokes.length === 0;
  showText("pencil-error", p.error);
  showText("pencil-range", running && receipt?.canvasFound ? pencilRange(s.lab) : "");
  $("pad-open").hidden = projectInfo?.mobileLabSeconds != null || !(running && receipt?.canvasFound);
  $("pad-open").disabled = !ready || padPending;

  const events = eventLists.get(s?.id)?.events;
  const finished = events?.findLast(event => event.kind === s.state)?.ts;
  const end = isBusy(device) ? Date.now() / 1000 : finished;
  text("stat-time", s && end !== undefined ? elapsed(end - s.createdAt) : "—");
  text("stat-video", countPair(m, "videoDelivered", "videoFrames"));
  text("stat-audio", countPair(m, "audioDelivered", "audioPackets"));
  const route = m?.videoLayer === "AVCaptureVideoPreviewLayer" ? "相机预览层" : "输入桥";
  text("delivery", m ? `${route} · 丢弃画面 ${m.videoDropped ?? 0} 帧、音频 ${m.audioDropped ?? 0} 包` : "启动后显示实际发送和送达数量。");

  const loss = [["主机缓冲", m?.audioHostDropped], ["模拟器队列", m?.audioQueueDropped],
    ["连接中断", m?.audioDisconnectDropped], ["回调拒绝", m?.audioDeliveryDropped]]
    .filter(([, count]) => count > 0).map(([label, count]) => label + " " + count + " 包");
  showText("audio-loss", loss.length ? "丢包位置 · " + loss.join("，") : "");

  const targets = targetLists.get(key);
  if (changed || targetView !== targets) {
    targetView = targets;
    $("targets").replaceChildren(new Option("请选择", ""), ...(targets?.visible ?? []).map(target => new Option(target, target)));
  }
  $("snapshot").disabled = !ready;
  $("targets").disabled = !ready || !targets?.visible?.length;
  const target = $("targets").value;
  for (const id of ["tap", "hit-check", "text-check"]) $(id).disabled = !ready || !target;
  const detail = running && targets?.check?.target === target ? targets.check : null;
  showText("check-result", detail?.message);
  $("check-result").dataset.state = detail?.status || "";
  text("target-status", targets?.message ?? "");
  renderTools(device, ready, changed);
}

const runtimeLoginLabels = {
  "signed-in": "已登录", "unknown": "未知",
  "signed-out": "未登录", expired: "已过期"
};
const runtimeRouteLabels = { home: "首页 (home)", profile: "个人资料 (profile)", settings: "设置 (settings)" };
const runtimeStreamLabels = {
  waiting: "等待连接", legacy: "可手动读取", connected: "已连接 · 最新",
  paused: "调试器已暂停 · 上次状态", stale: "已连接 · 数据过期", disconnected: "未连接", stopped: "已停止", error: "读取失败"
};
function setRuntimeConnection(element, stream, prefix = "") {
  const state = stream?.state;
  const label = Object.hasOwn(runtimeStreamLabels, state) ? prefix + runtimeStreamLabels[state] : "";
  if (element.textContent !== label) element.textContent = label;
  element.hidden = !label;
  element.dataset.tone = state === "connected" ? "fresh" : ["stale", "paused", "error"].includes(state) ? "stale" : "";
}

function freshRuntimeStream(device) {
  const stream = device?.session?.runtimeStream;
  if (online && live(device) && sessionId.test(device.session.id) &&
      stream?.connected === true && stream.freshness === "fresh" &&
      typeof stream.processInstance === "string" && sessionId.test(stream.processInstance) &&
      Number.isSafeInteger(stream.seq) && stream.seq >= 0) return stream;
  return null;
}

function syncRuntimeStream(device) {
  const visible = !document.hidden && !$("shell").classList.contains("collapsed");
  const summary = visible ? freshRuntimeStream(device) : null;
  if (!device) {
    runtimeStreamFocus = null;
    return;
  }
  setRuntimeConnection($("runtime-connection"), online ? device.session?.runtimeStream : null, "应用 SDK · ");
  if (!summary) {
    runtimeStreamFocus = null;
    return;
  }
  const rt = getRuntime(device.key);
  const instance = summary.processInstance;
  if (rt.stream?.instance !== instance) rt.stream = { instance };
  const stream = rt.stream;
  if (runtimeStreamFocus?.stream !== stream) runtimeStreamFocus = { stream };
  if (stream.pending || stream.seq >= summary.seq ||
      (stream.attempted >= summary.seq && Date.now() < stream.retryAfter)) return;
  const focus = runtimeStreamFocus;
  const sid = device.session.id;
  const manualVersion = rt.manualVersion;
  stream.pending = true;
  stream.attempted = summary.seq;
  stream.retryAfter = Date.now() + 2500;
  api("stream", { sessionId: sid, operation: "snapshot" }).then(result => {
    const current = freshRuntimeStream(device);
    if (runtimeStreamFocus !== focus || chosen() !== device ||
        device.session.id !== sid || current?.processInstance !== instance ||
        result.processInstance !== instance || result.connected !== true || result.freshness !== "fresh" ||
        !Number.isSafeInteger(result.seq) || result.seq < Math.max(summary.seq, current.seq) || !result.snapshot) return;
    stream.seq = result.seq;
    stream.snapshot = result.snapshot;
    stream.manualVersion = manualVersion;
  }).catch(() => {
    // Retry a failed read on a later inspector refresh even if the app is idle.
    stream.retryAfter = Date.now() + 2500;
  }).finally(() => {
    stream.pending = false;
    if (runtimeStreamFocus !== focus) {
      stream.attempted = stream.seq;
      return;
    }
    renderInspector();
  });
}

function currentRuntimeSnapshot(device) {
  const rt = getRuntime(device.key);
  const summary = freshRuntimeStream(device);
  const stream = rt.stream;
  if (summary && stream?.instance === summary.processInstance && stream.seq >= summary.seq &&
      stream.manualVersion === rt.manualVersion) return stream.snapshot;
  const instance = device.session?.runtimeStream?.processInstance;
  return !instance || rt.snapshotInstance === instance ? rt.snapshot : null;
}

const runtimeIdentifier = /^[a-zA-Z0-9_.-]{1,64}$/;
const privateRuntimeFields = new Set(["key", "token", "nonce"]);
function formatRuntimeLogin(login) {
  const status = login?.status;
  if (!status) return "—";
  const label = Object.hasOwn(runtimeLoginLabels, status) ? runtimeLoginLabels[status] : status;
  return login.alias ? `${label} (${login.alias})` : label;
}

function formatRuntimeRoute(route) {
  return Object.hasOwn(runtimeRouteLabels, route) ? runtimeRouteLabels[route] : route || "—";
}

function renderRuntimeStorage(list, storage, omittedField) {
  // The host projects registered storage to booleans, integers and fixed symbols.
  const fields = Object.entries(storage || {}).filter(([name, value]) =>
    name !== omittedField && runtimeIdentifier.test(name) && !privateRuntimeFields.has(name.toLowerCase()) &&
    (typeof value === "boolean" || Number.isSafeInteger(value) ||
      typeof value === "string" && runtimeIdentifier.test(value)));
  list.hidden = fields.length === 0;
  const signature = JSON.stringify(fields);
  if (list.signature === signature) return;
  list.signature = signature;
  list.replaceChildren(...fields.map(([name, value]) => {
    const row = document.createElement("div");
    const label = document.createElement("dt");
    const entry = document.createElement("dd");
    label.textContent = name;
    entry.textContent = String(value);
    row.append(label, entry);
    return row;
  }));
}

const gattStateLabels = {
  idle: "空闲 (idle)", advertising: "广播中 (advertising)",
  scanned: "已扫描 (scanned)", connected: "已连接 (connected)"
};
const getRuntime = key => {
  if (!runtimeStates.has(key)) runtimeStates.set(key, { snapshot: null, manualVersion: 0, route: "home", mock: "success" });
  return runtimeStates.get(key);
};
const getGatt = key => {
  if (!gattStates.has(key)) gattStates.set(key, { snapshot: null, char: "2A37", value: "42" });
  return gattStates.get(key);
};
const getGallery = key => {
  if (!galleryStates.has(key)) galleryStates.set(key, { asset: "", status: "" });
  return galleryStates.get(key);
};

function formatFields(fields) {
  if (!fields || typeof fields !== "object") return "";
  return Object.entries(fields).slice(0, 6).map(([k, v]) => `${k}=${v}`).join(", ");
}

function renderToolLog(listId, emptyId, items, emptyText, renderRow) {
  const list = $(listId);
  list.replaceChildren();
  showText(emptyId, items.length ? "" : emptyText);
  for (const item of items) {
    const li = document.createElement("li");
    renderRow(li, item);
    list.append(li);
  }
}

function renderTools(device, ready, changed) {
  const key = device.key;
  const errors = actionErrors.get(key) || {};
  const rt = getRuntime(key);
  const gatt = getGatt(key);
  const gallery = getGallery(key);
  if (changed) {
    $("runtime-route-select").value = rt.route;
    $("runtime-mock-select").value = rt.mock;
    $("gatt-char").value = gatt.char;
    $("gatt-value").value = gatt.value;
    $("gallery-asset").value = gallery.asset;
  }

  const rSnap = currentRuntimeSnapshot(device);
  const loginStatus = rSnap?.login?.status;
  const loginAlias = rSnap?.login?.alias;
  text("runtime-login", formatRuntimeLogin(rSnap?.login));
  text("runtime-route", formatRuntimeRoute(rSnap?.route));
  text("runtime-storage", rSnap?.storage?.profileResult == null ? "—" : String(rSnap.storage.profileResult));
  renderRuntimeStorage($("runtime-storage-fields"), rSnap?.storage, "profileResult");
  const net = rSnap?.network?.profile;
  text("runtime-network", net
    ? `命中 ${net.hits ?? 0} · 未命中 ${net.misses ?? 0}${net.outcome ? ` · ${net.outcome}` : ""}`
    : "—");
  const isLoggedIn = loginStatus === "signed-in";
  text("runtime-login-a", isLoggedIn && loginAlias === "demo-b" ? "切到 demo-a" : "登录 demo-a");
  text("runtime-login-b", isLoggedIn && loginAlias === "demo-a" ? "切到 demo-b" : "登录 demo-b");
  for (const id of [
    "runtime-inspect", "runtime-reset", "runtime-login-a", "runtime-login-b",
    "runtime-expire", "runtime-logout", "runtime-route-select", "runtime-route-go",
    "runtime-mock-select", "runtime-mock-apply", "runtime-fetch-profile"
  ]) $(id).disabled = !ready;
  showText("runtime-error", errors.runtime || "");
  renderToolLog("runtime-logs", "runtime-logs-empty", (rSnap?.logs || []).slice(-30), "暂无结构化日志。", (li, log) => {
    const meta = document.createElement("span");
    meta.className = "tool-log-meta";
    meta.textContent = `#${log.sequence ?? "?"} [${log.level || "info"}]`;
    const body = document.createElement("span");
    const extra = formatFields(log.fields);
    body.textContent = extra ? `${log.event || ""} · ${extra}` : String(log.event || "");
    li.append(meta, body);
  });

  const gSnap = gatt.snapshot;
  const gState = gSnap?.state || "";
  text("gatt-state", gState ? (gattStateLabels[gState] || gState) : "—");
  const formatChar = info => info ? `${info.value ?? "—"}${info.subscribed ? " · 已订阅" : ""}` : "—";
  text("gatt-char-2a37", formatChar(gSnap?.characteristics?.["2A37"]));
  text("gatt-char-fff1", formatChar(gSnap?.characteristics?.FFF1));
  $("gatt-inspect").disabled = !ready;
  $("gatt-reset").disabled = !ready;
  $("gatt-advertise").disabled = !ready || (gState !== "" && gState !== "idle");
  $("gatt-scan").disabled = !ready || (gState !== "" && gState !== "advertising");
  $("gatt-connect").disabled = !ready || (gState !== "" && gState !== "scanned");
  $("gatt-disconnect").disabled = !ready || gState !== "connected";
  const selectedChar = $("gatt-char").value;
  const charInfo = gSnap?.characteristics?.[selectedChar];
  const connected = gState === "connected";
  const writable = charInfo ? Array.isArray(charInfo.properties) && charInfo.properties.includes("write") : selectedChar === "FFF1";
  $("gatt-char").disabled = !ready;
  $("gatt-value").disabled = !ready || !connected || !writable;
  $("gatt-read").disabled = !ready || !connected;
  $("gatt-write").disabled = !ready || !connected || !writable;
  $("gatt-subscribe").disabled = !ready || !connected;
  $("gatt-notify").disabled = !ready || !connected || !charInfo?.subscribed;
  showText("gatt-error", errors.gatt || "");
  renderToolLog("gatt-events", "gatt-events-empty", (gSnap?.events || []).slice(-32), "暂无 GATT 事件。", (li, ev) => {
    const meta = document.createElement("span");
    meta.className = "tool-log-meta";
    meta.textContent = `#${ev.seq ?? "?"}`;
    const parts = [ev.action, ev.state, ev.characteristic, ev.value !== undefined && ev.value !== null ? `值 ${ev.value}` : ""].filter(Boolean);
    const body = document.createElement("span");
    body.textContent = parts.join(" · ");
    li.append(meta, body);
  });

  $("gallery-sample").disabled = !ready;
  $("gallery-movie").disabled = !ready;
  $("gallery-asset").disabled = !ready;
  $("gallery-import").disabled = !ready || !gallery.asset.trim();
  text("gallery-status", gallery.status || "");
  showText("gallery-error", errors.gallery || "");
}

function pencilRange(lab) {
  if (!(lab?.strokeCount > 0)) return "";
  const { forceMinPermille, forceMaxPermille, altitudeMinMrad, altitudeMaxMrad } = lab;
  if (![forceMinPermille, forceMaxPermille, altitudeMinMrad, altitudeMaxMrad].every(Number.isInteger) ||
      forceMinPermille < 0 || forceMinPermille > forceMaxPermille || forceMaxPermille > 1000 ||
      altitudeMinMrad < 0 || altitudeMinMrad > altitudeMaxMrad || altitudeMaxMrad > 1571) return "";
  const degrees = mrad => Math.round(mrad * 180 / (Math.PI * 1000));
  return `最近一笔 · 压力 ${forceMinPermille / 10}–${forceMaxPermille / 10}% · 倾角 ${degrees(altitudeMinMrad)}–${degrees(altitudeMaxMrad)}°`;
}

let padPairing = null;
let padPending = false;
let padTimer;

function privateIPv4(value) {
  if (!/^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$/.test(value)) return false;
  const octets = value.split(".").map(Number);
  const [first, second] = octets;
  return octets.every(octet => octet <= 255) &&
    (first === 10 || first === 172 && second >= 16 && second <= 31 || first === 192 && second === 168);
}

function padLink(value, bind) {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value);
    if (url.protocol === "http:" && url.hostname === bind &&
        !url.username && !url.password && url.pathname === "/" && !url.search &&
        /^#token=[A-Za-z0-9_-]{20,128}$/.test(url.hash)) return url.href;
  } catch {}
  return "";
}

function clearPadSecret() {
  if (padPairing) {
    padPairing.url = "";
    padPairing.manual = false;
  }
  $("pad-qr").removeAttribute("src");
  $("pad-qr").hidden = true;
  $("pad-link").value = "";
  $("pad-manual").hidden = true;
  $("pad-copy").hidden = true;
}

function closePad() {
  clearTimeout(padTimer);
  clearPadSecret();
  padPairing = null;
  $("pad-dialog").close();
}

function renderPad() {
  clearTimeout(padTimer);
  const pairing = padPairing;
  if (!pairing) return;
  const remaining = Math.ceil((pairing.deadline - Date.now()) / 1000);
  if (pairing.active && remaining <= 0) {
    clearPadSecret();
    pairing.active = false;
    pairing.status = "配对已过期。";
  }
  const active = pairing.active;
  $("pad-pairing").hidden = !active;
  $("pad-form").hidden = active !== false;
  $("pad-retry").hidden = active !== null || padPending;
  $("pad-start").disabled = padPending;
  $("pad-stop").disabled = padPending;
  $("pad-copy").hidden = !pairing.url;
  $("pad-manual").hidden = !pairing.manual;
  $("pad-lan").disabled = padPending;
  $("pad-ip").disabled = padPending || !$("pad-lan").checked;
  showText("pad-status", pairing.status);
  showText("pad-error", pairing.error);
  if (active) {
    let guide = "配对仍有效。请使用原链接，或撤销配对后生成新链接。";
    if (pairing.url) {
      if (pairing.lan) {
        guide = $("pad-qr").hidden ? "在同一网络中的 iPad 上用 Safari 打开链接，再用 Apple Pencil 书写。" :
          "在同一网络中用 iPad 扫码或在 Safari 中打开链接，再用 Apple Pencil 书写。";
      } else {
        guide = "复制链接，在这台 Mac 的浏览器中打开配对页进行测试。";
      }
    }
    text("pad-guide", guide);
    text("pad-time", `配对剩余 ${elapsed(remaining)} · 关闭窗口后仍有效`);
    padTimer = setTimeout(renderPad, 1000);
  }
}

const padErrors = {
  status: "无法检查配对状态。请确认 Studio 已连接本地服务，再重试。",
  start: "无法生成配对链接。请确认会话仍在运行。如使用局域网，请检查 Mac 的 IPv4 地址是否属于当前网络，再重试检查。",
  stop: "无法确认配对已撤销。请检查本地服务连接，再重试撤销。"
};

async function padCommand(action, options) {
  const pairing = padPairing;
  if (!pairing || padPending) return;
  padPending = true;
  pairing.error = "";
  pairing.status = { status: "正在检查配对状态…", start: "正在生成配对链接…", stop: "正在撤销配对…" }[action];
  if (action === "stop") clearPadSecret();
  renderPad();
  try {
    const result = await api("pad", { action, sessionId: pairing.sessionId, ...options });
    if (pairing !== padPairing) return;
    if (result.exitCode !== 0 || typeof result.active !== "boolean" ||
        !Number.isInteger(result.remainingSeconds) || result.remainingSeconds < 0 ||
        result.remainingSeconds > 600 || action === "start" && !result.active ||
        action === "stop" && result.active) throw new Error();
    pairing.active = result.active;
    pairing.deadline = Date.now() + result.remainingSeconds * 1000;
    pairing.status = action === "stop" ? "配对已撤销。" : "";
    if (action === "start" && result.remainingSeconds > 0) {
      pairing.url = padLink(result.url, options.bind);
      pairing.lan = options.allowLan;
      if (!pairing.url) pairing.error = "配对链接无法显示。请撤销配对后重试。";
      if (pairing.url && typeof result.qr === "string" &&
          /^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}$/.test(result.qr)) {
        $("pad-qr").src = result.qr;
        $("pad-qr").hidden = false;
      }
    }
  } catch {
    if (pairing !== padPairing) return;
    if (action !== "stop" || !pairing.active) pairing.active = null;
    pairing.status = "";
    pairing.error = padErrors[action];
  } finally {
    padPending = false;
    renderPad();
    renderInspector();
  }
}

function setPadLAN() {
  const lan = $("pad-lan").checked;
  $("pad-lan-fields").hidden = !lan;
  $("pad-ip").required = lan;
  $("pad-ip").setCustomValidity("");
  text("pad-mode", lan ? "局域网 · 配对链接可在同一受信任网络中的 iPad 上打开。" : "仅本机（127.0.0.1） · 可在这台 Mac 上测试。");
  renderPad();
}

function openPad() {
  const device = chosen();
  if (padPairing || padPending || !online || !live(device) || !sessionId.test(device.session.id) ||
      !getPencil(device.key).receipt?.canvasFound) return;
  padPairing = { sessionId: device.session.id, active: null };
  $("pad-lan").checked = false;
  $("pad-ip").value = "";
  setPadLAN();
  $("pad-dialog").showModal();
  padCommand("status");
}

function startPad(event) {
  event.preventDefault();
  if (padPairing?.active !== false || padPending) return;
  const allowLan = $("pad-lan").checked;
  const ip = $("pad-ip");
  const bind = allowLan ? ip.value.trim() : "127.0.0.1";
  if (allowLan && !privateIPv4(bind)) {
    ip.setCustomValidity("请输入 Mac 当前网络的私有 IPv4 地址，例如 192.168.1.20。");
    ip.reportValidity();
    return;
  }
  padCommand("start", { bind, allowLan });
}

async function copyPad() {
  const pairing = padPairing;
  renderPad();
  if (!pairing?.url) return;
  try {
    await navigator.clipboard.writeText(pairing.url);
    if (pairing === padPairing && pairing.url) {
      pairing.status = "已复制配对链接。";
      renderPad();
    }
  } catch {
    if (pairing !== padPairing || !pairing.url) return;
    pairing.manual = true;
    $("pad-link").value = pairing.url;
    renderPad();
    $("pad-link").focus();
    $("pad-link").select();
  }
}

function confirmAction(title, message, label) {
  const dialog = $("confirm-dialog");
  text("confirm-title", title);
  text("confirm-copy", message);
  text("confirm-action", label);
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise(resolve => dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true }));
}

async function runCommand(device, name, channel, execute) {
  if (commands.has(device.key)) return;
  commands.set(device.key, name);
  const errors = actionErrors.get(device.key) || {};
  errors[channel] = "";
  actionErrors.set(device.key, errors);
  sessionRevision++;
  render();
  try {
    const response = await execute();
    if (response?.session) {
      if (name === "start") {
        const duplicate = devices.find(d => d !== device && d.link === response.session.id && d.imported);
        if (duplicate) devices = devices.filter(d => d !== duplicate);
      }
      adoptSession(device, response.session);
    }
    return response;
  } catch (error) {
    errors[channel] = error.message;
    if (channel === "target") say(error.message);
  } finally {
    commands.delete(device.key);
    sessionRevision++;
    render();
    previewTick();
    save();
    poll();
  }
}

async function sessionAction() {
  const device = chosen();
  if (!device || inventory.accepts(device) || !online || commands.has(device.key)) return;
  if (isBusy(device)) {
    await runCommand(device, "stop", "session", () => api("stop", { sessionId: device.session.id }));
    return;
  }
  if (!device.demo) {
    const label = device.scheme ? `（${device.scheme}）` : "";
    const accepted = await confirmAction("构建当前项目", `TouchRig 将构建此工作区中的应用${label}，包括项目配置的构建脚本。`, "构建并启动");
    if (!accepted) return;
  }
  const name = device.name.replace(/[^\p{L}\p{N} ._()-]/gu, " ").replace(/ +/g, " ").trim() || modelName(device.model);
  const args = { requestId: device.startId ?? freshId(), name, model: device.model, demo: device.demo,
    allowPreview: true, camera: "off", microphone: "off" };
  if (!device.demo && device.path) args.path = device.path;
  if (!device.demo && device.scheme) args.scheme = device.scheme;
  device.startId = args.requestId;
  const response = await runCommand(device, "start", "session", () => api("start", args));
  if (response) device.startId = null;
}

async function applySource(stop) {
  const device = chosen();
  if (!live(device) || !online || commands.has(device.key)) return;
  if (!stop && sourceFields.some(field => !$(field).reportValidity())) return;
  const { camera, microphone, duration, fps, seed, tone } = draft(device);
  const args = { sessionId: device.session.id, requestId: freshId(),
    camera: stop ? "off" : camera, microphone: stop ? "off" : microphone,
    duration: Number(duration), fps: Number(fps), seed: Number(seed), tone: Number(tone) };
  const inputs = [args.camera === "device" && "相机", args.microphone === "device" && "麦克风"].filter(Boolean);
  if (inputs.length) {
    const consent = await confirmAction(`启用 Mac ${inputs.join("和")}`, `实时输入将传入此会话，持续 ${args.duration} 秒。可随时停止输入。`, "启用实时输入");
    if (!consent) return;
    args.allowDevice = true;
  }
  if (stop) Object.assign(args, { duration: 60, fps: 8, seed: 1, tone: 440 });
  const response = await runCommand(device, "source", "media", () => api("source", args));
  if (stop && response) {
    Object.assign(draft(device), { camera: "off", microphone: "off" });
    if (chosen() === device) {
      $("camera").value = "off";
      $("microphone").value = "off";
    }
  }
}

async function checkPermissions() {
  if (!online || permissionBusy) return;
  permissionBusy = true;
  renderInspector();
  text("permission-status", "正在检查…");
  try {
    const response = await api("devices", {});
    const labels = { authorized: "已授权", denied: "已拒绝", restricted: "受限制", notDetermined: "尚未授权" };
    const permission = entry => labels[entry?.authorization] || (entry?.available ? "可用" : "不可用");
    text("permission-status", `相机 ${permission(response.camera)} · 麦克风 ${permission(response.microphone)}`);
  } catch (error) {
    text("permission-status", error.message);
  } finally {
    permissionBusy = false;
    renderInspector();
  }
}

async function snapshot() {
  const device = chosen();
  if (!live(device)) return;
  const sid = device.session.id;
  const response = await runCommand(device, "snapshot", "target", () => api("snapshot", { sessionId: sid }));
  if (!response || device.session?.id !== sid) return;
  const visible = [...new Set(response.receipt.visible || [])];
  targetLists.set(device.key, { visible, message: visible.length ? `${visible.length} 个可见目标` : "当前没有可点按的目标。" });
  renderInspector();
}

const uiCheckReasons = {
  hittable: "控件中心可接收点击。", intercepted: "控件中心被其他视图遮挡。",
  control_disabled: "控件或其父控件已禁用。", interaction_disabled: "视图层级已关闭交互。",
  outside_hit_region: "控件中心在可点击区域外。", target_not_visible: "目标未在前台显示。",
  target_not_found: "目标已不在前台，请重新读取。", ambiguous_target: "多个控件使用相同标识。",
  overlapping_windows: "多个同层窗口重叠，无法确定顺序。", clipped_bounds: "父容器裁剪了文字区域。",
  text_fits: "单行文字可以完整显示。", text_overflows: "单行文字宽度超出可用区域。",
  font_adjustment: "内容需要缩放或紧缩，需查看实际显示效果。", unsupported_layout: "无法测量此布局。"
};
async function checkTarget(check) {
  const device = chosen();
  const target = $("targets").value;
  const list = targetLists.get(device?.key);
  if (!target || !list || !live(device)) return;
  list.check = null;
  const sid = device.session.id;
  const response = await runCommand(device, "snapshot", "target", () => api("snapshot", { sessionId: sid, check, target }));
  const data = response?.receipt?.check;
  if (!data || device.session?.id !== sid || targetLists.get(device.key) !== list) return;
  const label = { passed: "通过", failed: "未通过", indeterminate: "无法判定" }[data.status] || "无法判定";
  const reason = uiCheckReasons[data.reason] || (check === "hittable" ?
    "请选择带标识的 UIKit 控件。" : "请选择标准的单行 UILabel。");
  const measure = Number.isFinite(data.requiredWidth) && Number.isFinite(data.availableWidth)
    ? "需要 " + Number(data.requiredWidth.toFixed(1)) + " pt，可用 " + Number(data.availableWidth.toFixed(1)) + " pt。" : "";
  list.check = { target, status: data.status, message: label + " · " + reason + measure };
  renderInspector();
  if (chosen() === device && !$("check-result").hidden) {
    $("check-result").scrollIntoView({ block: "nearest" });
  }
}

async function tapTarget() {
  const device = chosen();
  const target = $("targets").value;
  if (!target || !live(device)) return;
  const list = targetLists.get(device.key);
  if (list) list.check = null;
  const response = await runCommand(device, "tap", "target", () => api("tap", {
    sessionId: device.session.id, requestId: freshId(), target
  }));
  if (!response?.receipt?.activated) return;
  say(`已点按 ${target}`);
  if (mode === "pencil") readPencil(device);
}

async function runtimeCommand(operation, params = {}) {
  const device = chosen();
  if (!online || !live(device) || commands.has(device.key)) return;
  const sid = device.session.id;
  const instance = device.session.runtimeStream?.processInstance;
  const response = await runCommand(device, "runtime", "runtime", () => api("runtime", {
    sessionId: sid, requestId: freshId(), operation, params
  }));
  if (response?.snapshot && device.session?.id === sid && device.session.runtimeStream?.processInstance === instance) {
    const rt = getRuntime(device.key);
    rt.snapshot = response.snapshot;
    rt.snapshotInstance = instance;
    rt.manualVersion++;
    renderInspector();
  }
}

function runtimeLogin(alias) {
  const device = chosen();
  if (!device) return;
  const snap = currentRuntimeSnapshot(device);
  const status = snap?.login?.status;
  const current = snap?.login?.alias;
  const loggedIn = status === "signed-in";
  const name = loggedIn && current && current !== alias ? "switch-account" : "login";
  runtimeCommand("perform", { name, args: { alias } });
}

async function gattCommand(operation, params = {}) {
  const device = chosen();
  if (!online || !live(device) || commands.has(device.key)) return;
  const sid = device.session.id;
  const response = await runCommand(device, "gatt", "gatt", () => api("gatt", {
    sessionId: sid, requestId: freshId(), operation, params
  }));
  if (response?.snapshot && device.session?.id === sid) {
    getGatt(device.key).snapshot = response.snapshot;
    renderInspector();
  }
}

function gattCharAction(operation, withValue = false) {
  const characteristic = $("gatt-char").value;
  if (withValue) {
    const input = $("gatt-value");
    if (!input.reportValidity()) return;
    const value = Number(input.value);
    if (!Number.isInteger(value) || value < 0 || value > 255) return;
    gattCommand(operation, { characteristic, value });
    return;
  }
  gattCommand(operation, { characteristic });
}

async function galleryImport(asset) {
  const device = chosen();
  if (!online || !live(device) || commands.has(device.key)) return;
  const target = asset.trim();
  if (!target) return;
  if (target !== "@sample" && target !== "@movie") {
    const input = $("gallery-asset");
    if (target.startsWith("/") || /[\\:]/.test(target) || target.split("/").includes("..")) {
      input.setCustomValidity("请输入项目内的相对路径，例如 apploop/media/photo.jpg。");
      input.reportValidity();
      return;
    }
  }
  const sid = device.session.id;
  const response = await runCommand(device, "gallery", "gallery", () => api("gallery", {
    sessionId: sid, requestId: freshId(), asset: target
  }, 180000));
  if (response && device.session?.id === sid) {
    const label = target === "@sample" ? "示例图片" : target === "@movie" ? "示例视频" : target;
    getGallery(device.key).status = `已导入：${label}`;
    say(`已导入相册素材：${label}`);
    renderInspector();
  }
}

function renderTimeline() {
  const device = chosen();
  const attached = inventory.accepts(device);
  const s = attached ? null : device?.session;
  const stream = s?.runtimeStream;
  const android = attached ? inventory.evidenceTarget(device) : null;
  const target = android || (s && sessionId.test(s.id) && {
    key: JSON.stringify([device.key, s.id, stream?.processInstance]),
    action: "timeline", args: {sessionId: s.id}
  });
  const open = !$("timeline-body").hidden;
  evidence.sync({target: target || null, stream: android?.stream || stream, session: s,
    open, online: online && !document.hidden, legacy: !attached, active: !!android || isBusy(device)});
  if (!open) return;
  text("timeline-device", android?.args.package ? `${device.name} · ${android.args.package}` : device?.name ?? "");
  if (!evidence.showingLegacy()) return;
  const state = eventLists.get(s?.id);
  showText("timeline-empty", !s ? "启动会话后将显示事件。" : state?.error ||
    (state?.events.length ? "" : state?.loaded ? "暂无事件。" : "正在读取会话事件…"));
  if (timelineView?.session === s?.id && timelineView?.events === state?.events) return;
  timelineView = { session: s?.id, events: state?.events };
  const list = $("events");
  const scroll = list.scrollTop;
  const atEnd = scroll + list.clientHeight >= list.scrollHeight - 12;
  list.replaceChildren();
  for (const event of state?.events ?? []) {
    const row = document.createElement("li");
    const seq = document.createElement("span");
    seq.className = "event-seq";
    seq.textContent = `#${event.seq}`;
    const time = document.createElement("time");
    time.textContent = `+${elapsed(event.ts - s.createdAt)}`;
    const message = document.createElement("span");
    message.textContent = event.message;
    row.append(seq, time, message);
    list.append(row);
  }
  list.scrollTop = atEnd ? list.scrollHeight : scroll;
}

function shouldLoadEvents() {
  const device = chosen();
  const s = device?.session;
  return !!s && (!$("timeline-body").hidden && evidence.showingLegacy() ||
    !isBusy(device) && !eventLists.get(s.id)?.terminal);
}

async function loadEvents() {
  const selectedDevice = chosen();
  const id = selectedDevice?.session?.id;
  const terminal = !isBusy(selectedDevice);
  if (!online || !id) return;
  if (!eventLists.has(id)) eventLists.set(id, { events: [], loaded: false, pending: false, error: "" });
  const state = eventLists.get(id);
  if (state.pending) return;
  state.pending = true;
  try {
    const result = await api("events", { sessionId: id, after: state.events.at(-1)?.seq ?? 0 });
    if (result.events.length) state.events = [...state.events, ...result.events].slice(-200);
    state.loaded = true;
    if (terminal && !result.events.length) state.terminal = true;
    state.error = "";
  } catch (error) {
    state.error = error.message;
  } finally {
    state.pending = false;
    renderTimeline();
    renderInspector();
  }
}

function pencilCanvas(device) {
  const entry = entries.get(device.key);
  if (!entry) return;
  const screen = entry.screen.getBoundingClientRect();
  if (!screen.width || !screen.height) return;
  if (!isBusy(device) && device.model === "ipad") {
    return { screen, left: 0, top: 0, width: 1, height: 1, local: true };
  }
  const rect = pencilRect(device);
  if (!online || !live(device) || !device.session.allowPreview || !rect || entry.img.hidden || !device.ratio) return;
  const imageWidth = Math.min(screen.width, screen.height * device.ratio);
  const imageHeight = Math.min(screen.height, screen.width / device.ratio);
  return {
    screen, left: ((screen.width - imageWidth) / 2 + rect.x * imageWidth) / screen.width,
    top: ((screen.height - imageHeight) / 2 + rect.y * imageHeight) / screen.height,
    width: rect.width * imageWidth / screen.width, height: rect.height * imageHeight / screen.height,
    local: false
  };
}

function sample(event, area, phase, started, limit = false, previous = 0) {
  const x = ((event.clientX - area.screen.left) / area.screen.width - area.left) / area.width;
  const y = ((event.clientY - area.screen.top) / area.screen.height - area.top) / area.height;
  if (!limit && (x < 0 || x > 1 || y < 0 || y > 1)) return;
  const isPen = event.pointerType === "pen";
  const mouse = event.pointerType === "mouse";
  const tiltX = Math.tan((event.tiltX ?? 0) * Math.PI / 180);
  const tiltY = Math.tan((event.tiltY ?? 0) * Math.PI / 180);
  const fallbackAzimuth = (Math.atan2(tiltY, tiltX) + Math.PI * 2) % (Math.PI * 2);
  const ended = phase === "up" || phase === "cancel" || phase.startsWith("hover");
  return {
    x: reduce(x, 0, 1), y: reduce(y, 0, 1),
    force: ended ? 0 : mouse ? virtualPencil.force : isPen ? reduce(event.pressure, 0, 1) : .52,
    altitude: mouse ? virtualPencil.altitude : isPen ? reduce(event.altitudeAngle ?? Math.atan2(1, Math.hypot(tiltX, tiltY)), 0, Math.PI / 2) : Math.PI / 2,
    azimuth: mouse ? virtualPencil.azimuth : isPen ? reduce(event.azimuthAngle ?? fallbackAzimuth, 0, Math.PI * 2) : 0,
    time: Math.max(previous, (event.timeStamp - started) / 1000, 0), phase
  };
}

function drawInk(device) {
  const entry = entries.get(device.key);
  const state = getPencil(device.key);
  const current = gesture?.kind === "draw" && gesture.device === device ? gesture.points : null;
  if (virtualPencil.showing(device)) {
    virtualPencil.paint(state, current);
    if (current) return;
  }
  if (!entry || (!entry.hasInk && !current && !state.overlays.length && !state.hover && !state.strokes.length)) return;
  entry.hasInk = paintInk(entry.ink, pencilCanvas(device), state, current, Math.min(devicePixelRatio * zoom, 3), .55);
}

const pencilBacklog = 16;
function pencilCommand(device, action, points) {
  const state = getPencil(device.key);
  if (!online || !live(device)) return;
  const hover = points?.[0]?.phase.startsWith("hover");
  if (state.pending && (hover || action === "status")) {
    if (hover) state.hoverNext = points[0];
    return;
  }
  if (state.queued.length >= pencilBacklog) {
    state.error = "画笔输入过快，请等候送达。";
    renderInspector();
    return;
  }
  const command = { action, points, hover };
  if (points?.at(-1)?.phase === "up" && device.session.allowPreview && previewState.get(device.session.id)?.url) {
    command.overlay = { points };
    state.overlays.push(command.overlay);
  }
  if (!hover) state.error = "";
  if (state.pending) {
    state.queued.push(command);
    drawInk(device);
    renderInspector();
  } else {
    deliverPencil(device, state, command);
  }
}

async function deliverPencil(device, state, command) {
  const { action, points, hover, overlay } = command;
  const id = device.session.id;
  const current = () => device.session?.id === id && pencils.get(device.key) === state && online && live(device) &&
    commands.get(device.key) !== "stop";
  state.pending = true;
  renderInspector();
  sessionRevision++;
  try {
    const args = { sessionId: id, requestId: freshId(), action };
    if (points) args.points = points;
    const result = await api("pencil", args);
    if (current()) {
      state.receipt = result.receipt;
      state.checked = true;
      if (overlay) overlay.until = Date.now();
      if (action !== "status" && !hover) refreshAfterInput(device);
    }
  } catch (error) {
    state.error = error.message;
    // Undo must never apply to an older stroke if the preceding write failed.
    state.overlays = state.overlays.filter(item => item.until);
    if (state.queued.length) state.error += " 后续排队操作已取消。";
    state.queued = [];
  } finally {
    sessionRevision++;
    state.pending = false;
    if (!current()) {
      state.queued = [];
      state.overlays = [];
      state.hoverNext = null;
    }
    drawInk(device);
    renderInspector();
    // Strokes, undo and clear are ordered. Only the latest hover matters.
    if (state.queued.length) {
      deliverPencil(device, state, state.queued.shift());
    } else if (state.hoverNext) {
      const next = state.hoverNext;
      state.hoverNext = null;
      if (next.phase === "hoverEnd" || (state.hover && !gesture && device.key === selected &&
          (mode === "pencil" || virtualPencil.showing(device)))) {
        pencilCommand(device, "stroke", [next]);
      }
    }
  }
}

function readPencil(device) {
  if (live(device)) pencilCommand(device, "status");
}

function pencilAction(action) {
  const device = chosen();
  if (!device) return;
  const state = getPencil(device.key);
  const points = action === "test" ? Array.from({ length: 28 }, (_, index) => {
    const t = index / 27;
    return { x: .16 + .68 * t, y: .5 - .16 * Math.sin(t * Math.PI * 2), force: index === 27 ? 0 : .25 + t * .6,
      altitude: 1.2, azimuth: .7, time: t * .46, phase: index === 0 ? "down" : index === 27 ? "up" : "move" };
  }) : null;
  if (!isBusy(device) && device.model === "ipad") {
    if (action === "clear") state.strokes = [];
    if (action === "undo") state.strokes.pop();
    if (points) {
      state.strokes.push(points);
      if (state.strokes.length > 100) state.strokes.shift();
    }
    render();
  } else if (state.receipt?.canvasFound) {
    pencilCommand(device, points ? "stroke" : action, points);
  }
}

function hoverPencil(device, area, event) {
  if (!device || !["mouse", "pen"].includes(event.pointerType) || event.buttons || gesture) return;
  const point = area && sample(event, area, "hover", event.timeStamp);
  if (!point) { endHover(device); return; }
  const state = getPencil(device.key);
  state.hover = point;
  if (!virtualPencil.showing(device)) drawInk(device);
  if (area.local || state.hoverTimer) return;
  const flush = () => {
    state.hoverTimer = null;
    if (state !== pencils.get(device.key) || !state.hover || !live(device) || !device.session.allowPreview) return;
    state.lastHover = performance.now();
    pencilCommand(device, "stroke", [state.hover]);
  };
  const delay = state.lastHover ? 155 - (performance.now() - state.lastHover) : 0;
  if (delay <= 0) flush();
  else state.hoverTimer = setTimeout(flush, delay);
}

function clearHover(state) {
  clearTimeout(state.hoverTimer);
  state.hoverTimer = null;
  state.hover = state.hoverNext = null;
}

function endHover(device) {
  if (!device) return;
  const state = getPencil(device.key);
  if (!state.hover) return;
  const point = { ...state.hover, phase: "hoverEnd" };
  clearHover(state);
  drawInk(device);
  if (live(device)) pencilCommand(device, "stroke", [point]);
}

function setMode(next) {
  if (next === "pencil" && !review.pencilMode()) return;
  if (mode !== next) endHover(chosen());
  mode = next;
  viewport.classList.toggle("mode-hand", mode === "hand");
  viewport.classList.toggle("mode-pencil", mode === "pencil");
  for (const button of document.querySelectorAll("[data-mode]")) {
    const active = mode === button.dataset.mode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
  renderInspector();
  if (mode === "pencil" && chosen()) readPencil(chosen());
}

function beginStroke(device, event, area, sheet) {
  const state = getPencil(device.key);
  if (state.queued.length >= pencilBacklog) {
    state.error = "画笔输入过快，请等候送达。";
    renderInspector();
    return false;
  }
  const down = sample(event, area, "down", event.timeStamp);
  if (!down) return false;
  clearHover(state);
  gesture = { kind: "draw", id: event.pointerId, device, state, area, sheet, session: device.session?.id,
    startTime: event.timeStamp, points: [down] };
  drawInk(device);
  return true;
}

function strokeMatches(stroke, area) {
  const { device, state, session, area: initial } = stroke;
  if (!area || device !== chosen() || device.session?.id !== session || pencils.get(device.key) !== state ||
      initial.local !== area.local || initial.mapping !== area.mapping ||
      (!area.local && (!live(device) || !device.session.allowPreview || !online))) return false;
  return ["width", "height", "left", "top"].every(key =>
    Math.abs(initial.screen[key] - area.screen[key]) < .5 && Math.abs(initial[key] - area[key]) < .00001);
}

function moveStroke(event) {
  const { area, startTime, points, device } = gesture;
  const samples = event.getCoalescedEvents?.();
  for (const input of samples?.length ? samples : [event]) {
    if (points.length >= 2047) {
      // Preserve the initial sample and reserve space for up or cancel.
      const kept = points.filter((_, index) => index === 0 || index % 2 === 1);
      points.splice(0, points.length, ...kept);
    }
    points.push(sample(input, area, "move", startTime, true, points.at(-1).time));
  }
  drawInk(device);
}

function releaseStroke(stroke, event, cancelled) {
  const { area, device, points, startTime, state } = stroke;
  const current = stroke.sheet ? virtualPencil.area() : pencilCanvas(device);
  if (!strokeMatches(stroke, current)) {
    drawInk(device);
    return;
  }
  const last = points.at(-1);
  const point = event ? sample(event, area, cancelled ? "cancel" : "up", startTime, true, last.time)
    : { ...last, force: 0, phase: "cancel" };
  points.push(point);
  if (area.local) {
    if (!cancelled) {
      state.strokes.push(points);
      if (state.strokes.length > 100) state.strokes.shift();
    }
    renderDevice(device);
    renderInspector();
    return;
  }
  pencilCommand(device, "stroke", points);
  drawInk(device);
}

function interruptPencil() {
  if (gesture?.kind === "draw") {
    if (gesture.sheet) virtualPencil.finish(null, true);
    else {
      const stroke = gesture;
      gesture = null;
      pointers.delete(stroke.id);
      if (viewport.hasPointerCapture(stroke.id)) viewport.releasePointerCapture(stroke.id);
      releaseStroke(stroke, null, true);
    }
  }
  endHover(chosen());
}

function canvasPoint(event) {
  const area = viewport.getBoundingClientRect();
  return { x: event.clientX - area.left, y: event.clientY - area.top };
}
function pointerPair() {
  const [a, b] = [...pointers.values()];
  return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, distance: Math.max(1, Math.hypot(a.x - b.x, a.y - b.y)) };
}

function startPointer(event) {
  if (event.button !== 0 && event.button !== 1) return;
  if (event.target.closest(".floating, .timeline, .notice, .empty-canvas")) return;
  const point = canvasPoint(event);
  if (event.pointerType === "touch" && pointers.size >= 2) return;
  if (pointers.size && event.pointerType !== "touch") return;
  pointers.set(event.pointerId, point);
  viewport.setPointerCapture(event.pointerId);
  event.preventDefault();
  if (pointers.size === 2) {
    const prior = gesture;
    const pair = pointerPair();
    gesture = { kind: "pinch", ...pair, zoom, wx: (pair.x - tx) / zoom, wy: (pair.y - ty) / zoom };
    if (prior?.kind === "draw") releaseStroke(prior, null, true);
    if (prior?.kind === "mark") review.redraw();
    autoFrame = false;
    inspectorPreview = null;
    return;
  }

  const node = event.target.closest(".device");
  const device = node && devices.find(d => d.key === node.dataset.key);
  const canPan = !device || mode === "hand" || space || event.button === 1;
  if (canPan) {
    endHover(chosen());
    const deselect = !device && mode === "select" && !space && event.button === 0;
    gesture = { kind: "pan", id: event.pointerId, ...point, tx, ty, deselect };
    return;
  }
  node.focus({ preventScroll: true });
  selectDevice(device.key);
  if (mode === "select" && event.target.closest(".device-screen")) {
    const interaction = review.begin(device, event);
    if (interaction !== undefined) {
      gesture = interaction && { ...interaction, id: event.pointerId };
      return;
    }
  }
  if (mode === "pencil" && event.target.closest(".device-screen")) {
    const area = pencilCanvas(device);
    if (!area) {
      if (live(device)) {
        readPencil(device);
        say(device.session.allowPreview ? "请等待实时画面，并在应用中打开 PencilKit 画布。" : "此会话未授权屏幕预览。");
      }
      return;
    }
    beginStroke(device, event, area, false);
    return;
  }
  gesture = { kind: "device", id: event.pointerId, device, ...point, fromX: device.x, fromY: device.y };
}

function movePointer(event) {
  if (!pointers.has(event.pointerId)) {
    if (mode !== "pencil" || space || gesture) return;
    const device = chosen();
    if (device) hoverPencil(device, pencilCanvas(device), event);
    return;
  }

  const point = canvasPoint(event);
  pointers.set(event.pointerId, point);
  if (!gesture) return;
  if (gesture.kind === "pinch" && pointers.size === 2) {
    const pair = pointerPair();
    if (!gesture.distance) return;
    zoom = reduce(gesture.zoom * pair.distance / gesture.distance, .12, 4);
    tx = pair.x - gesture.wx * zoom;
    ty = pair.y - gesture.wy * zoom;
    renderView();
    return;
  }
  if (gesture.id !== event.pointerId) return;
  if (gesture.kind === "draw") {
    moveStroke(event);
    return;
  }
  if (gesture.kind === "input" || gesture.kind === "mark") {
    review.move(gesture, event);
    return;
  }

  const dx = point.x - gesture.x, dy = point.y - gesture.y;
  if (!gesture.moved && Math.hypot(dx, dy) < (event.pointerType === "touch" ? 7 : 3)) return;
  gesture.moved = true;
  autoFrame = false;
  inspectorPreview = null;
  viewport.classList.add("dragging");
  if (gesture.kind === "pan") {
    tx = gesture.tx + dx;
    ty = gesture.ty + dy;
    renderView();
  } else {
    gesture.device.manual = true;
    gesture.device.template = false;
    gesture.device.x = gesture.fromX + dx / zoom;
    gesture.device.y = gesture.fromY + dy / zoom;
    renderDevice(gesture.device);
    renderOverview();
  }
}

function endPointer(event) {
  if (!pointers.has(event.pointerId)) return;
  pointers.delete(event.pointerId);
  const previous = gesture;
  if (!previous) return;
  if (previous.kind === "pinch") {
    const [remaining] = pointers.entries();
    gesture = remaining ? { kind: "pan", id: remaining[0], ...remaining[1], tx, ty, moved: true } : null;
    save();
    return;
  }
  if (previous.id !== event.pointerId) return;
  gesture = null;
  viewport.classList.remove("dragging");
  if (previous.kind === "draw") {
    const cancelled = event.type !== "pointerup";
    releaseStroke(previous, cancelled ? null : event, cancelled);
  }
  if (previous.kind === "input" || previous.kind === "mark") review.finish(previous, event);
  if (previous.kind === "device") {
    if (previous.moved) save();
    else if (event.type === "pointerup" && narrow.matches) setInspector(true, previous.device);
  }
  if (previous.kind === "pan") {
    if (previous.moved) save();
    else if (previous.deselect && event.type === "pointerup") selectDevice(undefined);
  }
  previewTick();
}

const narrow = matchMedia("(max-width: 590px)");

function setInspector(open, focus = chosen()) {
  inspectorPreview = open && narrow.matches ? focus?.key : null;
  $("shell").classList.toggle("collapsed", !open);
  $("inspector-toggle").setAttribute("aria-expanded", String(open));
  if (!open && $("inspector").contains(document.activeElement)) $("inspector-toggle").focus();
  renderInspector();
  renderTimeline();
  requestAnimationFrame(() => {
    refreshView();
    previewTick();
  });
}

function toggleMenu(button, menu, open = menu.hidden) {
  menu.hidden = !open;
  button.setAttribute("aria-expanded", String(open));
}
function dismissMenus() {
  toggleMenu($("add"), $("add-menu"), false);
  toggleMenu($("options"), $("options-menu"), false);
}

function openConfig(device) {
  dismissMenus();
  editing = device?.key || null;
  text("config-heading", editing ? "编辑设备配置" : "添加项目设备");
  $("config-name").value = device?.name || projectInfo?.projectName || "项目应用";
  $("config-model").value = device?.model || "iphone";
  $("config-app").value = device?.demo ? "demo" : "project";
  $("config-path").value = device?.path || "";
  $("config-scheme").value = device?.scheme || "";
  $("config-project").hidden = $("config-app").value === "demo";
  $("configuration").showModal();
}

function addDevice(fields) {
  if (devices.length >= maxConfigurations) {
    say(`画布最多容纳 ${maxConfigurations} 台设备。`);
    return;
  }
  const device = { key: freshId(), ...fields };
  placeDevice(device);
  devices.push(device);
  selectDevice(device.key);
  if (!narrow.matches) autoFrame = false;
  setInspector(true, device);
  if (!narrow.matches) requestAnimationFrame(() => showDevice(device));
  save();
}

function saveConfig(event) {
  event.preventDefault();
  const name = $("config-name").value.trim();
  const demo = $("config-app").value === "demo";
  const model = $("config-model").value;
  const path = demo ? "" : $("config-path").value.trim();
  const scheme = demo ? "" : $("config-scheme").value.trim();
  if (!name) {
    say("请输入设备名称。");
    $("config-name").focus();
    return;
  }
  if (path && (!/\.(xcodeproj|xcworkspace)$/.test(path) || path.startsWith("/") || /[\\:]/.test(path) || path.split("/").includes(".."))) {
    $("config-path").setCustomValidity("请输入当前工作区中的 .xcodeproj 或 .xcworkspace 相对路径。");
    $("config-path").reportValidity();
    return;
  }
  if (scheme && !/^[A-Za-z0-9][A-Za-z0-9._ -]*$/.test(scheme)) {
    $("config-scheme").setCustomValidity("请输入有效的 Scheme。");
    $("config-scheme").reportValidity();
    return;
  }
  const fields = { name, demo, model, path, scheme };
  const device = devices.find(d => d.key === editing);
  $("configuration").close();
  if (!device) {
    addDevice(fields);
    return;
  }
  if (isBusy(device)) { say("请先停止会话。"); return; }
  const resized = device.model !== model;
  Object.assign(device, fields, { startId: null, imported: false, template: false });
  if (resized) {
    device.ratio = undefined;
    resizeDevice(device, null);
  }
  inspectorKey = null;
  render();
  if (autoFrame) fit();
  save();
}

function removeDevice() {
  const device = chosen();
  if (!device || isBusy(device) || commands.has(device.key)) return;
  dismissMenus();
  if (device.link) {
    hiddenSessions.add(device.link);
    eventLists.delete(device.link);
  }
  devices = devices.filter(d => d !== device);
  inventory.clear(device);
  pencils.delete(device.key);
  drafts.delete(device.key);
  targetLists.delete(device.key);
  runtimeStates.delete(device.key);
  gattStates.delete(device.key);
  galleryStates.delete(device.key);
  actionErrors.delete(device.key);
  selectDevice(devices.at(-1)?.key);
  if (autoFrame) fit();
}

function fitCanvas() {
  fit();
  save();
}

function wire() {
  const click = (id, execute) => $(id).addEventListener("click", execute);
  const openVirtualPencil = () => {
    if (!review.pencilMode()) return;
    renderInspector();
    previewTick();
    virtualPencil.open();
  };
  review.wire();
  reviewInbox.wire();
  click("connection", connect);
  click("lab-end", endMobileLab);
  const labDialog = $("lab-check-dialog");
  click("lab-check", () => { if (!$("lab-check").hidden && !labDialog.open) labDialog.showModal(); });
  click("lab-check-run", runLabChecks);
  click("lab-check-save", saveLabChecks);
  click("lab-check-close", () => { if (!labCheckRunning) labDialog.close(); });
  labDialog.addEventListener("cancel", event => { if (labCheckRunning) event.preventDefault(); });
  click("add", () => toggleMenu($("add"), $("add-menu")));
  click("empty-add", () => { toggleMenu($("add"), $("add-menu"), true); $("add").focus(); });
  inventory.wire(click);
  click("add-project", () => openConfig());
  click("options", () => toggleMenu($("options"), $("options-menu")));
  click("edit", () => openConfig(chosen()));
  click("remove", removeDevice);
  click("inspector-toggle", () => {
    collapsedByUser = true;
    setInspector($("shell").classList.contains("collapsed"));
    save();
  });
  click("close-inspector", () => {
    collapsedByUser = true;
    setInspector(false);
    save();
  });
  click("session-action", sessionAction);
  click("apply-source", () => applySource(false));
  click("stop-source", () => applySource(true));
  click("permissions", checkPermissions);
  click("pencil-mode", () => setMode(mode === "pencil" ? "select" : "pencil"));
  for (const id of ["mouse-pencil", "pencil-open"]) click(id, openVirtualPencil);
  for (const action of ["test", "clear", "undo"]) click(`pencil-${action}`, () => pencilAction(action));
  click("pad-open", openPad);
  click("pad-close", closePad);
  click("pad-copy", copyPad);
  click("pad-stop", () => padCommand("stop"));
  click("pad-refresh", () => padCommand("status"));
  $("pad-dialog").addEventListener("cancel", event => {
    event.preventDefault();
    closePad();
  });
  $("pad-form").addEventListener("submit", startPad);
  $("pad-lan").addEventListener("change", setPadLAN);
  $("pad-ip").addEventListener("input", () => $("pad-ip").setCustomValidity(""));
  $("pad-qr").addEventListener("error", () => {
    $("pad-qr").removeAttribute("src");
    $("pad-qr").hidden = true;
    renderPad();
  });
  click("snapshot", snapshot);
  click("tap", tapTarget);
  click("hit-check", () => checkTarget("hittable"));
  click("text-check", () => checkTarget("notTruncated"));
  click("runtime-inspect", () => runtimeCommand("inspect"));
  click("runtime-reset", () => runtimeCommand("reset"));
  click("runtime-login-a", () => runtimeLogin("demo-a"));
  click("runtime-login-b", () => runtimeLogin("demo-b"));
  click("runtime-expire", () => runtimeCommand("perform", { name: "expire" }));
  click("runtime-logout", () => runtimeCommand("perform", { name: "logout" }));
  click("runtime-route-go", () => runtimeCommand("perform", { name: "route", args: { route: $("runtime-route-select").value } }));
  click("runtime-mock-apply", () => runtimeCommand("mock", { endpoint: "profile", outcome: $("runtime-mock-select").value }));
  click("runtime-fetch-profile", () => runtimeCommand("perform", { name: "fetch-profile" }));
  $("runtime-route-select").addEventListener("change", () => { if (chosen()) getRuntime(chosen().key).route = $("runtime-route-select").value; });
  $("runtime-mock-select").addEventListener("change", () => { if (chosen()) getRuntime(chosen().key).mock = $("runtime-mock-select").value; });
  for (const op of ["inspect", "advertise", "scan", "connect", "disconnect", "reset"]) {
    click(`gatt-${op}`, () => gattCommand(op));
  }
  click("gatt-read", () => gattCharAction("read"));
  click("gatt-write", () => gattCharAction("write", true));
  click("gatt-subscribe", () => gattCharAction("subscribe"));
  click("gatt-notify", () => gattCharAction("notify"));
  $("gatt-char").addEventListener("change", () => {
    if (chosen()) getGatt(chosen().key).char = $("gatt-char").value;
    renderInspector();
  });
  $("gatt-value").addEventListener("input", () => { if (chosen()) getGatt(chosen().key).value = $("gatt-value").value; });
  click("gallery-sample", () => galleryImport("@sample"));
  click("gallery-movie", () => galleryImport("@movie"));
  click("gallery-import", () => galleryImport($("gallery-asset").value));
  $("gallery-asset").addEventListener("input", () => {
    $("gallery-asset").setCustomValidity("");
    if (chosen()) getGallery(chosen().key).asset = $("gallery-asset").value;
    renderInspector();
  });
  click("help", () => $("help-dialog").showModal());
  click("tool-fit", fitCanvas);
  click("zoom-fit", fitCanvas);
  click("zoom-reset", () => zoomAt(1));
  click("zoom-in", () => zoomAt(zoom * 1.2));
  click("zoom-out", () => zoomAt(zoom / 1.2));
  click("timeline-toggle", () => {
    const opening = $("timeline-body").hidden;
    $("timeline-body").hidden = !opening;
    $("timeline-toggle").setAttribute("aria-expanded", String(opening));
    save();
    if (inventory.accepts(chosen())) inventory.syncRuntime(chosen());
    renderTimeline();
    if (opening && shouldLoadEvents()) loadEvents();
  });

  for (const button of document.querySelectorAll("[data-mode]")) {
    button.addEventListener("click", () => setMode(button.dataset.mode));
  }
  for (const button of document.querySelectorAll("[data-model]")) {
    button.addEventListener("click", () => {
      const model = button.dataset.model;
      addDevice({ model, name: modelName(model), demo: true });
      dismissMenus();
    });
  }
  for (const button of document.querySelectorAll("[data-close]")) {
    button.addEventListener("click", () => $(button.dataset.close).close());
  }

  for (const id of ["config-path", "config-scheme"]) $(id).addEventListener("input", () => $(id).setCustomValidity(""));
  $("configuration").addEventListener("close", () => {
    $("config-path").setCustomValidity("");
    $("config-scheme").setCustomValidity("");
  });
  $("config-form").addEventListener("submit", saveConfig);
  $("config-app").addEventListener("change", () => {
    $("config-project").hidden = $("config-app").value === "demo";
    $("config-path").setCustomValidity("");
    $("config-scheme").setCustomValidity("");
  });
  $("targets").addEventListener("change", () => {
    const list = targetLists.get(chosen()?.key);
    if (list) list.check = null;
    renderInspector();
  });
  for (const field of sourceFields) {
    $(field).addEventListener("input", () => { if (chosen()) draft(chosen())[field] = $(field).value; });
  }

  for (const id of ["add-menu", "options-menu"]) {
    $(id).addEventListener("keydown", event => {
      const options = [...$(id).querySelectorAll("button:not(:disabled)")];
      const current = options.indexOf(document.activeElement);
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const index = current + (event.key === "ArrowDown" ? 1 : -1);
        options[(index + options.length) % options.length]?.focus();
      }
    });
    const button = id === "add-menu" ? $("add") : $("options");
    button.addEventListener("keydown", event => {
      if (!["ArrowDown", "ArrowUp"].includes(event.key)) return;
      event.preventDefault();
      toggleMenu(button, $(id), true);
      const items = [...$(id).querySelectorAll("button:not(:disabled)")];
      (event.key === "ArrowDown" ? items[0] : items.at(-1))?.focus();
    });
  }
  document.addEventListener("click", event => {
    if (!event.target.closest("#add, #add-menu")) toggleMenu($("add"), $("add-menu"), false);
    if (!event.target.closest("#options, #options-menu")) toggleMenu($("options"), $("options-menu"), false);
  });

  viewport.addEventListener("pointerdown", startPointer);
  viewport.addEventListener("pointermove", movePointer);
  viewport.addEventListener("pointerup", endPointer);
  viewport.addEventListener("pointercancel", endPointer);
  viewport.addEventListener("lostpointercapture", endPointer);
  viewport.addEventListener("pointerleave", () => { if (!gesture) endHover(chosen()); });
  viewport.addEventListener("wheel", event => {
    if (event.target.closest(".timeline-body")) return;
    event.preventDefault();
    if (!event.ctrlKey && !event.metaKey && !event.shiftKey && event.deltaY && mode === "pencil" && !space && chosen()) {
      const area = pencilCanvas(chosen());
      if (gesture?.kind === "draw" || (area && sample(event, area, "hover", event.timeStamp))) {
        virtualPencil.wheel(event);
        return;
      }
    }
    const factor = event.deltaMode === 1 ? 14 : event.deltaMode === 2 ? viewport.clientHeight : 1;
    if (event.ctrlKey || event.metaKey) {
      const point = canvasPoint(event);
      zoomAt(zoom * Math.exp(-event.deltaY * factor * .007), point.x, point.y);
    } else {
      inspectorPreview = null;
      const sideways = event.shiftKey && event.deltaX === 0;
      tx -= (sideways ? event.deltaY : event.deltaX) * factor;
      ty -= (sideways ? 0 : event.deltaY) * factor;
      autoFrame = false;
      renderView();
      save();
    }
  }, { passive: false });

  const overview = $("overview");
  let mapGesture;
  const moveMap = event => {
    const { left, top, scale, ox, oy, rect } = mapGesture;
    if (!rect.width || !rect.height || !(scale > 0)) return;
    const x = ((event.clientX - rect.left) * 132 / rect.width - ox) / scale + left;
    const y = ((event.clientY - rect.top) * 60 / rect.height - oy) / scale + top;
    tx = viewport.clientWidth / 2 - x * zoom;
    ty = viewport.clientHeight / 2 - y * zoom;
    autoFrame = false;
    renderView();
  };
  overview.addEventListener("pointerdown", event => {
    if (!overviewRect || event.button !== 0) return;
    mapGesture = { ...overviewRect, rect: $("overview-map").getBoundingClientRect() };
    overview.setPointerCapture(event.pointerId);
    moveMap(event);
  });
  overview.addEventListener("pointermove", event => { if (mapGesture) moveMap(event); });
  overview.addEventListener("lostpointercapture", () => { mapGesture = null; save(); });
  overview.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); fitCanvas(); }
  });

  document.addEventListener("keydown", event => {
    if (document.querySelector("dialog[open]")) return;
    if (event.key === "Escape") {
      if (gesture?.kind === "draw") { interruptPencil(); return; }
      if (!$("add-menu").hidden) { dismissMenus(); $("add").focus(); return; }
      if (!$("options-menu").hidden) { dismissMenus(); $("options").focus(); return; }
    }
    if (event.target.closest("button, input, select, textarea, summary") &&
      [" ", "Enter", "ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight"].includes(event.key)) return;
    if (event.target.closest("input, select, textarea, [contenteditable]")) return;
    if (event.altKey) return;
    if (event.ctrlKey || event.metaKey) {
      if (mode === "pencil" && event.key.toLowerCase() === "z") {
        event.preventDefault();
        if (!$("pencil-undo").disabled) pencilAction("undo");
      }
      return;
    }
    switch (event.key.toLowerCase()) {
      case " ": event.preventDefault(); space = true; viewport.classList.add("space-pan"); break;
      case "v": setMode("select"); break;
      case "h": setMode("hand"); break;
      case "p": if (event.shiftKey) openVirtualPencil(); else setMode("pencil"); break;
      case "f": fitCanvas(); break;
      case "0": zoomAt(1); break;
      case "?": $("help-dialog").showModal(); break;
    }
  });
  const releaseSpace = () => { space = false; viewport.classList.remove("space-pan"); };
  window.addEventListener("blur", () => {
    releaseSpace();
    interruptPencil();
    if (gesture?.kind !== "input" && gesture?.kind !== "mark") return;
    const {id} = gesture;
    gesture = null;
    pointers.delete(id);
    if (viewport.hasPointerCapture(id)) viewport.releasePointerCapture(id);
    review.redraw();
  });
  document.addEventListener("keyup", event => { if (event.key === " ") releaseSpace(); });
  narrow.addEventListener("change", () => {
    if (arrangeTemplates()) render();
    if (!collapsedByUser) setInspector(!narrow.matches);
    else refreshView();
  });
  new ResizeObserver(refreshView).observe(viewport);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) interruptPencil();
    renderInspector();
    renderTimeline();
    previewTick();
    if (document.hidden) flushLayout();
    else {
      renderPad();
      poll();
    }
  });
  window.addEventListener("pagehide", () => {
    if (padPairing) closePad();
    flushLayout();
    for (const state of previewState.values()) previewClear(state);
  });
}

stageLabels.build_app = "正在构建应用";
stageLabels.build_providers = "正在构建输入桥";
stageLabels.finished = "会话已结束";
const virtualPencil = new VirtualPencil();
wire();
arrangeTemplates();
render();
if (narrow.matches) setInspector(false);
fit();
connect();
setInterval(poll, 960);
setInterval(previewTick, 270);
