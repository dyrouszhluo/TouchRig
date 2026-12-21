"use strict";

const review = (() => {
  const byMode = [...document.querySelectorAll("[data-review-mode]")];
  const byShape = [...document.querySelectorAll("[data-review-shape]")];
  const svgNS = "http://www.w3.org/2000/svg";
  const scopeDrafts = new Map();
  const pendingGestures = new Set();
  const pendingCards = new Map();
  const blank = () => ({expected: "", scenario: ""});
  const shapeLabels = {point: "点选", rect: "矩形选区", lasso: "套索选区"};
  const gestureThreshold = event => event.pointerType === "touch" ? 7 : 4;
  const id = () => crypto.randomUUID().replaceAll("-", "");
  const clock = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
  const reading = { sameTurn: "截图和控件同步", verifiedWindow: "时间窗口内已核对", imageOnly: "仅截图" };
  let selectedScope;
  let reviewMode = "operate";
  let shape = "rect";
  let frame;
  let freezing;
  let selection;
  let submitting;
  let retry;
  let receipt;
  let message = "";
  let draftNote = "";
  let copyNote = "";

  function targetFor(device) {
    if (inventory.accepts(device)) return inventory.reviewTarget(device);
    const session = device?.session;
    return sessionId.test(session?.id) ? {
      key: session.id, args: {sessionId: session.id}, available: live(device) && !commands.has(device.key),
      permitted: session.allowPreview === true
    } : null;
  }

  function scopeFor(device) {
    if (!device) return null;
    const target = targetFor(device);
    return JSON.stringify([projectInfo?.projectId || projectInfo?.projectName || "", device.key,
      target?.args.package || "", target?.key || ""]);
  }

  function storageKey(scope) {
    // Session and lease identities are used only for in-page ownership checks.
    return "touchrig.review.draft:" + JSON.stringify(JSON.parse(scope).slice(0, 3));
  }

  function readDraft(scope) {
    if (!scope) return blank();
    const key = storageKey(scope);
    if (scopeDrafts.has(key)) return scopeDrafts.get(key);
    try {
      const stored = JSON.parse(localStorage.getItem(key));
      if (typeof stored?.expected === "string" && typeof stored.scenario === "string") {
        return {expected: stored.expected.slice(0, 800), scenario: stored.scenario.slice(0, 120)};
      }
    } catch {}
    return blank();
  }

  function writeDraft(scope, value) {
    if (!scope) return false;
    const key = storageKey(scope);
    scopeDrafts.set(key, value);
    try {
      if (value.expected || value.scenario) localStorage.setItem(key, JSON.stringify(value));
      else localStorage.removeItem(key);
      return true;
    } catch {
      return false;
    }
  }

  function clearDraft(scope) {
    return writeDraft(scope, blank());
  }

  function reflectDraft() {
    const value = readDraft(selectedScope);
    $("review-expected").value = value.expected;
    $("review-scenario").value = value.scenario;
    draftNote = value.expected || value.scenario ? "已恢复草稿文字，请在当前画面重新选区。" : "";
  }

  function addShape(parent, name, attributes, css) {
    const item = document.createElementNS(svgNS, name);
    if (css) item.setAttribute("class", css);
    for (const [key, value] of Object.entries(attributes)) item.setAttribute(key, value);
    parent.append(item);
  }

  function imageRect(image) {
    if (!image || image.hidden || !image.naturalWidth || !image.naturalHeight) return null;
    const bounds = image.getBoundingClientRect();
    const scale = Math.min(bounds.width / image.naturalWidth, bounds.height / image.naturalHeight);
    if (!(scale > 0)) return null;
    const width = image.naturalWidth * scale, height = image.naturalHeight * scale;
    return {width, height, left: bounds.left + (bounds.width - width) / 2,
      top: bounds.top + (bounds.height - height) / 2};
  }

  function normalize(event, rect, clamp = false) {
    if (!rect) return null;
    const x = (event.clientX - rect.left) / rect.width;
    const y = (event.clientY - rect.top) / rect.height;
    if (clamp) return {x: reduce(x, 0, 1), y: reduce(y, 0, 1)};
    return x >= 0 && x <= 1 && y >= 0 && y <= 1 ? {x, y} : null;
  }

  function sameRect(before, after) {
    return after && ["width", "height", "left", "top"].every(key => Math.abs(after[key] - before[key]) < .75);
  }

  function ancestry(node) {
    const seen = new Set();
    const ancestors = [];
    while (node && !seen.has(node.index)) {
      seen.add(node.index);
      ancestors.push(node);
      node = frame.nodes.get(node.parent);
    }
    return ancestors.reverse();
  }

  function hit(point) {
    if (frame.consistency === "imageOnly") return null;
    const x = point.x * frame.width, y = point.y * frame.height;
    let innermost = null, bestDepth = 0, bestArea = Infinity;
    for (const node of frame.nodes.values()) {
      const [left, top, right, bottom] = node.bounds;
      if (left > x || x > right || top > y || y > bottom || left >= right || top >= bottom) continue;
      const depth = ancestry(node).length;
      const area = (right - left) * (bottom - top);
      if (depth < bestDepth || (depth === bestDepth && area > bestArea)) continue;
      innermost = node;
      bestDepth = depth;
      bestArea = area;
    }
    return innermost;
  }

  function draw(mark = selection, open = false) {
    if (!frame) return;
    const {overlay, image} = frame;
    overlay.replaceChildren();
    if (!mark) return;
    const {kind, points, node} = mark;
    const width = image.naturalWidth, height = image.naturalHeight;
    const first = points[0];
    const last = points.at(-1);
    if (node) {
      const [left, top, right, bottom] = node.bounds;
      addShape(overlay, "rect", {x: width * left / frame.width, y: height * top / frame.height,
        width: width * (right - left) / frame.width, height: height * (bottom - top) / frame.height}, "review-hit");
    }
    if (kind === "point") {
      addShape(overlay, "circle", {cx: first.x * width, cy: first.y * height, r: Math.min(width, height) * .018}, "review-aim");
    } else if (kind === "rect") {
      addShape(overlay, "rect", {x: Math.min(first.x, last.x) * width, y: Math.min(first.y, last.y) * height,
        width: Math.abs(last.x - first.x) * width, height: Math.abs(last.y - first.y) * height});
    } else {
      addShape(overlay, open ? "polyline" : "polygon", {
        points: points.map(point => `${point.x * width},${point.y * height}`).join(" ")
      }, open ? "review-path" : "");
    }
  }

  function showSelection() {
    $("review-selection").hidden = !selection;
    if (!selection || !frame) return;
    const {kind, points, node} = selection;
    text("review-selection-title", shapeLabels[kind]);
    const x = points.map(point => point.x * frame.width);
    const y = points.map(point => point.y * frame.height);
    const print = value => String(Math.round(value * 10) / 10);
    const x1 = print(Math.min(...x)), y1 = print(Math.min(...y));
    const x2 = print(Math.max(...x)), y2 = print(Math.max(...y));
    text("review-coordinates", (kind === "point" ? `(${x1}, ${y1})` : `(${x1}, ${y1}) → (${x2}, ${y2})`) + " " + frame.unit);
    const note = frame.consistency === "imageOnly" ? "控件未知 · 此帧只有截图。" :
      !node && kind === "point" ? "控件未知 · 该位置没有命中已采集的控件。" : "";
    showText("review-hit-note", (note + (frame.truncated ? " 控件层级采集不完整。" : "")).trim());
    $("review-node").hidden = !node;
    $("review-hierarchy").hidden = !node;
    if (node) {
      text("review-identifier", node.identifier || "未知");
      text("review-class", node.class || "未知");
      text("review-label", node.label || "未知");
      $("review-ancestors").replaceChildren(...ancestry(node).map(item => {
        const row = document.createElement("li");
        row.textContent = [item.class || "未知类型", item.identifier || item.label].filter(Boolean).join(" · ");
        return row;
      }));
    }
    $("review-clear").disabled = Boolean(submitting);
    $("review-use-point").hidden = reviewMode !== "inspect" || Boolean(receipt);
  }

  function release(frameId, keepalive = false) {
    if (sessionId.test(frameId)) request("/api/review_release", {frameId}, 4500, keepalive).catch(() => {});
  }

  function clearFrame() {
    freezing = null;
    if (frame) {
      frame.layer.remove();
      frame.image.removeAttribute("src");
      // Let an in-flight creation finish before asking the server to release its evidence.
      if (submitting?.frameId === frame.frameId) submitting.release = true;
      else if (!frame.consumed) release(frame.frameId);
      frame = null;
    }
    selection = null;
    retry = null;
  }

  function sync(device) {
    const scope = scopeFor(device);
    if (scope !== selectedScope) {
      clearFrame();
      submitting = pendingCards.get(scope);
      receipt = null;
      message = "";
      copyNote = "";
      selectedScope = scope;
      reflectDraft();
      if (!device) reviewMode = "operate";
    }
  }

  function render(device) {
    sync(device);
    const active = Boolean(device && (reviewMode !== "operate" || receipt));
    $("review-panel").hidden = !active;
    $("review-shapes").hidden = reviewMode !== "annotate";
    for (const button of byMode) {
      button.setAttribute("aria-pressed", String(mode === "select" && reviewMode === button.dataset.reviewMode));
    }
    for (const button of byShape) {
      button.setAttribute("aria-pressed", String(shape === button.dataset.reviewShape));
      button.disabled = Boolean(submitting);
    }
    if (!active) return false;
    text("review-title", receipt || reviewMode === "annotate" ? "走查卡" : "画面检查");
    text("review-device", [device.name, frame?.package].filter(Boolean).join(" · "));
    showText("review-frame-state", frame ? "已冻结" : freezing ? "正在冻结" : "");
    $("review-capture").hidden = !frame;
    if (frame) {
      const time = Number.isFinite(frame.capturedAt) ? clock.format(frame.capturedAt) : "";
      text("review-frame-meta", [time, reading[frame.consistency], Number.isInteger(frame.step) ? `步骤 ${frame.step}` : ""].filter(Boolean).join(" · "));
    }
    $("review-resume").disabled = Boolean(submitting);
    const prompt = frame && !selection && !receipt ? (reviewMode === "inspect" || shape === "point" ? "点击冻结画面上的位置。" :
      shape === "rect" ? "在冻结画面上拖动，框出改动区域。" : "在冻结画面上拖动，环绕要改动的区域。") : "";
    const status = message || (freezing ? "正在采集同一帧的画面和控件…" :
      !online && reviewMode !== "operate" ? "本地服务已断开。草稿文字仍可编辑。" : prompt);
    $("review-status").dataset.tone = message ? "error" : "";
    showText("review-status", status);
    showSelection();
    $("review-form").hidden = reviewMode !== "annotate" || Boolean(receipt);
    const expected = $("review-expected");
    const scenario = $("review-scenario");
    expected.disabled = scenario.disabled = Boolean(submitting);
    const canCreate = online && frame && selection && expected.value.trim() && !submitting;
    $("review-submit").disabled = !canCreate;
    text("review-submit", submitting?.publish ? "正在提交…" : "提交走查卡");
    text("review-save", submitting && !submitting.publish ? "正在保存…" : canCreate ? "存为草稿" : "保存草稿文字");
    $("review-save").disabled = $("review-discard").disabled = (!expected.value && !scenario.value) || Boolean(submitting);
    showText("review-draft-note", draftNote);
    $("review-created").hidden = !receipt;
    if (receipt) {
      text("review-card-number", `走查卡 #${String(receipt.number).padStart(3, "0")}`);
      text("review-card-state", receipt.state === "pending" ? "待处理" : "草稿");
      if ($("review-card-ref").value !== receipt.ref) $("review-card-ref").value = receipt.ref;
      showText("review-copy-note", copyNote);
    }
    return reviewMode !== "operate";
  }

  function unavailable(device, target) {
    if (!device) return "先选择一台设备。";
    if (!online) return "请先连接本地服务。";
    if (!target) return inventory.accepts(device) ? "走查需要启动项目会话，或使用本项目租用的 Android 模拟器。" : "请先启动应用会话。";
    if (!target.available) return "请等待目标应用会话就绪。";
    if (!target.permitted) return "此会话未授权屏幕预览。";
    return "";
  }

  async function freeze(device = chosen()) {
    if (freezing || frame || reviewMode === "operate") return;
    const target = targetFor(device);
    message = unavailable(device, target);
    if (message) {
      renderInspector();
      say(message);
      return;
    }
    const capture = {scope: selectedScope};
    freezing = capture;
    renderInspector();
    let frameId;
    try {
      if (inventory.accepts(device) && !device.still &&
          !await confirmAction("授权走查预览", `${device.name} · 此次走查将读取设备屏幕和可见控件。`, "允许一次")) return;
      if (freezing !== capture || !online || chosen() !== device || targetFor(device)?.key !== target.key) return;
      const {frame: result} = await api("review_freeze", {...target.args, allowPreview: true}, 35000);
      frameId = result?.frameId;
      if (freezing !== capture || scopeFor(chosen()) !== capture.scope) return;
      if (!sessionId.test(frameId) || !["image/png", "image/jpeg"].includes(result.mimeType) ||
          typeof result.data !== "string" || !Number.isFinite(result.width) || result.width <= 0 ||
          !Number.isFinite(result.height) || result.height <= 0 || !["pt", "px"].includes(result.unit) ||
          !Array.isArray(result.nodes) || !Object.hasOwn(reading, result.consistency)) {
        throw new Error("冻结画面格式无效。");
      }
      const image = new Image();
      image.className = "review-image";
      image.draggable = false;
      image.alt = "冻结的应用画面";
      image.src = `data:${result.mimeType};base64,${result.data}`;
      await image.decode();
      if (freezing !== capture || scopeFor(chosen()) !== capture.scope || !entries.has(device.key)) return;
      const overlay = document.createElementNS(svgNS, "svg");
      overlay.setAttribute("class", "review-markup");
      overlay.setAttribute("viewBox", `0 0 ${image.naturalWidth} ${image.naturalHeight}`);
      overlay.setAttribute("aria-hidden", "true");
      const layer = document.createElement("div");
      layer.className = "review-layer";
      layer.append(image, overlay);
      const nodes = new Map(result.nodes.filter(node =>
        Number.isInteger(node?.index) && Array.isArray(node.bounds) && node.bounds.length === 4 &&
        node.bounds.every(Number.isFinite)).map(node => [node.index, node]));
      const {width, height, unit, platform, package: app, consistency, capturedAt, truncated, step} = result;
      frame = {frameId, width, height, unit, platform, package: app, nodes, consistency, capturedAt, truncated, step,
        image, overlay, layer, device};
      entries.get(device.key).screen.append(layer);
      frameId = null;
    } catch (error) {
      if (freezing !== capture) return;
      message = error.message || "冻结画面暂不可用。";
      say(message);
    } finally {
      if (frameId) release(frameId);
      if (freezing === capture) {
        freezing = null;
        renderInspector();
        previewTick();
      }
    }
  }

  function setReviewMode(next) {
    if (submitting) return say("正在提交走查卡。");
    reviewMode = next;
    message = "";
    if (next === "operate") clearFrame();
    if (next === "inspect" && selection?.kind !== "point") clearSelection();
    setMode("select");
    if (next !== "operate") {
      if (!narrow.matches && $("shell").classList.contains("collapsed")) setInspector(true);
      if (next === "annotate" && narrow.matches && !frame && autoFrame) refreshView();
      freeze();
    } else {
      previewTick();
    }
  }

  function pencilMode() {
    if (reviewMode === "operate") return true;
    // Keep an in-flight save bound to its frame even when the canvas tool changes.
    if (submitting) {
      say("正在提交走查卡。");
      return false;
    }
    reviewMode = "operate";
    message = "";
    clearFrame();
    return true;
  }

  function clearSelection() {
    selection = null;
    retry = null;
    draw();
  }

  function liveImage(device, entry) {
    const target = targetFor(device);
    return online && target?.available && target.permitted && (!inventory.accepts(device) || target.watching) &&
      !entry.img.hidden && entry.img.naturalWidth > 0 ? entry.img : null;
  }

  function begin(device, event) {
    const entry = entries.get(device.key);
    if (reviewMode !== "operate") {
      if (!frame || frame.device !== device) {
        if (!freezing) freeze(device);
        return null;
      }
      if (receipt || submitting) return null;
      const rect = imageRect(frame.image);
      const point = normalize(event, rect);
      if (!point) return null;
      return {device, rect, point, frame, kind: "mark", form: reviewMode === "inspect" ? "point" : shape, points: [point],
        clientX: event.clientX, clientY: event.clientY, reviewMode};
    }
    if (!online || !live(device) && !inventory.accepts(device)) return undefined;
    const target = targetFor(device);
    const image = liveImage(device, entry);
    const rect = imageRect(image);
    const point = normalize(event, rect);
    if (point && !pendingGestures.has(target.key)) {
      return {device, rect, point, target, kind: "input", clientX: event.clientX, clientY: event.clientY};
    }
    if (!image) {
      const reason = unavailable(device, target) || (inventory.accepts(device) ? "请开启 Android 画面的自动刷新后再操作。" : "请等待实时画面。");
      say(reason);
      return undefined;
    }
    return null;
  }

  function move(stroke, event) {
    const distance = Math.hypot(event.clientX - stroke.clientX, event.clientY - stroke.clientY);
    if (distance >= gestureThreshold(event)) stroke.moved = true;
    if (stroke.kind !== "mark" || !stroke.moved || frame !== stroke.frame || stroke.form === "point") return;
    const point = normalize(event, stroke.rect, true);
    if (stroke.form === "rect") {
      stroke.points[1] = point;
    } else {
      const last = stroke.points.at(-1);
      if (Math.hypot((point.x - last.x) * stroke.rect.width, (point.y - last.y) * stroke.rect.height) < 2) return;
      // Thin the path periodically while keeping the initial and latest positions.
      if (stroke.points.length >= 127) stroke.points = stroke.points.filter((_, index) => index % 2 === 0);
      stroke.points.push(point);
    }
    draw({kind: stroke.form, points: stroke.points}, true);
  }

  async function sendGesture(stroke, end) {
    const {device, point, target, moved} = stroke;
    const params = moved ? {operation: "swipe", x: point.x, y: point.y, endX: end.x, endY: end.y} :
      {operation: "tapPoint", x: point.x, y: point.y};
    pendingGestures.add(target.key);
    try {
      await api("review_gesture", {...target.args, ...params, requestId: id()}, 25000);
      if (targetFor(device)?.key !== target.key) return;
      if (inventory.accepts(device)) inventory.refreshReviewPreview(device);
      else refreshAfterInput(device);
    } catch (error) {
      say(error.message);
    } finally {
      pendingGestures.delete(target.key);
    }
  }

  function finish(stroke, event) {
    if (!event || event.type !== "pointerup" || mode !== "select" || space || stroke.device !== chosen()) {
      draw();
      return;
    }
    move(stroke, event);
    if (stroke.kind === "input") {
      if (reviewMode !== "operate" || targetFor(stroke.device)?.key !== stroke.target.key ||
          pendingGestures.has(stroke.target.key) || !sameRect(stroke.rect, imageRect(liveImage(stroke.device, entries.get(stroke.device.key))))) return;
      const end = normalize(event, stroke.rect, stroke.moved);
      if (end && (!stroke.moved || end.x !== stroke.point.x || end.y !== stroke.point.y)) sendGesture(stroke, end);
      return;
    }
    if (stroke.frame !== frame || reviewMode !== stroke.reviewMode || !sameRect(stroke.rect, imageRect(frame.image))) {
      draw();
      return;
    }
    const end = normalize(event, stroke.rect, stroke.moved);
    if (!end || (stroke.form === "point" && stroke.moved)) {
      draw();
      return;
    }
    if (stroke.form === "rect" && stroke.moved && end.x !== stroke.point.x && end.y !== stroke.point.y) {
      selection = {kind: "rect", points: [stroke.point, end]};
    } else if (stroke.form === "lasso" && stroke.moved && stroke.points.length > 2) {
      selection = {kind: "lasso", points: stroke.points};
    } else if (!stroke.moved || stroke.form === "point") {
      selection = {kind: "point", points: [stroke.point], node: hit(stroke.point)};
    } else {
      draw();
      say("请在画面上圈出一个区域。");
      return;
    }
    message = "";
    retry = null;
    draw();
    if ($("shell").classList.contains("collapsed")) setInspector(true, stroke.device);
    else renderInspector();
  }

  function saveText(showMessage = false) {
    const value = {expected: $("review-expected").value, scenario: $("review-scenario").value};
    const persisted = writeDraft(selectedScope, value);
    draftNote = persisted ? (showMessage ? "草稿文字已保存在此浏览器。" : "") : "浏览器暂时无法保存草稿，文字保留在此页面。";
    if (message && !freezing) message = "";
    renderInspector();
  }

  async function submit(publish) {
    if (!frame || !selection || submitting || !online) return;
    const expected = $("review-expected").value.trim();
    const scenario = $("review-scenario").value.trim();
    if (!expected) return;
    saveText();
    const {kind, points} = selection;
    const body = {frameId: frame.frameId, selection: {kind, points}, expected, ...(scenario ? {scenario} : {}), submit: publish};
    const fingerprint = JSON.stringify(body);
    if (retry?.fingerprint !== fingerprint) retry = {fingerprint, requestId: id()};
    const job = {scope: selectedScope, frameId: frame.frameId, text: readDraft(selectedScope), publish};
    pendingCards.set(job.scope, job);
    submitting = job;
    message = "";
    renderInspector();
    try {
      const {card} = await api("review_create", {...body, requestId: retry.requestId}, 35000);
      if (!sessionId.test(card?.cardId) || !Number.isInteger(card.number) || typeof card.ref !== "string" ||
          !card.ref || card.state !== (publish ? "pending" : "draft")) {
        throw new Error("服务未返回卡片引用，请重试。");
      }
      job.consumed = true;
      if (frame?.frameId === job.frameId) frame.consumed = true;
      const current = readDraft(job.scope);
      if (current.expected === job.text.expected && current.scenario === job.text.scenario) clearDraft(job.scope);
      if (submitting !== job) {
        say(`走查卡 #${card.number} ${publish ? "已提交" : "已存为草稿"} · ${card.ref}`);
        return;
      }
      receipt = card;
      retry = null;
      reflectDraft();
    } catch (error) {
      if (submitting === job) message = error.message || "保存失败，草稿文字仍在本机。";
      else say(error.message || "走查卡未保存，草稿文字已保留。");
    } finally {
      pendingCards.delete(job.scope);
      if (job.release && !job.consumed) release(job.frameId);
      if (submitting === job) {
        submitting = null;
        renderInspector();
      }
    }
  }

  function redraw() { draw(); }

  function wire() {
    window.addEventListener("pagehide", event => {
      if (!event.persisted && frame && !frame.consumed && submitting?.frameId !== frame.frameId) {
        release(frame.frameId, true);
      }
    });
    for (const button of byMode) button.addEventListener("click", () => setReviewMode(button.dataset.reviewMode));
    for (const button of byShape) button.addEventListener("click", () => {
      shape = button.dataset.reviewShape;
      setMode("select");
    });
    $("review-resume").addEventListener("click", () => setReviewMode("operate"));
    $("review-use-point").addEventListener("click", () => { shape = "point"; setReviewMode("annotate"); });
    $("review-clear").addEventListener("click", () => { clearSelection(); renderInspector(); });
    $("review-expected").addEventListener("input", () => saveText());
    $("review-scenario").addEventListener("input", () => saveText());
    $("review-save").addEventListener("click", () => {
      if (online && frame && selection && $("review-expected").value.trim()) submit(false);
      else saveText(true);
    });
    $("review-discard").addEventListener("click", async () => {
      const scope = selectedScope;
      if (!await confirmAction("丢弃本机草稿？", "这会清除草稿文字和当前选区。", "丢弃") || selectedScope !== scope) return;
      const removed = clearDraft(scope);
      reflectDraft();
      clearSelection();
      message = "";
      draftNote = removed ? "草稿已丢弃。" : "本页草稿已丢弃，浏览器暂时无法更新本地存储。";
      renderInspector();
    });
    $("review-form").addEventListener("submit", event => { event.preventDefault(); submit(true); });
    $("review-next").addEventListener("click", () => {
      receipt = null;
      copyNote = "";
      clearFrame();
      setReviewMode("annotate");
    });
    $("review-copy").addEventListener("click", async () => {
      const card = receipt;
      if (!card) return;
      try {
        await navigator.clipboard.writeText(card.ref);
        if (receipt === card) copyNote = "已复制卡片引用。";
      } catch {
        if (receipt !== card) return;
        $("review-card-ref").focus();
        $("review-card-ref").select();
        copyNote = "已选中引用，可以手动复制。";
      }
      renderInspector();
    });
  }

  return {wire, render, begin, move, finish, redraw, pencilMode, reviewing: () => reviewMode !== "operate",
    annotating: () => reviewMode === "annotate", holds: device => frame?.device === device,
    markLive: (device, entry) => entry.screen.classList.toggle("review-live", Boolean(liveImage(device, entry)))};
})();
