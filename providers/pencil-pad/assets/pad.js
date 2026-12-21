"use strict";

const pad = document.getElementById("pad");
const ink = pad.getContext("2d");
const prompt = document.getElementById("prompt");
const connection = document.getElementById("connection");
const lifetime = document.getElementById("lifetime");
const feedback = document.getElementById("feedback");
const undo = document.getElementById("undo");
const clear = document.getElementById("clear");
const refresh = document.getElementById("refresh");

const token = new URLSearchParams(location.hash.slice(1)).get("token");
if (location.hash) history.replaceState(null, "", location.pathname);
const maxPoints = 2048;
const maxPending = 8;
const pi = Math.PI;
const queue = [];
let sending = false;
let ready = false;
let closed = false;
let deadline = null;
let active = null;
let hover = null;
let hoverTimer = null;

function showStatus(text, state) {
  connection.textContent = text;
  connection.dataset.state = state;
}

function showFeedback(text, error = false) {
  feedback.textContent = text;
  feedback.dataset.error = error;
}

function updateControls() {
  undo.disabled = clear.disabled = !ready || sending || active !== null;
  refresh.disabled = closed || sending || active !== null;
}

function expire() {
  closed = true;
  ready = false;
  queue.length = 0;
  stopContact();
  resetHover();
  lifetime.textContent = "";
  showStatus("Link expired", "error");
  showFeedback("Open a fresh Pencil Pad link to reconnect.", true);
  updateControls();
}

function tick() {
  if (closed || deadline === null) return;
  const seconds = Math.ceil((deadline - performance.now()) / 1000);
  if (seconds <= 0) {
    expire();
    return;
  }
  const minutes = Math.floor(seconds / 60);
  lifetime.textContent = `${minutes}:${String(seconds % 60).padStart(2, "0")} left`;
}

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)),
    value => value.toString(16).padStart(2, "0")).join("");
}

async function deliver({ action, points }) {
  const payload = { action, requestId: requestId() };
  if (points) payload.points = points;
  const abort = new AbortController();
  const timeout = setTimeout(() => abort.abort(), 10000);
  try {
    const response = await fetch("/api/pencil", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-AppLoop-Token": token },
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      signal: abort.signal,
      body: JSON.stringify(payload),
    });
    const result = await response.json();
    if (!response.ok || result.ok !== true) {
      const error = new Error(result.error?.message || "The simulator did not confirm delivery.");
      error.status = response.status;
      error.reported = true;
      throw error;
    }
    return result;
  } finally {
    clearTimeout(timeout);
  }
}

function report(command, receipt) {
  const firstPhase = command.points?.[0].phase;
  const lastPhase = command.points?.[command.points.length - 1].phase;
  document.getElementById("strokes").textContent = receipt.strokeCount ?? "—";
  if (firstPhase === "down") {
    document.getElementById("samples").textContent = receipt.pointCount ?? "—";
    document.getElementById("posted").textContent = receipt.sdkPosted ?? "—";
    showFeedback(lastPhase === "cancel" ? "The cancelled stroke was discarded." : "Stroke delivered.");
  } else if (command.action === "status") {
    ready = receipt.canvasFound === true;
    showStatus(ready ? "Paired" : "Canvas unavailable", ready ? "ready" : "error");
    showFeedback(ready ? "The foreground PencilKit canvas is ready." : "Open a PencilKit canvas in the simulator.", !ready);
  } else if (command.action !== "stroke") {
    resetPreview();
    showFeedback(command.action === "undo" ? "Undo confirmed." : "Clear confirmed.");
  }
}

async function drain() {
  if (sending || closed) return;
  sending = true;
  updateControls();
  try {
    while (queue.length && !closed) {
      const command = queue.shift();
      const result = await deliver(command);
      if (closed) break;
      if (deadline === null) {
        deadline = performance.now() + (result.remainingSeconds + 1) * 1000;
        tick();
      }
      report(command, result.receipt);
    }
  } catch (error) {
    if (closed) return;
    if (error.status === 410) {
      expire();
      return;
    }
    closed = [401, 403].includes(error.status);
    ready = false;
    queue.length = 0;
    stopContact();
    resetHover();
    showStatus(closed ? "Link unavailable" : "Delivery interrupted", "error");
    showFeedback(error.reported ? error.message : "The simulator did not confirm delivery.", true);
  } finally {
    sending = false;
    updateControls();
  }
}

function enqueue(command, hovering = false) {
  if (hovering && queue[queue.length - 1]?.hovering) queue.pop();
  if (queue.length >= maxPending) return;
  queue.push({ ...command, hovering });
  void drain();
}

function angles(event) {
  if (Number.isFinite(event.altitudeAngle) && Number.isFinite(event.azimuthAngle)) {
    return {
      altitude: clamp(event.altitudeAngle, pi / 2),
      azimuth: clamp(event.azimuthAngle, 2 * pi),
    };
  }
  const tiltX = Math.tan((event.tiltX || 0) * pi / 180);
  const tiltY = Math.tan((event.tiltY || 0) * pi / 180);
  return {
    altitude: Math.atan2(1, Math.hypot(tiltX, tiltY)),
    azimuth: (Math.atan2(tiltY, tiltX) + 2 * pi) % (2 * pi),
  };
}

function clamp(value, limit = 1) {
  return Math.max(0, Math.min(limit, value));
}

function point(event, bounds, time, phase) {
  return {
    x: clamp((event.clientX - bounds.left) / bounds.width),
    y: clamp((event.clientY - bounds.top) / bounds.height),
    force: clamp(event.pressure),
    ...angles(event),
    time,
    phase,
  };
}

function resetPreview() {
  ink.clearRect(0, 0, pad.width, pad.height);
  prompt.hidden = false;
}

function trace(from, to) {
  const scale = pad.width / pad.clientWidth;
  ink.strokeStyle = "#23211d";
  ink.lineWidth = (1.3 + 4.5 * to.force) * scale;
  if (from.x === to.x && from.y === to.y) {
    ink.fillStyle = ink.strokeStyle;
    ink.beginPath();
    ink.arc(to.x * pad.width, to.y * pad.height, ink.lineWidth / 2, 0, 2 * pi);
    ink.fill();
    return;
  }
  ink.lineCap = "round";
  ink.beginPath();
  ink.moveTo(from.x * pad.width, from.y * pad.height);
  ink.lineTo(to.x * pad.width, to.y * pad.height);
  ink.stroke();
}

function resize() {
  const scale = Math.min(2, window.devicePixelRatio || 1);
  pad.width = Math.max(1, Math.round(pad.clientWidth * scale));
  pad.height = Math.max(1, Math.round(pad.clientHeight * scale));
  if (active) {
    active.points.slice(1).forEach((to, index) => trace(active.points[index], to));
  } else {
    resetPreview();
  }
}

function resetHover() {
  hover = null;
  clearTimeout(hoverTimer);
  hoverTimer = null;
}

function flushHover() {
  hoverTimer = null;
  if (!ready || !hover?.pending) return;
  hover.pending = false;
  if (queue.length < maxPending - 2) {
    enqueue({ action: "stroke", points: [hover.point] }, true);
  }
}

function moveHover(event) {
  if (!ready || active || event.buttons !== 0 || event.pressure !== 0) return;
  if (hover?.id !== event.pointerId) {
    resetHover();
    hover = { id: event.pointerId, started: event.timeStamp };
  }
  hover.point = point(event, pad.getBoundingClientRect(),
    clamp((event.timeStamp - hover.started) / 1000, 3600), "hover");
  hover.pending = true;
  if (hoverTimer === null) hoverTimer = setTimeout(flushHover, 180);
}

function exitHover(event) {
  if (!hover || (event && event.pointerId !== hover.id)) return;
  const last = hover.point;
  resetHover();
  if (ready) enqueue({ action: "stroke", points: [{ ...last, phase: "hoverEnd" }] });
}

function stopContact() {
  if (!active) return null;
  const stroke = active;
  active = null;
  if (pad.hasPointerCapture(stroke.id)) pad.releasePointerCapture(stroke.id);
  updateControls();
  return stroke;
}

function start(event) {
  if (event.pointerType !== "pen" || event.button !== 0 || !ready || active) return;
  if (queue.length >= maxPending - 2) {
    showFeedback("Waiting for the simulator to finish delivering previous strokes.", true);
    return;
  }
  event.preventDefault();
  exitHover();
  const bounds = pad.getBoundingClientRect();
  resetPreview();
  prompt.hidden = true;
  const first = point(event, bounds, 0, "down");
  trace(first, first);
  active = {
    id: event.pointerId, started: event.timeStamp, points: [first],
    last: first, moves: 0, stride: 1,
  };
  // WebKit may already have retired the pointer before capture is set. The
  // in-bounds events still form a stroke. A leave without capture cancels it.
  try {
    pad.setPointerCapture(event.pointerId);
  } catch (error) {
    if (error.name !== "NotFoundError") throw error;
  }
  updateControls();
}

function contactPoint(event, phase, stroke, bounds) {
  const time = Math.max(stroke.last.time, clamp((event.timeStamp - stroke.started) / 1000, 3600));
  return point(event, bounds, time, phase);
}

function move(event) {
  if (event.pointerType !== "pen") return;
  if (!active) {
    moveHover(event);
    return;
  }
  if (event.pointerId !== active.id) return;
  const bounds = pad.getBoundingClientRect();
  const samples = event.getCoalescedEvents?.();
  for (const sample of samples?.length ? samples : [event]) {
    const next = contactPoint(sample, "move", active, bounds);
    trace(active.last, next);
    active.last = next;
    active.moves += 1;
    if (active.moves % active.stride !== 0) continue;
    if (active.points.length === maxPoints - 2) {
      active.points = active.points.filter((_, index) => index % 2 === 0);
      active.stride *= 2;
    }
    if (active.moves % active.stride === 0) active.points.push(next);
  }
}

function finish(event, cancelled = false) {
  if (!active || (event && (event.pointerType !== "pen" || event.pointerId !== active.id))) return;
  const stroke = stopContact();
  const phase = cancelled ? "cancel" : "up";
  const terminal = event && !cancelled
    ? contactPoint(event, phase, stroke, pad.getBoundingClientRect())
    : { ...stroke.last, force: 0, phase };
  if (stroke.points[stroke.points.length - 1] !== stroke.last) stroke.points.push(stroke.last);
  stroke.points.push(terminal);
  if (cancelled) resetPreview();
  else trace(stroke.last, terminal);
  enqueue({ action: "stroke", points: stroke.points });
}

pad.addEventListener("contextmenu", event => event.preventDefault());
pad.addEventListener("pointerdown", start);
pad.addEventListener("pointermove", move);
pad.addEventListener("pointerup", event => finish(event));
pad.addEventListener("pointercancel", event => finish(event, true));
pad.addEventListener("pointerleave", event => {
  exitHover(event);
  if (active?.id === event.pointerId && !pad.hasPointerCapture(event.pointerId)) {
    finish(null, true);
  }
});
pad.addEventListener("lostpointercapture", event => {
  if (active?.id === event.pointerId) finish(null, true);
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    finish(null, true);
    exitHover();
  }
});
if (ink) {
  resize();
  new ResizeObserver(resize).observe(pad);
}
refresh.addEventListener("click", () => enqueue({ action: "status" }));
undo.addEventListener("click", () => enqueue({ action: "undo" }));
clear.addEventListener("click", () => enqueue({ action: "clear" }));

if (token && ink && window.PointerEvent) {
  setInterval(tick, 250);
  enqueue({ action: "status" });
} else {
  closed = true;
  showStatus(token ? "Unsupported browser" : "Link required", "error");
  showFeedback(token ? "Open the pad in iPad Safari." : "Open the complete link printed by AppLoop.", true);
}
