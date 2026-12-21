"use strict";

// Only stable local references and positions go into the saved canvas. Device
// identifiers, screen captures and app targets live in this page's memory.
const inventory = (() => {
  const labels = { simulator: "iOS 模拟器", physical: "iOS 真机", android: "Android", avd: "Android 虚拟设备" };
  const order = ["android", "avd", "physical", "simulator"];
  const accepts = device => device && Object.hasOwn(labels, device.model);
  const states = {
    booted: "已启动", device: "在线", connected: "已连接", disconnected: "未连接",
    offline: "离线", unauthorized: "未授权", template: "可启动", unavailable: "不可用"
  };
  const devicesById = new Map();
  const busy = new Set();
  const watches = new Map();
  const lastPreview = new Map();
  const pendingSerials = new Set();
  const watchable = row => Boolean(online && row?.model === "android" &&
    row.kind === "emulator" && row.state === "device" &&
    sessionId.test(row.leaseId) && /^emulator-[0-9]{4}$/.test(row.serial));
  function stopWatch(device) {
    if (!device) return;
    if (watches.delete(device.key)) {
      delete device.still;
      delete device.watchFrame;
      delete device.message;
    }
  }
  function stopWatches() {
    for (const watch of watches.values()) stopWatch(watch.device);
  }
  function reconcileWatches() {
    let changed = false;
    for (const [key, watch] of watches) {
      const device = devices.find(d => d.key === key);
      const row = devicesById.get(key);
      if (device !== watch.device || document.hidden || !watchable(row) ||
          row.leaseId !== watch.leaseId || row.serial !== watch.serial) {
        stopWatch(watch.device);
        changed = true;
      }
    }
    return changed;
  }
  function watchTick() {
    if (reconcileWatches()) render();
    for (const [key, watch] of watches) {
      const now = Date.now();
      if (pendingSerials.size >= 2 || pendingSerials.has(watch.serial) || busy.has(key) ||
          review.holds(watch.device) || !screenVisible(watch.device) || now - (lastPreview.get(watch.serial) ?? 0) < 1000) continue;
      const revision = watch.revision;
      pendingSerials.add(watch.serial);
      lastPreview.set(watch.serial, now);
      api("android_preview", {serial: watch.serial, leaseId: watch.leaseId}, 20000)
        .then(image => {
          if (reconcileWatches()) render();
          if (watches.get(key) !== watch || revision !== watch.revision || !screenVisible(watch.device)) return;
          if (image.mimeType !== "image/png" || !image.data) throw new Error("预览格式无效");
          watch.device.still = "data:image/png;base64," + image.data;
          watch.device.watchFrame = true;
          render();
        }).catch(error => {
          if (watches.get(key) !== watch) return;
          stopWatch(watch.device);
          watch.device.issue = error.message;
          render();
        }).finally(() => {
          pendingSerials.delete(watch.serial);
        });
    }
  }
  function toggleWatch() {
    const device = chosen();
    if (!device || !accepts(device)) return;
    if (watches.has(device.key)) {
      stopWatch(device);
    } else {
      const row = devicesById.get(device.key);
      if (document.hidden || !watchable(row) || watches.size >= 2 || busy.has(device.key)) return;
      delete device.still;
      delete device.watchFrame;
      device.issue = device.message = "";
      watches.set(device.key, {device, serial: row.serial, leaseId: row.leaseId, revision: 0});
      watchTick();
    }
    render();
  }
  const translate = row => states[row.state] || "已发现";
  let refreshing, active;
  let runtimeRowsCurrent = false;
  let runtimeRead = null;
  let runtimeReading = false;
  let nextRuntimeRead = 0;
  function status(device) {
    const row = devicesById.get(device.key);
    if (!online || !row) return ["", "待刷新"];
    if (busy.has(device.key)) return ["starting", "处理中"];
    const on = ["booted", "device", "connected"].includes(row.state);
    return [on ? "running" : "", translate(row)];
  }
  function clear(device) {
    if (device) {
      stopWatch(device);
      delete device.watchFrame;
      delete device.still;
      delete device.nodes;
      delete device.pid;
      delete device.component;
      delete device.message;
      delete device.issue;
    }
  }
  function preview(device, entry) {
    const row = devicesById.get(device.key);
    const image = online && row && device.still;
    entry.art.hidden = true;
    entry.empty.hidden = Boolean(image);
    entry.img.hidden = !image;
    entry.badge.hidden = !image;
    entry.badge.textContent = device.watchFrame && watches.has(device.key) ? "自动刷新" : "单帧预览";
    if (image && entry.img.getAttribute("src") !== image) entry.img.src = image;
    if (!image) entry.img.removeAttribute("src");
    entry.empty.textContent = [labels[device.model], row?.version, status(device)[1]].filter(Boolean).join("\n");
  }
  function add(row) {
    $("catalog-dialog").close();
    const existing = devices.find(d => d.key === row.key);
    if (existing) {
      selectDevice(row.key);
      setInspector(true, existing);
      showDevice(existing);
    } else {
      addDevice({key: row.key, name: row.name.slice(0, 80), model: row.model, imported: true});
    }
  }
  function list(sources) {
    const body = $("catalog-body");
    body.replaceChildren();
    for (const model of order) {
      const heading = document.createElement("h3");
      heading.textContent = labels[model];
      body.append(heading);
      const rows = Array.from(devicesById.values()).filter(d => d.model === model);
      if (!rows.length) {
        const help = document.createElement("p");
        help.className = "hint";
        help.textContent = sources[model]?.available ? "没有可用设备" :
          ({android: "ADB 不可用，检查 Android SDK。", avd: "未发现 Android Emulator。",
            simulator: "无法读取模拟器，请检查 Xcode。", physical: "无法读取真机，请检查 CoreDevice。"})[model];
        body.append(help);
      }
      rows.sort((a, b) => Number(b.state === "booted") - Number(a.state === "booted"));
      for (const row of rows) {
        const button = document.createElement("button");
        const detail = document.createElement("span");
        button.type = "button";
        button.className = "catalog-item";
        button.textContent = [row.name, row.version].filter(Boolean).join(" · ");
        detail.textContent = translate(row) + " · " + row.key.slice(-5);
        button.append(detail);
        button.addEventListener("click", () => add(row));
        body.append(button);
      }
    }
  }
  async function load() {
    text("catalog-body", "正在读取本机设备…");
    $("catalog-refresh").disabled = true;
    $("attached-refresh").disabled = true;
    try {
      const response = await api("devices_list", {}, 75000);
      devicesById.clear();
      for (const row of response.devices) devicesById.set(row.key, row);
      runtimeRowsCurrent = true;
      if (runtimeRead?.state === "disconnected") runtimeRead = null;
      reconcileWatches();
      for (const device of devices.filter(accepts)) {
        const row = devicesById.get(device.key);
        if (!row || !["booted", "device", "connected"].includes(row.state)) clear(device);
      }
      list(response.sources);
      render();
    } catch (error) {
      runtimeRowsCurrent = false;
      stopWatches();
      render();
      text("catalog-body", error.message);
      say(error.message);
    } finally {
      $("catalog-refresh").disabled = false;
      $("attached-refresh").disabled = false;
    }
  }
  function refresh() {
    if (!refreshing) refreshing = load().finally(() => { refreshing = null; });
    return refreshing;
  }
  async function openDemo() {
    await refresh();
    const device = chosen();
    if (device && watchable(devicesById.get(device.key)) && !document.hidden) await perform("preview");
  }
  function runtimeStreams(row) {
    return runtimeRowsCurrent && Array.isArray(row?.runtimeStreams)
      ? row.runtimeStreams.filter(stream => typeof stream?.package === "string" &&
        /^[a-zA-Z0-9_.-]{1,255}$/.test(stream.package) && Object.hasOwn(runtimeStreamLabels, stream.state)) : [];
  }
  function renderRuntimeConnections(row, streams) {
    const section = $("attached-runtime");
    section.hidden = !online || row?.model !== "android" || row.state !== "device";
    const summaries = section.hidden ? [] : streams.map(stream => ({package: stream.package,
      state: stream.package === runtimeRead?.package && Object.hasOwn(runtimeStreamLabels, runtimeRead.state)
        ? runtimeRead.state : stream.state}));
    const list = $("attached-runtime-list");
    const signature = JSON.stringify(summaries);
    if (list.signature !== signature) {
      list.signature = signature;
      list.replaceChildren(...summaries.map(stream => {
        const item = document.createElement("li");
        const name = document.createElement("span");
        const status = document.createElement("span");
        name.textContent = stream.package;
        status.className = "connection-status";
        setRuntimeConnection(status, stream);
        item.append(name, status);
        return item;
      }));
    }
    showText("attached-runtime-empty", summaries.length ? "" : runtimeRowsCurrent ? "未检测到应用 SDK 连接。" : "刷新以读取应用 SDK 状态。");
  }
  function renderRuntimeSnapshot(available) {
    const live = $("attached-runtime-live");
    const snapshot = runtimeRead?.snapshot;
    const state = runtimeRead?.state || "choose";
    live.hidden = !available;
    live.dataset.state = state;
    $("attached-runtime-fields").hidden = !snapshot;
    text("attached-runtime-login", snapshot ? formatRuntimeLogin(snapshot.login) : "");
    text("attached-runtime-route", snapshot ? formatRuntimeRoute(snapshot.route) : "");
    const storage = $("attached-runtime-storage");
    renderRuntimeStorage(storage, snapshot?.storage);
    $("attached-runtime-storage-title").hidden = storage.hidden;
    const message = {
      waiting: "正在读取应用状态…", error: "暂时无法读取应用状态。", stale: "应用状态已过期。",
      disconnected: "应用 SDK 已断开。请刷新设备以重新确认连接。"
    }[state] || "";
    const note = $("attached-runtime-note");
    if (note.textContent !== message) note.textContent = message;
    note.hidden = !message;
  }

  const runtimeVisible = () => !document.hidden &&
    (!$("shell").classList.contains("collapsed") || !$("timeline-body").hidden);

  function syncRuntime(device) {
    const row = device && devicesById.get(device.key);
    const streams = runtimeStreams(row);
    const connected = new Map();
    if (runtimeVisible() && device === chosen() && watchable(row)) {
      for (const stream of streams) if (stream.connected === true && stream.state === "connected") {
        connected.set(stream.package, stream);
      }
    }
    const packages = [...connected.keys()];
    const select = $("attached-runtime-app");
    $("attached-runtime-app-label").hidden = packages.length < 2;
    const identity = packages.length ? JSON.stringify([device.key, row.serial, row.leaseId]) : "";
    const options = JSON.stringify([identity, packages]);
    if (options !== select.optionsSignature) {
      const previous = identity === select.targetIdentity && select.value;
      select.replaceChildren(new Option("请选择应用", ""), ...packages.map(name => new Option(name, name)));
      select.value = packages.length === 1 ? packages[0] : packages.includes(previous) ? previous : "";
      select.optionsSignature = options;
      select.targetIdentity = identity;
    }
    const app = connected.get(select.value);
    const key = app ? JSON.stringify([identity, app.package, app.processInstance]) : null;
    if ((runtimeRead?.key ?? null) !== key) runtimeRead = key ? {key, package: app.package, state: "waiting"} : null;
    renderRuntimeConnections(row, streams);
    renderRuntimeSnapshot(packages.length > 0);
    if (!app || runtimeRead.state === "disconnected" || runtimeReading || Date.now() < nextRuntimeRead) return;

    // Reuse Studio's normal inspector renders to pace this single read.
    const read = runtimeRead;
    const stillSelected = () => runtimeRead === read && chosen() === device && runtimeVisible() && online;
    runtimeReading = true;
    nextRuntimeRead = Date.now() + 1500;
    api("android_stream", {serial: row.serial, leaseId: row.leaseId, package: app.package, operation: "snapshot"}, 4000)
      .then(result => {
        if (!stillSelected()) return;
        read.snapshot = null;
        if (app.processInstance && result.processInstance !== app.processInstance) {
          read.state = "disconnected";
          return;
        }
        if (result.state === "stale" || result.state === "disconnected") {
          read.state = result.state;
          return;
        }
        if (result.connected !== true || result.freshness !== "fresh" || result.state !== "connected" ||
            typeof result.processInstance !== "string" || !sessionId.test(result.processInstance) ||
            !Number.isSafeInteger(result.seq) || result.seq < 0 || !result.snapshot ||
            (read.instance === result.processInstance && result.seq < read.seq)) {
          read.state = "error";
          return;
        }
        read.state = result.state;
        read.instance = result.processInstance;
        read.seq = result.seq;
        read.ageMs = Number.isFinite(result.ageMs) && result.ageMs >= 0 ? result.ageMs : null;
        read.sampledAt = Date.now();
        const {login, route, storage} = result.snapshot;
        read.snapshot = {login, route, storage};
      }).catch(() => {
        if (!stillSelected()) return;
        read.snapshot = null;
        read.state = "error";
      }).finally(() => {
        runtimeReading = false;
        if (!stillSelected()) return;
        const current = devicesById.get(device.key);
        renderRuntimeConnections(current, runtimeStreams(current));
        renderRuntimeSnapshot(true);
        renderTimeline();
      });
  }
  function evidenceTarget(device) {
    const row = device && devicesById.get(device.key);
    if (!watchable(row) || document.hidden) return null;
    const app = runtimeStreams(row).find(stream => stream.package === $("attached-runtime-app").value &&
      stream.connected === true && stream.state === "connected" && sessionId.test(stream.processInstance));
    if (!app || runtimeRead?.package !== app.package || runtimeRead.state === "disconnected") return null;
    const key = JSON.stringify([device.key, row.serial, row.leaseId, app.package, app.processInstance]);
    const ageMs = Number.isFinite(runtimeRead.ageMs) ? runtimeRead.ageMs + Date.now() - runtimeRead.sampledAt : null;
    return {key, action: "android_timeline", args: {serial: row.serial, leaseId: row.leaseId,
      package: app.package}, stream: {ageMs}};
  }
  function reviewTarget(device) {
    const row = devicesById.get(device.key);
    if (row?.model !== "android" || row.kind !== "emulator" || !sessionId.test(row.leaseId) ||
        !/^emulator-[0-9]{4}$/.test(row.serial)) return null;
    const component = device.component?.split("/")[0];
    const app = /^[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z][a-zA-Z0-9_]*)+$/.test(component) ? component : undefined;
    const args = {serial: row.serial, leaseId: row.leaseId, ...(app ? {package: app} : {})};
    return {key: JSON.stringify(args), args, permitted: true, available: watchable(row) && !busy.has(device.key),
      watching: Boolean(watches.has(device.key) && device.watchFrame)};
  }
  function refreshReviewPreview(device) {
    const watch = watches.get(device.key);
    if (!watch) return;
    watch.revision++;
    lastPreview.delete(watch.serial);
    watchTick();
  }
  function inspector(device) {
    const row = devicesById.get(device.key);
    const android = row?.model === "android";
    const physical = row?.model === "physical";
    const idle = !busy.has(device.key);
    const unavailable = !online || !row;
    text("attached-name", device.name);
    text("attached-kind", labels[device.model] + " · " + device.key.slice(-5));
    text("attached-info", row ? [translate(row), row.version, row.leaseId ? "本项目独占" : "",
      physical ? (row.paired ? "已配对" : "未配对") : ""].filter(Boolean).join(" · ") : "设备信息待刷新");
    syncRuntime(device);
    text("attached-hint", unavailable ? "刷新以连接设备。已有布局不会自动读取屏幕。" :
      ({physical: "只操作已安装的应用。仅可停止本项目启动的进程。", simulator: "只读取已启动设备的单帧画面。需要调试输入时，请从项目启动独立会话。",
        android: watchable(row) ? "整屏预览仅保留在本页。自动刷新每秒最多一次，切到后台即停止。" :
          "预览会读取整个屏幕，画面只在当前页面保留。", avd: "从已有配置启动独立副本，关机时丢弃更改。"})[row.model]);
    $("attached-controls").hidden = unavailable;
    $("attached-app").hidden = projectInfo?.mobileLabSeconds != null || (!physical && !android);
    $("attached-android").hidden = !android;
    $("attached-preview").hidden = !android && row?.model !== "simulator";
    const watching = watches.has(device.key);
    $("attached-watch").hidden = !watchable(row);
    $("attached-watch").setAttribute("aria-pressed", String(watching));
    text("attached-watch", watching ? "停止自动刷新" : "开启自动刷新");
    $("attached-clear").hidden = !device.still;
    $("attached-boot").hidden = row?.model !== "avd";
    $("attached-shutdown").hidden = projectInfo?.mobileLabSeconds != null || !row?.leaseId;
    $("attached-status").hidden = !physical;
    text("attached-label", android ? "Activity 组件" : "Bundle Identifier");
    const target = $("attached-target");
    if (active !== device.key) {
      active = device.key;
      target.value = device.component || "";
      target.placeholder = android ? "com.example.app/.MainActivity" : "com.example.app";
    }
    $("attached-targets").hidden = !device.nodes?.length;
    const ids = $("attached-select");
    if (ids.bound !== device.nodes) {
      ids.bound = device.nodes;
      const names = new Map();
      for (const id of device.nodes || []) {
        const name = id.split("/").pop();
        names.set(name, (names.get(name) || 0) + 1);
      }
      ids.replaceChildren(...(device.nodes || []).map(id => {
        const name = id.split("/").pop();
        const option = new Option(names.get(name) > 1 ? name + " · " + id.split(":")[0] : name, id);
        option.title = id;
        return option;
      }));
    }
    if (projectInfo?.mobileLabSeconds != null && watchable(row)) {
      text("attached-hint", "开启自动刷新后，读取可见控件，选择 loginButton 并点击。切到后台会停止刷新。");
    }
    const usable = idle && !unavailable && (!android || row.state === "device");
    for (const node of $("attached-controls").querySelectorAll("button,select,input")) node.disabled = !usable;
    $("attached-stop").disabled = !usable || (physical && !device.pid);
    $("attached-clear").disabled = !idle;
    $("attached-remove").disabled = !idle;
    $("attached-shutdown").disabled = !idle || unavailable;
    $("attached-preview").disabled = !usable || watching || (!android && row?.state !== "booted");
    $("attached-watch").disabled = !watching && (!usable || watches.size >= 2);
    text("attached-result", idle ? device.message || "" : "操作进行中…");
    showText("attached-error", device.issue);
  }
  async function perform(action) {
    const device = chosen();
    if (!accepts(device) || busy.has(device.key) || !online) return;
    const row = devicesById.get(device.key);
    if (!row) return;
    if (action === "shutdown") stopWatch(device);
    const identity = row.name + " · " + row.key.slice(-5);
    const physical = row.model === "physical";
    const android = row.model === "android";
    const component = device.component || "";
    const resourceId = $("attached-select").value;
    if (["start", "stop", "status"].includes(action) && !component) return say("请先填写目标应用。");
    if (!row.leaseId && (android || physical || action === "preview")) {
      const purpose = {preview: "读取设备的完整屏幕并在画布显示一帧。iOS 临时截图读取后即删除。", nodes: "读取当前屏幕上的控件标识。",
        tap: "点击控件 " + resourceId, status: "查询 " + component, start: "打开 " + component, stop: "停止 " + component};
      if (!await confirmAction("授权本次设备操作", identity + " · " + purpose[action], "允许一次")) return;
    }
    if (chosen() !== device || row !== devicesById.get(device.key)) return;
    const target = android ? { serial: row.serial, ...(row.leaseId ? {leaseId: row.leaseId} : {allowDevice: true}) }
      : {device: row.device, allowDevice: true};
    busy.add(device.key);
    device.issue = device.message = "";
    render();
    try {
      if (action === "boot") {
        const result = await api("android_emulator_start", {avd: row.avd}, 210000);
        await refresh();
        const started = Array.from(devicesById.values()).find(r => r.leaseId === result.leaseId);
        if (started) add(started);
        else device.message = "已启动，请刷新设备列表。";
      } else if (action === "shutdown") {
        if (!await confirmAction("回收本项目模拟器", "关闭该独立副本并丢弃其中的更改。", "回收")) return;
        await api("android_emulator_stop", {leaseId: row.leaseId}, 70000);
        clear(device);
        await refresh();
        device.message = "已回收";
      } else if (action === "preview") {
        const image = android ? await api("android_preview", target, 20000)
          : await api("devices_preview", {key: row.key, allowPreview: true}, 20000);
        if (image.mimeType !== "image/png" || !image.data) throw new Error("预览格式无效");
        if (!document.hidden && devices.includes(device) && row === devicesById.get(device.key)) {
          delete device.watchFrame;
          device.still = "data:image/png;base64," + image.data;
          device.message = "单帧预览 · " + image.width + " × " + image.height;
        }
      } else if (action === "nodes") {
        const result = await api("android_snapshot", target, 22000);
        const nodes = result.nodes.filter(n => n.enabled && n.resourceId);
        nodes.sort((a, b) => Number(Boolean(b.clickable)) - Number(Boolean(a.clickable)));
        device.nodes = [...new Set(nodes.map(n => n.resourceId))];
        device.message = "可用标识 " + device.nodes.length + " 个";
      } else if (action === "tap") {
        await api("android_tap", {...target, resourceId}, 22000);
        device.message = "已点击控件";
        delete device.nodes;
      } else if (physical) {
        const params = action === "stop" ? {pid: device.pid} : {bundleId: component};
        const result = await api("physical_" + action, {...target, ...params}, 70000);
        device.pid = result.pid && result.running ? result.pid : result.ownedPids?.[0];
        device.message = result.running ? "项目进程运行中" : result.installed === false ? "未安装" : "无项目进程";
      } else {
        if (action === "start") await api("android_start", {...target, component}, 52000);
        if (action === "stop") await api("android_stop", {...target, package: component.split("/")[0]}, 32000);
        device.message = action === "start" ? "应用已启动" : "应用已停止";
        delete device.nodes;
      }
    } catch (error) {
      device.issue = error.message;
    } finally {
      busy.delete(device.key);
      render();
    }
  }
  function wire(click) {
    click("add-attached", () => {
      dismissMenus();
      $("catalog-dialog").showModal();
      refresh();
    });
    click("catalog-refresh", refresh);
    click("attached-refresh", refresh);
    click("attached-remove", removeDevice);
    click("attached-watch", toggleWatch);
    $("attached-runtime-app").addEventListener("change", () => {
      syncRuntime(chosen());
      renderTimeline();
    });
    click("attached-clear", () => {
      const device = chosen();
      if (device) { stopWatch(device); delete device.still; delete device.watchFrame; device.message = ""; render(); }
    });
    $("attached-target").addEventListener("input", event => {
      const device = chosen();
      if (!accepts(device)) return;
      device.component = event.target.value.trim();
      delete device.pid;
      device.message = "";
      inspector(device);
    });
    for (const action of ["start", "stop", "status", "nodes", "tap", "boot", "shutdown", "preview"]) {
      click("attached-" + action, () => perform(action));
    }
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        stopWatches();
        for (const d of devices.filter(accepts)) delete d.still;
        render();
      }
    });
    window.addEventListener("pagehide", () => {
      stopWatches();
      render();
    });
    window.addEventListener("offline", () => { stopWatches(); render(); });
  }
  return {accepts, status, preview, inspector, wire, clear, stopWatches, watchTick, openDemo, syncRuntime, evidenceTarget,
    reviewTarget, refreshReviewPreview};
})();
