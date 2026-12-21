"use strict";

// The enlarged sheet and the device card share one input pipeline. Neither
// surface has its own simulator connection or authority to capture a preview.
function pencilRect(device) {
  const receipt = getPencil(device.key).receipt;
  const rect = receipt?.canvasRect;
  if (!receipt?.canvasFound || !rect) return;
  const { x, y, width, height } = rect;
  if ([x, y, width, height].every(Number.isFinite) && x >= 0 && y >= 0 && width > 0 && height > 0 &&
      x + width <= 1.00001 && y + height <= 1.00001) return rect;
}

function pencilWidth(point) {
  // Match PencilPoint.width for the local ink and the pressure preview.
  return 2 + 6 * point.force + 2 * Math.cos(point.altitude);
}

function paintInk(canvas, area, state, current, scale, size = 1) {
  const width = canvas.clientWidth, height = canvas.clientHeight;
  if (!width || !height) return false;
  const ctx = canvas.getContext("2d");
  const rasterWidth = Math.max(1, Math.round(width * scale));
  const rasterHeight = Math.max(1, Math.round(height * scale));
  if (canvas.width !== rasterWidth || canvas.height !== rasterHeight) {
    canvas.width = rasterWidth;
    canvas.height = rasterHeight;
  }
  ctx.setTransform(rasterWidth / width, 0, 0, rasterHeight / height, 0, 0);
  ctx.clearRect(0, 0, width, height);
  if (!area) return false;
  const x = point => width * (area.left + point.x * area.width);
  const y = point => height * (area.top + point.y * area.height);
  ctx.strokeStyle = ctx.fillStyle = area.local ? "#364bc4" : "#007aff";
  ctx.lineCap = ctx.lineJoin = "round";
  const draw = points => {
    const first = points[0];
    ctx.beginPath();
    ctx.arc(x(first), y(first), size * pencilWidth(first) / 2, 0, Math.PI * 2);
    ctx.fill();
    // Keep constant-pressure runs in one path even on a very long drag.
    let width = 0;
    for (let i = 1; i < points.length; i++) {
      const before = points[i - 1], point = points[i];
      const next = size * (pencilWidth(before) + pencilWidth(point)) / 2;
      if (width !== next) {
        if (width) ctx.stroke();
        ctx.lineWidth = width = next;
        ctx.beginPath();
        ctx.moveTo(x(before), y(before));
      }
      ctx.lineTo(x(point), y(point));
    }
    if (width) ctx.stroke();
  };
  if (area.local) state.strokes.forEach(draw);
  else state.overlays.forEach(overlay => draw(overlay.points));
  if (current) draw(current);
  if (state.hover && canvas !== $("vp-ink")) {
    ctx.strokeStyle = "#4a5ce3";
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.ellipse(x(state.hover), y(state.hover), 4, 2 + state.hover.altitude, state.hover.azimuth, 0, Math.PI * 2);
    ctx.stroke();
  }
  return Boolean(current || state.hover || (area.local ? state.strokes.length : state.overlays.length));
}

class VirtualPencil {
  constructor() {
    this.dialog = $("virtual-pencil");
    this.sheet = $("vp-sheet");
    this.ink = $("vp-ink");
    this.image = $("vp-image");
    this.tip = $("vp-tip");
    this.controls = ["force", "altitude", "azimuth"].map(name => $(`vp-${name}`));
    this.controls.forEach(input => input.addEventListener("input", () => this.updateTip()));
    this.updateTip();
    $("vp-reset").onclick = () => {
      this.controls.forEach(input => { input.value = input.defaultValue; });
      this.updateTip();
    };
    $("vp-close").onclick = () => this.close();
    $("vp-refresh").onclick = () => {
      if (this.device === chosen()) readPencil(this.device);
    };
    $("vp-session").onclick = () => {
      if (this.device === chosen() && !this.device.imported) sessionAction();
    };
    for (const action of ["undo", "clear"]) {
      $(`vp-${action}`).onclick = () => {
        if (this.area() && !gesture) pencilAction(action);
      };
    }
    this.dialog.addEventListener("cancel", event => {
      event.preventDefault();
      if (gesture?.sheet) this.finish(null, true);
      else this.close();
    });
    document.addEventListener("keydown", event => {
      if (!this.dialog.open || document.querySelector("dialog[open]:not(#virtual-pencil)")) return;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "z" && !event.shiftKey) {
        event.preventDefault();
        $("vp-undo").click();
      }
    });
    this.ink.addEventListener("pointerdown", event => {
      if (event.button !== 0 || gesture || !event.isPrimary) return;
      event.preventDefault();
      const area = this.area();
      if (!area || !beginStroke(this.device, event, area, true)) return;
      this.ink.focus({ preventScroll: true });
      this.ink.setPointerCapture(event.pointerId);
      this.showTip(event);
    });
    this.ink.addEventListener("pointermove", event => {
      if (gesture && (!gesture.sheet || gesture.id !== event.pointerId)) return;
      if (gesture) moveStroke(event);
      else hoverPencil(this.device, this.area(), event);
      this.showTip(event);
    });
    this.ink.addEventListener("pointerleave", () => {
      this.tip.hidden = true;
      if (!gesture) endHover(this.device);
    });
    for (const name of ["pointerup", "lostpointercapture", "pointercancel"]) {
      this.ink.addEventListener(name, event => {
        if (gesture?.sheet && gesture.id === event.pointerId) this.finish(event, name !== "pointerup");
      });
    }
    this.ink.addEventListener("wheel", event => {
      if (event.ctrlKey || event.metaKey || !event.deltaY) return;
      event.preventDefault();
      this.wheel(event);
      this.showTip(event);
    }, { passive: false });
    new ResizeObserver(() => this.sync()).observe($("vp-available"));
  }

  updateTip() {
    for (const input of this.controls) {
      const value = input.value + (input.id === "vp-force" ? "%" : "°");
      text(input.id + "-value", value);
      input.setAttribute("aria-valuetext", value);
    }
    this.force = $("vp-force").valueAsNumber / 100;
    this.altitude = $("vp-altitude").valueAsNumber * Math.PI / 180;
    this.azimuth = $("vp-azimuth").valueAsNumber * Math.PI / 180;
    const width = pencilWidth(this);
    $("vp-line").style.strokeWidth = width;
    $("vp-direction").setAttribute("transform", `rotate(${$("vp-azimuth").value} 167 35)`);
    $("vp-footprint").setAttribute("rx", width + 3);
    $("vp-footprint").setAttribute("ry", (width + 3) * (.45 + .55 * Math.sin(this.altitude)));
    this.tip.style.width = width + 7 + "px";
    this.tip.style.height = (width + 7) * (.55 + .45 * Math.sin(this.altitude)) + "px";
    this.tip.style.transform = `translate(-50%,-50%) rotate(${this.azimuth}rad)`;
  }

  wheel(event) {
    const factor = event.deltaMode ? 1 : .05;
    const step = Math.sign(event.deltaY) * reduce(Math.round(Math.abs(event.deltaY) * factor), 1, 10);
    const force = $("vp-force");
    force.valueAsNumber = reduce(force.valueAsNumber - step, 0, 100);
    this.updateTip();
    if (!this.dialog.open) renderInspector();
  }

  showTip(event) {
    const rect = this.ink.getBoundingClientRect();
    this.tip.hidden = event.pointerType === "touch" || event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom;
    this.tip.style.left = event.clientX - rect.left + "px";
    this.tip.style.top = event.clientY - rect.top + "px";
  }

  finish(event, cancelled) {
    const stroke = gesture;
    gesture = null;
    if (this.ink.hasPointerCapture(stroke.id)) this.ink.releasePointerCapture(stroke.id);
    if (cancelled) this.tip.hidden = true;
    releaseStroke(stroke, event, cancelled);
  }

  open() {
    if (gesture || this.dialog.open) return;
    const pad = device => device?.model === "ipad" && !inventory.accepts(device);
    let device = chosen();
    const app = live(device) && !inventory.accepts(device) && (!device.demo || pencilRect(device));
    if ((!pad(device) || (device.imported && !isBusy(device))) && !app) {
      device = devices.find(d => pad(d) && live(d)) || devices.find(d => pad(d) && isBusy(d)) ||
        devices.find(d => pad(d) && d.demo && !d.imported);
    }
    if (device) selectDevice(device.key);
    else {
      addDevice({ name: "iPad · 画笔工作台", model: "ipad", demo: true });
      device = chosen();
      if (!pad(device)) return;
    }
    endHover(device);
    this.device = device;
    this.dialog.showModal();
    this.sync();
    if (!this.sheet.hidden) this.ink.focus({ preventScroll: true });
    previewTick();
    if (live(device) && device.session.allowPreview && getPencil(device.key).receipt) readPencil(device);
  }

  close() {
    if (gesture?.sheet) this.finish(null, true);
    endHover(this.device);
    this.device = null;
    this.tip.hidden = true;
    this.image.removeAttribute("src");
    this.ink.width = 1;
    this.dialog.close();
    previewTick();
  }

  showing(device) {
    return this.dialog.open && device === this.device;
  }

  area() {
    if (!this.dialog.open || this.sheet.hidden || this.device !== chosen()) return;
    const screen = this.ink.getBoundingClientRect();
    if (!screen.width || !screen.height) return;
    return { screen, local: this.sheet.hasAttribute("data-local"), left: 0, top: 0, width: 1, height: 1,
      mapping: this.mapping };
  }

  paint(state, points) {
    const area = this.area();
    if (area) paintInk(this.ink, area, state, points, Math.min(devicePixelRatio, 3));
  }

  readback(lab) {
    // These are measured on the last PKStrokePath by InputLab, not the slider values.
    const valid = lab?.strokeCount > 0 && [lab.forceMaxPermille, lab.altitudeMinMrad, lab.altitudeMaxMrad,
      lab.azimuthMinMrad, lab.azimuthMaxMrad].every(Number.isInteger);
    $("vp-readback").hidden = !valid;
    if (!valid) return;
    const degrees = value => Math.round(value * 180 / (Math.PI * 1000));
    const range = (low, high) => degrees(low) === degrees(high) ? `${degrees(low)}°` : `${degrees(low)}–${degrees(high)}°`;
    text("vp-peak", `${lab.forceMaxPermille / 10}%`);
    text("vp-angle", range(lab.altitudeMinMrad, lab.altitudeMaxMrad));
    text("vp-bearing", range(lab.azimuthMinMrad, lab.azimuthMaxMrad));
  }

  sync() {
    if (!this.dialog.open) return;
    const device = this.device;
    if (device !== chosen()) { this.close(); return; }
    const { key, session } = device;
    const state = getPencil(key);
    const cmd = commands.get(key);
    const local = !isBusy(device) && !cmd && device.model === "ipad";
    const active = online && live(device) && !cmd;
    if (active && session.allowPreview && !state.receipt && !state.checked && !state.pending) {
      // Project apps do not have the demo's automatic PencilKit probe.
      state.checked = true;
      queueMicrotask(() => {
        if (this.showing(device) && session.id === device.session?.id && device.session.allowPreview) readPencil(device);
      });
    }
    const preview = previewState.get(session?.id);
    const rect = active && session.allowPreview && pencilRect(device);
    const url = rect && device.ratio ? preview?.url : null;
    const ready = Boolean(local || url);
    const count = local ? state.strokes.length : state.receipt?.injectedStrokeCount || 0;
    const pending = state.overlays.some(overlay => !overlay.until);
    const matched = url && !pending && session.lab?.strokeCount === state.receipt?.strokeCount;
    if (!gesture?.sheet) this.readback(matched ? session.lab : null);
    text("vp-mode", local ? "本地试写" : url ? "PencilKit" : "等待画布");
    $("vp-mode").toggleAttribute("data-live", Boolean(url));
    const label = !ready ? "" : pending ? "发送中…" : `${count} 笔`;
    if ($("vp-count").textContent !== label) text("vp-count", label);
    $("vp-undo").disabled = $("vp-clear").disabled = !ready || (!count && !pending);
    text("vp-device", device.name);
    text("vp-info", local ? "试写仅保留在当前页面。启动后，新笔划会写入应用。" :
      "在应用内模拟 Pencil 输入。抬笔后送达，撤销和清除仅作用于 TouchRig 写入的笔划。");
    const sessionButton = $("vp-session");
    const busy = isBusy(device);
    sessionButton.hidden = device.imported || projectInfo?.mobileLabSeconds != null || !online;
    sessionButton.disabled = !!cmd || session?.state === "stopping" || pending;
    sessionButton.className = busy ? "secondary" : "primary";
    text("vp-session", busy ? "停止会话" : device.demo ? "启动 iPad 模拟器" : "构建并启动应用");
    $("vp-refresh").hidden = !active || !session.allowPreview;
    $("vp-refresh").disabled = state.pending;
    showText("vp-error", actionErrors.get(key)?.session || session?.error?.message || state.error || "");
    this.sheet.hidden = !ready;
    this.mapping = url ? [rect.x, rect.y, rect.width, rect.height].join(",") : null;
    this.sheet.toggleAttribute("data-local", local);
    this.image.hidden = !url;
    if (!url) this.image.removeAttribute("src");
    if (!ready) {
      this.tip.hidden = true;
      text("vp-wait", !online ? "Studio 已断开，请关闭面板并重新连接。" :
        !active ? stageLabels[session?.stage] || "正在准备模拟器…" :
        !session.allowPreview ? "会话没有预览权限，无法用鼠标定位。" :
        !rect && state.receipt ? "请打开完整可见的 PencilKit 画布，再点「重新读取画布」。" :
        preview?.error || "正在读取应用画布…");
    }
    $("vp-wait").hidden = ready;
    if (url) {
      if (this.image.getAttribute("src") !== url) this.image.src = url;
      Object.assign(this.image.style, {
        left: -100 * rect.x / rect.width + "%", top: -100 * rect.y / rect.height + "%",
        width: 100 / rect.width + "%", height: 100 / rect.height + "%"
      });
    }
    const space = $("vp-available");
    if (ready) {
      const ratio = local ? 4 / 3 : device.ratio * rect.width / rect.height;
      const width = Math.min(space.clientWidth, space.clientHeight * ratio);
      this.sheet.style.width = width + "px";
      this.sheet.style.height = width / ratio + "px";
    }
    const stroke = gesture?.sheet && gesture;
    if (stroke && !strokeMatches(stroke, this.area())) { this.finish(null, true); return; }
    if (ready) this.paint(state, stroke?.points);
    else this.ink.width = 1;
  }
}
