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
    const packageName = target?.args.package ||
      (inventory.accepts(device) ? device.component?.split("/")[0] : "");
    return JSON.stringify([projectInfo?.projectId || projectInfo?.projectName || "", device.key,
      packageName || "", target?.key || ""]);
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
    text("review-submit", submitting?.publish ? "正在提交…" : "加入上下文");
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
      if ($("shell").classList.contains("collapsed") &&
          (!narrow.matches || (next === "annotate" && chosen() && unavailable(chosen(), targetFor(chosen()))))) {
        setInspector(true);
      }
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
    $("review-view-card").addEventListener("click", () => {
      if (receipt) reviewInbox.open(receipt.cardId);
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

const reviewInbox = (() => {
  const states = {
    draft: "草稿", pending: "待处理", working: "处理中", needsEvidence: "待补证",
    recheck: "待复验", confirmed: "已确认"
  };
  const reasons = {
    COMPARABLE: "复验条件与原始现场一致，可人工对比。",
    BASELINE_BOUND: "已关联原始失败记录", BASELINE_REQUIRED: "缺少原始失败记录",
    BASELINE_CHANGED: "原始失败记录已变化", INVALID_BASELINE: "原始记录缺少有效的失败断言",
    REGRESSION_CLEARED: "本次复测通过原失败断言", RERUN_PASSED: "复测通过",
    ENV_CHANGED: "设备或系统环境与原卡不一致", EXECUTION_CHANGED: "运行条件与原卡不一致",
    BUILD_CHANGED: "构建条件与原卡不一致", DEVICE_CHANGED: "设备与原卡不一致",
    TARGET_CHANGED: "目标应用与原卡不一致", SCENARIO_CHANGED: "复验场景与原卡不一致",
    SPEC_CHANGED: "复验步骤或断言已变化", STEP_CHANGED: "复验步骤与原卡不一致",
    ACCOUNT_CHANGED: "复验账号与原卡不一致", ACCOUNT_MISMATCH: "复验账号与原卡不一致",
    ACCOUNT_UNVERIFIED: "缺少可核对的账号证据",
    ACCOUNT_UNKNOWN: "缺少可核对的账号证据", IDENTITY_CHANGED: "运行身份与原卡不一致",
    INVALID_IDENTITY: "运行身份无法核对", APP_UNCHANGED: "复验构建与原构建相同",
    ORIGINAL_BUILD_MISMATCH: "失败复现与原构建不一致", ORIGINAL_BUILD_UNAVAILABLE: "缺少原构建证据",
    INVALID_PROVENANCE: "构建来源无法核对", STALE_SOURCE: "复验后工作区源码已变化",
    STALE_RUN: "复验早于原始失败证据", RUN_NOT_FOUND: "找不到运行记录",
    RUN_INCOMPLETE: "运行未完成", PARENT_NOT_COMPLETE: "原始运行尚未完成",
    INCOMPLETE_EVIDENCE: "证据不完整", MISSING_EVIDENCE: "缺少复验证据",
    INVALID_EVIDENCE: "复验证据无法核对", INVALID_ARTIFACT: "运行产物无法核对",
    IMAGE_MISSING: "缺少复验截图", RUNTIME_UNAVAILABLE: "缺少运行状态",
    ACTIONS_CHANGED: "复验动作序列与原卡不一致", ACTION_UNSUPPORTED: "动作序列包含暂不支持的动作",
    BUILD_UNAVAILABLE: "缺少复验构建证据", BUILD_UNCHANGED: "复验构建与原构建相同",
    DEBUGGER_UNCLEAN: "调试器状态影响了复验条件", FRAME_CHANGED: "截图尺寸或坐标系发生变化",
    FRAME_UNVERIFIED: "截图与运行状态无法对齐", INVALID_CAPTURE_TIME: "截图时间无法核对",
    PROCESS_NOT_FRESH: "复验进程缺少新启动记录", PROCESS_UNCHANGED: "复验仍在原进程中运行",
    ROUTE_CHANGED: "复验页面与原卡不一致", SOURCE_UNCHANGED: "复验源码与原构建相同",
    TARGET_UNAVAILABLE: "缺少可核对的目标应用信息", TIMELINE_INCIDENT: "复验时间线包含故障事件",
    TIMELINE_INCOMPLETE: "时间线缺少可核对的动作记录",
    UNSUPPORTED_SCENARIO: "场景暂不支持自动复验", INVALID_SCENARIO: "复验场景无效",
    UI_ASSERTION: "界面断言失败", ASSERTION_FAILED: "断言失败",
    ACCOUNT_UNAVAILABLE: "缺少可核对的测试账号记录", SCENARIO_REQUIRED: "请关联原始测试场景",
    FRAME_REQUIRED: "缺少可核对的复验画面", RUN_REQUIRED: "请补充关联的复测报告",
    HUMAN_CONFIRMED: "提出人已确认", HUMAN_REOPENED: "提出人已重开"
  };
  const events = {
    saved: "保存草稿", submitted: "加入上下文", claimed: "开始处理", assigned: "开始处理",
    baseline: "关联原始失败记录", verified: "回填复验", verification: "回填复验",
    needsEvidence: "记录缺失证据", recheck: "提交人工复验",
    confirmed: "人工确认", reopened: "重新打开"
  };
  const phase = {fresh: "已更新", stale: "已过期", available: "已采集", unavailable: "未采集",
    connected: "已连接", disconnected: "已断开", unknown: "未知", running: "运行中",
    stopped: "已暂停", exited: "已退出", detached: "未附加", error: "出错",
    "signed-in": "已登录", "signed-out": "未登录", expired: "已过期"};
  const consistency = {sameTurn: "截图和控件同步", verifiedWindow: "时间窗口内已核对", imageOnly: "仅截图"};
  const shapes = {point: "点选", rect: "矩形选区", lasso: "套索选区"};
  const platforms = {ios: "iOS", android: "Android"};
  const traceLabels = {
    "runtime.baseline": "应用状态基线", "runtime.changed": "应用状态变化", "runtime.log": "结构化日志",
    "runtime.gap": "运行状态缺口", "runtime.log-gap": "结构化日志缺口", "runtime.process-changed": "应用进程切换",
    "debugger.stopped": "调试器暂停", "debugger.running": "调试器恢复", "incident.frozen": "冻结故障窗口",
    "incident.confirmed": "确认崩溃", lifecycle: "会话状态变化"
  };
  const actionLabels = {tap: "点按控件", tapPoint: "点按画面", swipe: "滑动", runtime: "RuntimeKit",
    gallery: "导入相册", gatt: "虚拟 GATT", pencil: "画笔", source: "媒体输入", snapshot: "读取界面"};
  const mutations = {
    submit: {label: "加入上下文", title: "提交这张草稿？", description: "Agent 可在项目走查队列中读取此卡片。", result: "走查卡已加入上下文。"},
    discard: {label: "丢弃草稿", title: "丢弃这张草稿？", description: "草稿及其本地截图将被删除。", result: "草稿已丢弃。"},
    confirm: {label: "确认已修复", title: "确认这张卡已修复？", description: "请确认复验结果符合预期。确认后，卡片将进入「已确认」。", result: "已确认修复。"},
    reopen: {label: "重新打开", title: "重新打开这张卡？", description: "卡片将回到「待处理」，保留本次和此前的复验结果。", result: "走查卡已重新打开。"}
  };
  const format = new Intl.DateTimeFormat("zh-CN", {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false
  });
  const responsive = matchMedia("(max-width: 710px)");
  const verificationVariant = /^verification-[1-9][0-9]{0,15}$/;
  const pageSize = 24;
  let rows = [];
  let hasMore = false;
  let listFetch;
  let detailFetch;
  let activeCard;
  let detailVisible = false;
  let mutation;
  let retryMutation;
  let resetPreview;
  let listError = "";

  const dialog = () => $("review-inbox");
  const lookup = (table, key, fallback = "") => Object.hasOwn(table, key) ? table[key] : fallback;
  const value = (input, fallback = "未知") =>
    (typeof input === "string" && input.trim()) || Number.isFinite(input) ? String(input) : fallback;
  const reason = code => lookup(reasons, code, value(code, ""));
  const stateLabel = state => lookup(states, state, "状态未知");
  const time = at => Number.isFinite(at) && at > 0 && at <= 8.64e15 ? format.format(at) : "";
  const number = card => "#" + String(card.number).padStart(3, "0");
  const make = (tag, css, content) => {
    const node = document.createElement(tag);
    if (css) node.className = css;
    if (content !== undefined) node.textContent = content;
    return node;
  };
  const button = (label, css) => {
    const ctl = make("button", css, label);
    ctl.type = "button";
    return ctl;
  };
  const chip = (label, tone) => {
    const badge = make("span", "review-inbox-chip", label);
    badge.dataset.tone = tone;
    return badge;
  };
  const goodCard = card => sessionId.test(card?.cardId) && Number.isSafeInteger(card.number) &&
    card.number > 0 && Object.hasOwn(states, card.state);
  const hint = content => make("p", "review-inbox-hint", content);

  function message(line = "", tone = "") {
    $("review-inbox-message").dataset.tone = tone;
    showText("review-inbox-message", line);
  }

  function listMessage(line, tone = "") {
    $("review-inbox-list-status").dataset.tone = tone;
    showText("review-inbox-list-status", line);
  }

  function queryCardId() {
    const query = $("review-inbox-query").value.trim();
    return /^(?:touchrig:\/\/review\/)?([a-f0-9]{32})$/.exec(query)?.[1];
  }

  function updateRows() {
    const spelling = $("review-inbox-query").value.trim().toLowerCase();
    const selectedFilter = $("review-inbox-filter").value;
    const visible = rows.filter(card => (!selectedFilter || card.state === selectedFilter) &&
      (!spelling || [card.expected, card.scenario, stateLabel(card.state), card.cardId, card.ref, number(card),
        String(card.number), "#" + card.number].some(field => typeof field === "string" && field.toLowerCase().includes(spelling))));
    const list = $("review-inbox-list");
    const focusedId = list.contains(document.activeElement) ? document.activeElement.dataset.cardId : "";
    list.replaceChildren(...visible.map(card => {
      const item = make("li");
      const select = button("", "review-inbox-row");
      select.dataset.cardId = card.cardId;
      if (activeCard?.cardId === card.cardId) select.setAttribute("aria-current", "true");
      const top = make("span", "review-inbox-row-top");
      top.append(make("strong", "review-inbox-number", number(card)), chip(stateLabel(card.state), card.state));
      const meta = [value(card.scenario, ""), lookup(platforms, card.platform), time(card.updatedAt)].filter(Boolean);
      select.append(top, make("span", "review-inbox-row-title", value(card.expected, "未填写预期")),
        make("span", "review-inbox-row-meta", meta.join(" · ")));
      select.addEventListener("click", () => selectCard(card.cardId));
      item.append(select);
      return item;
    }));
    if (focusedId) list.querySelector('[data-card-id="' + focusedId + '"]')?.focus({preventScroll: true});
    $("review-inbox-more").hidden = !hasMore;
    $("review-inbox-more").disabled = Boolean(listFetch);
    $("review-inbox-reload").disabled = Boolean(listFetch);
    $("review-inbox-find").hidden = !queryCardId();
    if (listError) listMessage(listError, "error");
    else if (listFetch) listMessage("正在加载卡片…");
    else if (visible.length) listMessage("");
    else if (spelling) listMessage(hasMore ? "当前列表没有匹配项。可加载更早的卡片。" : "没有匹配的卡片。");
    else listMessage(selectedFilter ? "此状态下没有走查卡。" : "还没有走查卡。可在画布圈选问题并写下预期。");
  }

  async function loadRows(older = false) {
    const filter = $("review-inbox-filter").value;
    const before = older ? rows.at(-1)?.number : undefined;
    if (older && (!hasMore || !before)) return;
    const job = {};
    listFetch = job;
    listError = "";
    updateRows();
    try {
      const result = await api("review_list", {limit: pageSize, ...(filter ? {state: filter} : {}), ...(before ? {before} : {})});
      if (listFetch !== job || !dialog().open) return;
      if (!Array.isArray(result.cards)) throw new Error();
      const previous = older ? rows : [];
      rows = previous.concat(result.cards.filter(goodCard).filter(card => !previous.some(row => row.cardId === card.cardId)));
      hasMore = result.hasMore === true && rows.length > previous.length;
    } catch {
      if (listFetch !== job || !dialog().open) return;
      listError = "暂时无法读取项目卡片。连接本地服务后可刷新重试。";
    } finally {
      if (listFetch === job) {
        listFetch = null;
        updateRows();
      }
    }
  }

  function showDetail(on) {
    detailVisible = on;
    const single = responsive.matches;
    $("review-inbox-list-pane").hidden = single && on;
    $("review-inbox-detail-pane").hidden = single && !on;
    $("review-inbox-back").hidden = !single || !on;
  }

  function emptyDetail() {
    const start = make("div", "review-inbox-empty");
    const art = make("span", "review-inbox-icon");
    art.innerHTML = icon("review-cards");
    start.append(art, make("h3", "", "选择一张走查卡"), hint("查看原始现场、复验证据与处理记录。"));
    $("review-inbox-content").replaceChildren(start);
  }

  async function selectCard(cardId, {keepFocus = false, status = ""} = {}) {
    if (!sessionId.test(cardId)) return;
    resetPreview?.();
    resetPreview = null;
    const job = {};
    detailFetch = job;
    const focusedRow = $("review-inbox-list").contains(document.activeElement);
    $("review-inbox-content").replaceChildren();
    activeCard = null;
    showDetail(true);
    if (!keepFocus && responsive.matches) $("review-inbox-back").focus();
    message("正在打开卡片…");
    try {
      const {card} = await api("review_show", {cardId});
      if (detailFetch !== job || !dialog().open) return;
      if (!goodCard(card) || card.cardId !== cardId || !Number.isSafeInteger(card.revision)) throw new Error();
      activeCard = card;
      renderDetail(card);
      updateRows();
      message(status);
      if (!keepFocus && (focusedRow || detailVisible)) $("review-inbox-card-title").focus({preventScroll: true});
    } catch (error) {
      if (detailFetch !== job || !dialog().open) return;
      activeCard = null;
      const retry = button("重新打开卡片", "secondary");
      retry.addEventListener("click", () => selectCard(cardId));
      $("review-inbox-content").replaceChildren(retry);
      message(error.code === "REVIEW_NOT_FOUND" ? "项目中找不到此卡片。" : "暂时无法读取卡片，请检查本地连接后重试。", "error");
      updateRows();
    }
  }

  function section(title) {
    const block = make("section", "review-detail-section");
    block.append(make("h4", "", title));
    return block;
  }

  function fields(data) {
    const dl = make("dl", "review-inbox-fields");
    for (const [label, entry] of data) {
      const row = make("div");
      row.append(make("dt", "", label), make("dd", "", value(entry)));
      dl.append(row);
    }
    return dl;
  }

  function coordinates(selection) {
    const {coordinates: point, bounds} = selection;
    const unit = value(point?.unit, "");
    const rounded = input => Math.round(input * 10) / 10;
    if (selection.kind !== "point" && Array.isArray(bounds) && bounds.length === 4 && bounds.every(Number.isFinite)) {
      const [x, y, endX, endY] = bounds.map(rounded);
      return `(${x}, ${y}) → (${endX}, ${endY}) ${unit}`.trim();
    }
    if (Number.isFinite(point?.x) && Number.isFinite(point.y)) {
      return `(${rounded(point.x)}, ${rounded(point.y)}) ${unit}`.trim();
    }
    return "";
  }

  function buildFields(build = {}, device = {}) {
    const type = value(device.name || device.model || device.serial || build.deviceType, "");
    const platform = lookup(platforms, device.platform);
    return [
      ["设备", [platform, type].filter(Boolean).join(" · ")],
      ["应用", device.bundleId || device.package || device.app?.scheme],
      ["构建配置", build.configuration || build.versionName],
      ["系统运行环境", build.runtime || device.runtime],
      ["构建标识", build.appDigest || build.buildId || build.build],
      ["源码标识", build.sourceDigest]
    ];
  }

  function runtimeFields(runtime = {}) {
    const age = Number.isFinite(runtime.ageMs) && runtime.ageMs >= 0 ? `${Math.round(runtime.ageMs)} ms` : "";
    const status = lookup(phase, runtime.state, value(runtime.state, ""));
    const freshness = lookup(phase, runtime.freshness, value(runtime.freshness, ""));
    return [
      ["状态", [status, freshness, age].filter(Boolean).join(" · ")],
      ["应用路由", typeof runtime.route === "object" ? runtime.route?.id : runtime.route],
      ["登录状态", lookup(phase, runtime.login?.status)],
      ["截图关联", runtime.aligned === true ? "采集前后状态一致" : runtime.aligned === false ? "未能与截图对齐" : ""]
    ];
  }

  function controlName(item) {
    return [item?.label, item?.identifier, item?.class].filter(field => typeof field === "string" && field).join(" · ");
  }

  function originalContext(card) {
    const block = section("原始现场");
    const selection = card.selection || {};
    const scenario = card.scenario || {};
    const context = card.context || {};
    const grid = make("div", "review-origin-grid");
    const build = make("div");
    build.append(make("h5", "", "设备与构建"), fields(buildFields(card.build || {}, card.device || {})));
    const capture = make("div");
    capture.append(make("h5", "", "步骤与选区"), fields([
      ["场景", scenario.name], ["已执行步骤", card.step ?? context.timeline?.step],
      ["场景总步数", scenario.stepCount], ["冻结时间", time(card.frame?.capturedAt)],
      ["设备坐标", coordinates(selection)], ["选区形状", lookup(shapes, selection.kind)],
      ["命中控件", controlName(selection.hit)]
    ]));
    if (Array.isArray(selection.hierarchy) && selection.hierarchy.length) {
      capture.append(fields([["控件层级", selection.hierarchy.map(controlName).filter(Boolean).join(" › ")]]));
    }
    const captureMeta = [lookup(consistency, card.frame?.consistency), card.frame?.truncated ? "控件采集不完整" : ""].filter(Boolean);
    if (captureMeta.length) capture.append(hint(captureMeta.join(" · ")));
    grid.append(build, capture);
    block.append(grid);
    return block;
  }

  function recordedTrace(context = {}) {
    const block = section("运行状态与时间线");
    const grid = make("div", "review-origin-grid");
    const runtime = make("div");
    const state = context.runtime || {};
    runtime.append(make("h5", "", "RuntimeKit"), fields(runtimeFields(state)));
    const storage = Object.entries(state.storage || {}).filter(([, data]) => typeof data === "boolean" || Number.isFinite(data));
    const network = Object.entries(state.network || {}).map(([key, data]) =>
      [key, `命中 ${value(data?.hits)} / 未命中 ${value(data?.misses)}`]);
    if (storage.length || network.length) {
      const toggle = make("details");
      toggle.append(make("summary", "", "存储与请求计数"),
        fields([...storage.map(([key, data]) => [key, String(data)]), ...network]));
      runtime.append(toggle);
    }
    const trace = make("div");
    trace.append(make("h5", "", "已捕获动作与事件"));
    const timeline = context.timeline || {};
    const rows = Array.isArray(timeline.events) ? timeline.events : [];
    const caveats = [timeline.gap ? "存在采集缺口" : "", timeline.truncated ? "仅保留最近事件" : ""].filter(Boolean);
    if (caveats.length) trace.append(hint(caveats.join(" · ")));
    if (!rows.length) trace.append(hint("没有采集到动作或运行事件。"));
    else {
      const toggle = make("details");
      toggle.append(make("summary", "", `展开 ${rows.length} 条事件`));
      const traceList = make("ol", "review-inbox-records");
      for (const event of rows) {
        if (!event) continue;
        const title = event.kind === "action.started" ? lookup(actionLabels, event.action, value(event.action, "开始动作")) :
          event.kind === "action.finished" ? (event.ok ? "动作完成" : "动作失败") : lookup(traceLabels, event.kind, value(event.kind, "事件"));
        const summary = [title, event.kind === "action.started" ? value(event.args?.target || event.args?.resourceId || event.args?.operation, "") : "",
          event.code ? reason(event.code) : ""].filter(Boolean).join(" · ");
        traceList.append(make("li", "", summary));
      }
      toggle.append(traceList);
      trace.append(toggle);
    }
    if (timeline.incident?.reason || context.debugger?.state) {
      trace.append(fields([
        ["故障窗口", reason(timeline.incident?.reason)],
        ["调试器", lookup(phase, context.debugger?.state, value(context.debugger?.state, ""))]
      ]));
    }
    grid.append(runtime, trace);
    block.append(grid);
    return block;
  }

  function imageTile(label, description) {
    const figure = make("figure", "review-image-tile");
    const caption = make("figcaption", "", label);
    const surface = make("div", "review-image-surface");
    const placeholder = make("p", "", description);
    surface.append(placeholder);
    figure.append(caption, surface);
    return {figure, placeholder, surface, label};
  }

  function selectionCrop(card) {
    const {width, height} = card.frame || {};
    const {bounds, coordinates} = card.selection || {};
    if (!Number.isFinite(width) || width <= 0 || !Number.isFinite(height) || height <= 0) return null;
    // For a point inside a real button, compare the entire button and its text.
    const control = card.selection?.kind === "point" ? card.selection?.hit?.bounds : null;
    const useControl = Array.isArray(control) && control[2] - control[0] <= width &&
      control[3] - control[1] <= height * .35;
    const box = useControl ? control : Array.isArray(bounds) ? bounds :
      [coordinates?.x, coordinates?.y, coordinates?.x, coordinates?.y];
    if (box.length !== 4 || !box.every(Number.isFinite)) return null;
    const [left, top, right, bottom] = box;
    if (left < 0 || top < 0 || right > width || bottom > height || right < left || bottom < top) return null;

    const spanX = (right - left) / width, spanY = (bottom - top) / height;
    const cropWidth = Math.min(1, Math.max(.32, spanX + .08, spanY * height / width * .65));
    const cropHeight = Math.min(1, Math.max(.12, spanY + .04, cropWidth * width / height / 2.25));
    if (cropWidth === 1 && cropHeight === 1) return null;
    return {
      width: cropWidth,
      height: cropHeight,
      left: reduce((left + right) / (2 * width) - cropWidth / 2, 0, 1 - cropWidth),
      top: reduce((top + bottom) / (2 * height) - cropHeight / 2, 0, 1 - cropHeight),
      ratio: width / height
    };
  }

  function comparison(card, verification) {
    const block = section("前后对比");
    const pair = make("div", "review-image-pair");
    pair.id = "review-inbox-image-pair";
    const crop = selectionCrop(card);
    const original = imageTile("原始现场 · 已标记", "截图已隐藏");
    const afterVariant = verification?.imageVariant;
    const hasAfter = verificationVariant.test(afterVariant);
    const after = imageTile("复验画面", hasAfter ? "截图已隐藏" : "缺少复验截图");
    if (!hasAfter) after.figure.dataset.missing = "true";
    pair.append(original.figure, after.figure);

    const controls = make("div", "review-preview-controls");
    const preview = button("预览本地截图", "secondary");
    preview.id = "review-inbox-preview";
    preview.setAttribute("aria-pressed", "false");
    const zoom = button("放大选区", "secondary");
    zoom.id = "review-inbox-zoom";
    zoom.hidden = true;
    zoom.setAttribute("aria-controls", pair.id);
    const description = make("span", "review-inbox-hint", "截图可能包含应用中的私人信息。");
    const status = make("p", "review-sr-only");
    status.setAttribute("role", "status");
    const clean = button("查看原图", "secondary");
    clean.id = "review-inbox-original";
    clean.hidden = true;
    clean.setAttribute("aria-controls", pair.id);
    controls.append(preview, zoom, clean, description);
    block.append(controls, pair, status);
    let showing = null;

    function setZoom(zoomed) {
      pair.dataset.zoomed = String(zoomed);
      zoom.textContent = zoomed ? "查看全图" : "放大选区";
    }

    if (crop) {
      pair.style.setProperty("--review-crop-ratio", crop.ratio * crop.width / crop.height);
      pair.style.setProperty("--review-crop-width", `${100 / crop.width}%`);
      pair.style.setProperty("--review-crop-height", `${100 / crop.height}%`);
      pair.style.setProperty("--review-crop-left", `${-100 * crop.left / crop.width}%`);
      pair.style.setProperty("--review-crop-top", `${-100 * crop.top / crop.height}%`);
    }

    function hide() {
      showing = null;
      clean.hidden = true;
      clean.disabled = false;
      clean.textContent = "查看原图";
      original.label = "原始现场 · 已标记";
      original.figure.querySelector("figcaption").textContent = original.label;
      setZoom(false);
      zoom.hidden = true;
      for (const tile of [original, after]) {
        tile.surface.replaceChildren(tile.placeholder);
        tile.placeholder.textContent = tile === original || hasAfter ? "截图已隐藏" : "缺少复验截图";
      }
      after.figure.dataset.missing = String(!hasAfter);
      preview.textContent = "预览本地截图";
      preview.setAttribute("aria-pressed", "false");
      status.textContent = "";
    }
    resetPreview = hide;

    async function load(tile, variant, job) {
      tile.placeholder.textContent = "正在读取截图…";
      try {
        const result = await api("review_image", {cardId: card.cardId, variant, allowPreview: true});
        if (showing !== job || !block.isConnected || document.hidden) return;
        if (result.variant !== variant || !["image/png", "image/jpeg"].includes(result.mimeType) ||
            typeof result.data !== "string" || !/^[A-Za-z0-9+/]+={0,2}$/.test(result.data)) throw new Error();
        const img = new Image();
        img.alt = tile.label;
        img.draggable = false;
        img.src = `data:${result.mimeType};base64,${result.data}`;
        await img.decode();
        if (showing !== job || !block.isConnected || document.hidden) return;
        const viewport = make("div", "review-image-viewport");
        viewport.append(img);
        tile.surface.replaceChildren(viewport);
        return img;
      } catch {
        if (showing === job && block.isConnected) tile.placeholder.textContent = "截图不可用";
      }
    }

    async function show(result, focus = false) {
      hide();
      const variant = result?.imageVariant;
      const compareAfter = verificationVariant.test(variant);
      after.figure.dataset.missing = String(!compareAfter);
      after.placeholder.textContent = compareAfter ? "截图已隐藏" : "缺少复验截图";
      const job = {};
      showing = job;
      preview.textContent = "隐藏截图";
      preview.setAttribute("aria-pressed", "true");
      if (focus) preview.focus();
      const pictures = await Promise.all([load(original, "marked", job), compareAfter && load(after, variant, job)]);
      if (showing === job) {
        clean.hidden = !pictures[0];
        zoom.hidden = !crop || !pictures.every(img =>
          img && Math.abs(img.naturalWidth / img.naturalHeight / crop.ratio - 1) < .02);
        status.textContent = [original, after].map(tile =>
          tile.label + "，" + (tile.surface.querySelector("img") ? "已显示" : tile.placeholder.textContent)).join("。");
      }
    }

    preview.addEventListener("click", () => {
      if (showing) hide();
      else show(verification);
    });
    clean.addEventListener("click", async () => {
      const job = showing;
      if (!job || clean.disabled || clean.hidden) return;
      clean.disabled = true;
      const plain = !job.plain;
      const picture = await load(original, plain ? "original" : "marked", job);
      if (showing !== job) return;
      clean.disabled = false;
      if (!picture) {
        status.textContent = "未能切换原始截图。";
        return;
      }
      job.plain = plain;
      original.label = plain ? "原始现场 · 原图" : "原始现场 · 已标记";
      picture.alt = original.label;
      original.figure.querySelector("figcaption").textContent = original.label;
      clean.textContent = plain ? "显示标记" : "查看原图";
    });
    zoom.addEventListener("click", () => {
      if (zoom.hidden) return;
      const zoomed = pair.dataset.zoomed !== "true";
      setZoom(zoomed);
      status.textContent = zoomed ? "两张截图已放大至同一选区。" : "两张截图已恢复全图。";
    });
    return {block, show};
  }

  function runResult(result, title, show) {
    const item = make("div", "review-run-result");
    const top = make("div", "review-run-top");
    top.append(make("strong", "", title));
    if (typeof result.eligible === "boolean") {
      top.append(chip(result.eligible ? "证据符合复验条件" : "证据不足", result.eligible ? "recheck" : "needsEvidence"));
    }
    item.append(top);
    const note = [time(result.at), reason(result.reason)].filter(Boolean).join(" · ");
    if (note) item.append(hint(note));
    if (typeof result.note === "string" && result.note) item.append(make("p", "review-card-prose", result.note));
    const details = make("details");
    details.append(make("summary", "", "复验环境与运行状态"), fields([
      ...buildFields(result.build || {}, result.device || {}), ["步骤", result.step], ["运行编号", result.runId]
    ]));
    if (result.runtime) details.append(fields(runtimeFields(result.runtime)));
    item.append(details);
    if (show) {
      if (verificationVariant.test(result.imageVariant)) {
        const compare = button("预览这次对比", "text-button");
        compare.addEventListener("click", () => show(result, true));
        item.append(compare);
      } else item.append(chip("缺少复验截图", "needsEvidence"));
    }
    return item;
  }

  function outcomes(card, show) {
    const block = section("复验结果");
    if (card.verification) block.append(runResult(card.verification, "当前复验"));
    else block.append(hint("尚无当前复验结果。"));
    const attempts = Array.isArray(card.attempts) ? card.attempts : [];
    if (attempts.length) {
      const prior = make("details", "review-inbox-prior");
      prior.append(make("summary", "", `历次复验 · ${attempts.length} 次`));
      for (let index = attempts.length - 1; index >= 0; index--) {
        if (attempts[index]) prior.append(runResult(attempts[index], `第 ${index + 1} 次复验`, show));
      }
      block.append(prior);
    }
    if (card.baseline?.runId) {
      block.append(fields([["原始失败运行", card.baseline.runId], ["原失败步骤", card.baseline.step]]));
    }
    return block;
  }

  function history(card) {
    const block = section("处理记录");
    const log = make("ol", "review-inbox-records");
    const entries = Array.isArray(card.history) ? card.history : [];
    for (const entry of [...entries].reverse()) {
      if (!entry) continue;
      const row = make("li");
      const details = [time(entry.at), stateLabel(entry.state), reason(entry.reason)].filter(Boolean);
      row.append(make("strong", "", lookup(events, entry.event, value(entry.event, "状态更新"))), hint(details.join(" · ")));
      if (typeof entry.note === "string" && entry.note.trim()) row.append(make("p", "review-card-prose", entry.note));
      log.append(row);
    }
    block.append(log.children.length ? log : hint("暂无处理记录。"));
    return block;
  }

  function cardActions(card) {
    const section = make("section", "review-card-actions");
    section.setAttribute("aria-label", "卡片操作");
    const actions = make("div", "review-actions");
    const copy = button("复制卡片引用", "secondary");
    const ref = /^touchrig:\/\/review\/[a-f0-9]{32}$/.test(card.ref) ? card.ref : `touchrig://review/${card.cardId}`;
    copy.id = "review-inbox-copy";
    copy.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(ref);
        if (activeCard === card) message("已复制卡片引用。");
      } catch {
        if (activeCard !== card) return;
        link.hidden = false;
        link.focus();
        link.select();
        message("已选中引用，可以手动复制。");
      }
    });
    const link = make("input", "review-inbox-ref");
    link.readOnly = true;
    link.value = ref;
    link.setAttribute("aria-label", "卡片引用");
    link.hidden = true;

    const choices = card.state === "draft" ? ["submit", "discard"] :
      card.state === "recheck" ? (card.verification?.eligible === true ? ["confirm", "reopen"] : ["reopen"]) :
      ["needsEvidence", "confirmed"].includes(card.state) ? ["reopen"] : [];
    const note = make("textarea");
    note.id = "review-inbox-action-note";
    note.maxLength = 500;
    note.rows = 2;
    if (choices.includes("reopen")) {
      const toggle = make("details", "review-inbox-action-note");
      const label = make("label", "review-sr-only", "处理备注");
      label.htmlFor = note.id;
      toggle.append(make("summary", "", "添加处理备注（可选）"), label, note);
      section.append(toggle);
    }
    for (const name of choices) {
      const action = button(mutations[name].label, name === "confirm" || name === "submit" ? "primary" :
        name === "discard" ? "text-button review-discard-action" : "secondary");
      action.id = "review-inbox-" + name;
      action.addEventListener("click", () => change(card, name, note.value.trim(), actions));
      actions.append(action);
    }
    actions.append(copy);
    section.append(actions, link);
    return section;
  }

  function renderDetail(card) {
    const heading = make("header", "review-detail-header");
    const headline = make("div", "review-detail-headline");
    const title = make("h3", "", "走查卡 " + number(card));
    title.id = "review-inbox-card-title";
    title.tabIndex = -1;
    headline.append(title, chip(stateLabel(card.state), card.state));
    const created = time(card.createdAt);
    heading.append(headline);
    if (created) heading.append(hint("创建于 " + created));

    const expectation = make("section", "review-card-expectation");
    expectation.append(make("h4", "", "预期变化"), make("p", "review-card-prose", value(card.expected, "未填写预期")));
    const explanation = reason(card.reason || card.verification?.reason);
    if (explanation) {
      const callout = make("div", "review-card-reason");
      callout.dataset.state = card.state;
      callout.textContent = explanation;
      expectation.append(callout);
    }
    const content = $("review-inbox-content");
    const pictures = comparison(card, card.verification);
    content.replaceChildren(heading, expectation, cardActions(card), pictures.block, originalContext(card),
      recordedTrace(card.context || {}), outcomes(card, pictures.show), history(card));
    $("review-inbox-detail-pane").scrollTop = 0;
  }

  async function change(card, name, note, controls) {
    if (mutation || activeCard !== card) return;
    const action = mutations[name];
    const job = {};
    mutation = job;
    const buttons = [...controls.querySelectorAll("button")];
    buttons.forEach(ctl => { ctl.disabled = true; });
    try {
      if (!await confirmAction(action.title, action.description, action.label) || activeCard !== card) return;
      const input = {cardId: card.cardId, revision: card.revision};
      if (note && ["confirm", "reopen"].includes(name)) input.note = note;
      const fingerprint = JSON.stringify([name, input]);
      if (retryMutation?.fingerprint !== fingerprint) retryMutation = {fingerprint, requestId: freshId()};
      const {card: updated, discarded} = await api("review_" + name, {...input, requestId: retryMutation.requestId});
      if (mutation !== job || !dialog().open || activeCard !== card) return;
      if (name === "discard" ? discarded !== true : updated?.cardId !== card.cardId || !goodCard(updated)) throw new Error();
      retryMutation = null;
      if (name === "discard") {
        activeCard = null;
        resetPreview?.();
        resetPreview = null;
        rows = rows.filter(row => row.cardId !== card.cardId);
        updateRows();
        emptyDetail();
        showDetail(false);
        message(action.result);
        if (responsive.matches) $("review-inbox-query").focus();
      } else {
        rows = rows.map(row => row.cardId === updated.cardId ? updated : row);
        const outcome = name === "confirm" && updated.state !== "confirmed"
          ? "复验证据已变化，未确认修复。请检查并补充证据。" : action.result;
        await selectCard(card.cardId, {status: outcome});
      }
      if (dialog().open) loadRows();
    } catch (error) {
      if (mutation !== job || activeCard !== card) return;
      if (error.code === "REVIEW_CONFLICT") {
        retryMutation = null;
        await selectCard(card.cardId, {status: "卡片已更新。请核对最新状态后重新操作。"});
        loadRows();
      } else {
        message(lookup(reasons, error.code, "暂时无法完成操作，请刷新卡片后重试。"), "error");
      }
    } finally {
      if (mutation === job) mutation = null;
      buttons.forEach(ctl => { ctl.disabled = false; });
    }
  }

  function open(cardId) {
    if (dialog().open) return;
    text("review-inbox-project", projectInfo?.projectName || "本地工作区");
    emptyDetail();
    showDetail(false);
    dialog().showModal();
    $("review-inbox-query").focus();
    loadRows();
    if (cardId) selectCard(cardId);
  }

  function wire() {
    $("review-inbox-open").addEventListener("click", () => open());
    $("review-inbox-close").addEventListener("click", () => dialog().close());
    $("review-inbox-back").addEventListener("click", () => {
      resetPreview?.();
      showDetail(false);
      ($("review-inbox-list").querySelector('[aria-current="true"]') || $("review-inbox-query")).focus();
    });
    $("review-inbox-query").addEventListener("input", updateRows);
    $("review-inbox-search").addEventListener("submit", event => {
      event.preventDefault();
      const cardId = queryCardId() || $("review-inbox-list").querySelector("button")?.dataset.cardId;
      if (cardId) selectCard(cardId);
    });
    $("review-inbox-filter").addEventListener("change", () => {
      rows = [];
      hasMore = false;
      loadRows();
    });
    $("review-inbox-reload").addEventListener("click", () => {
      loadRows();
      if (activeCard && detailVisible) selectCard(activeCard.cardId, {keepFocus: true});
    });
    $("review-inbox-more").addEventListener("click", () => loadRows(true));
    responsive.addEventListener("change", () => { if (dialog().open) showDetail(detailVisible); });
    document.addEventListener("visibilitychange", () => { if (document.hidden) resetPreview?.(); });
    dialog().addEventListener("close", () => {
      resetPreview?.();
      resetPreview = null;
      detailFetch = listFetch = mutation = retryMutation = activeCard = null;
      rows = [];
      hasMore = false;
      listError = "";
      message();
      $("review-inbox-query").value = "";
      $("review-inbox-filter").value = "";
      $("review-inbox-list").replaceChildren();
      $("review-inbox-content").replaceChildren();
    });
  }

  return {wire, open};
})();
