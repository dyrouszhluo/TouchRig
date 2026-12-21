"use strict";

function createStudioEvidence({api, onLegacy}) {
  const element = id => document.getElementById(id);
  const pageSize = 36;
  const refreshMs = 1800;
  const idPattern = /^[0-9a-f]{32}$/;
  const actionNames = {tapPoint: "点按画面", swipe: "滑动",
    tap: "点按控件", runtime: "RuntimeKit", gallery: "导入相册", source: "媒体输入", pencil: "画笔",
    gatt: "虚拟 GATT", snapshot: "读取界面", debug: "调试器", review: "走查", handoff: "交接",
    start: "启动应用", stop: "停止应用", install: "安装应用"
  };
  const operationNames = {perform: "注册动作", mock: "设置 Mock", reset: "重置", inspect: "读取"};
  const eventNames = {
    "runtime.baseline": "应用状态基线", "runtime.changed": "应用状态变化",
    "runtime.gap": "SDK 状态缺口", "runtime.log-gap": "结构化日志缺口",
    "runtime.disconnected": "SDK 连接中断",
    "runtime.process-changed": "应用进程切换", "runtime.log": "结构化日志",
    "debugger.stopped": "调试器已暂停", "debugger.running": "调试器已恢复",
    "debugger.attached": "调试器已附加", "debugger.detached": "调试器已分离",
    "debugger.exited": "调试目标退出", "debugger.attaching": "正在附加调试器",
    "debugger.error": "调试器出错", "debugger.native": "使用原生调试命令",
    "incident.frozen": "已冻结故障窗口", "incident.confirmed": "已确认崩溃"
  };
  const lifecycleNames = {
    starting: "正在启动", running: "会话运行中", stopping: "正在停止", stopped: "会话已停止",
    error: "会话出错", exited: "应用进程退出", disconnected: "SDK 断开",
    stale: "SDK 状态过期", connected: "SDK 已连接", reconnected: "SDK 已重连"
  };
  const debugNames = {
    detached: "未附加", attaching: "正在附加", running: "已附加 · 运行中",
    stopped: "已暂停", exited: "调试目标已退出", error: "调试器出错"
  };
  const disconnectReasons = {
    peerClosed: "对端关闭连接", ioError: "传输读写失败", protocol: "SDK 消息不符合协议", idleTimeout: "连接空闲超时"
  };
  const stopReasons = {
    pause: "手动暂停", breakpoint: "命中断点", exception: "异常停止", signal: "收到信号",
    step: "单步完成", entry: "入口暂停", goto: "跳转暂停",
    "function breakpoint": "命中函数断点", "data breakpoint": "命中数据断点",
    "instruction breakpoint": "命中指令断点"
  };
  const missingNames = {
    action: "动作起点", ui: "界面输入", route: "路由变化", login: "登录变化", storage: "存储字段",
    network: "请求计数", logs: "结构化日志", persistence: "写入结果", readback: "冷启动读回",
    debugger: "调试器停止事件", outcome: "动作结果"
  };
  const codeNames = {
    APP_CRASHED: "应用崩溃", APP_EXITED: "应用进程退出", PROCESS_EXITED: "应用进程退出",
    ASSERTION_FAILED: "断言失败", ANDROID_ASSERTION_FAILED: "断言失败",
    DEBUGGER_STOPPED: "调试器暂停", UNKNOWN: "原因未知"
  };
  const absoluteTime = new Intl.DateTimeFormat("zh-CN", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false
  });
  const label = (labels, key, fallback = "") => Object.hasOwn(labels, key) ? labels[key] : fallback;
  const show = (id, value) => {
    const node = element(id);
    if (node.textContent !== value) node.textContent = value;
    node.hidden = !value;
  };
  const make = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };
  const cursor = value => Number.isSafeInteger(value) && value >= 0 ? value : 0;
  const timeLabel = value => cursor(value) && value <= 8.64e15 ? absoluteTime.format(value) : "—";
  const age = ms => !Number.isFinite(ms) || ms < 0 ? "未知" : ms < 1000 ? "不足 1 秒" :
    ms < 60_000 ? Math.floor(ms / 1000) + " 秒前" : Math.floor(ms / 60_000) + " 分钟前";
  const failure = value => label(codeNames, value, typeof value === "string" ? value : "原因未知");
  const printed = value => value === null ? "未知" : typeof value === "boolean" ? (value ? "是" : "否") :
    typeof value === "number" || typeof value === "string" ? String(value) : "—";
  const now = () => Date.now();
  const snapshotAge = stream => Number.isFinite(stream?.observedAt)
    ? Math.max(0, now() - stream.observedAt * 1000) : stream?.ageMs;

  const rows = element("evidence-rows");
  const buttons = [...document.querySelectorAll("[data-evidence-view]")];
  let target, context, state, debugRead, debugSignature, renderedRows;

  function actionText(row) {
    const args = row.args || {};
    const name = label(actionNames, row.action, "动作");
    const operation = label(operationNames, args.operation, args.operation);
    return [name, operation, args.target || args.resourceId || args.name || args.endpoint, args.outcome]
      .filter(Boolean).join(" · ");
  }

  function deltaSummary(changes = {}) {
    const result = [];
    for (const [section, title] of [["route", "路由"], ["login", "登录"], ["storage", "存储"], ["network", "网络"]]) {
      for (const [key, delta] of Object.entries(changes[section] || {})) {
        if (section === "network") {
          const current = delta.after;
          result.push(current ? `${key} · 命中 ${current.hits} / 未命中 ${current.misses}` : `${key} · 已移除`);
        } else {
          const field = section === "storage" ? `${title} ${key}` : title;
          const before = Object.hasOwn(delta, "before") ? printed(delta.before) : "未观测";
          const after = Object.hasOwn(delta, "after") ? printed(delta.after) : "已移除";
          result.push(`${field} · ${before} → ${after}`);
        }
      }
    }
    return result.length > 3 ? [...result.slice(0, 3), `另有 ${result.length - 3} 项变化`] : result;
  }

  function rowDetails(row) {
    switch (row.kind) {
      case "action.started": return [actionText(row)];
      case "action.finished": return [row.ok ? "动作已完成" : "动作失败", row.ok ? "" : failure(row.code)];
      case "runtime.changed": return [eventNames[row.kind], ...deltaSummary(row.changes)];
      case "runtime.log": return [
        row.event || eventNames[row.kind], label({info: "信息", warning: "警告", error: "错误"}, row.level),
        row.endpoint || row.storageKey, Number.isFinite(row.latencyMs) ? `${row.latencyMs} ms` : "",
        typeof row.matched === "boolean" ? (row.matched ? "读回匹配" : "读回不匹配") : ""
      ];
      case "runtime.gap": return [eventNames[row.kind], row.fromSeq ? `缺少序号 ${row.fromSeq} 至 ${row.throughSeq}` : "SDK 重连期间存在未观测区间"];
      case "runtime.disconnected": return [
        eventNames[row.kind], label(disconnectReasons, row.reason, "断开原因未知"), row.awaitingReceipt ? "有请求尚未收到回执" : ""
      ];
      case "runtime.log-gap": return [eventNames[row.kind], `缺少日志 ${row.fromLogSeq} 至 ${row.throughLogSeq}`];
      case "debugger.stopped": return [eventNames[row.kind], label(stopReasons, row.reason, "暂停原因未知")];
      case "incident.frozen":
      case "incident.confirmed": return [eventNames[row.kind], failure(row.reason)];
      case "lifecycle": return [label(lifecycleNames, row.state, "会话状态变化"), row.code ? failure(row.code) : ""];
      default: return [label(eventNames, row.kind, "现场事件")];
    }
  }

  function buildRow(event, association, allowAction) {
    const row = make("li", "evidence-row");
    if (event.kind === "debugger.stopped") row.dataset.tone = "pause";
    else if (["runtime.gap", "runtime.log-gap", "runtime.disconnected", "incident.confirmed"].includes(event.kind) ||
        event.kind === "action.finished" && !event.ok) row.dataset.tone = "attention";
    const time = make("time", "", timeLabel(event.ts));
    const content = make("div", "evidence-row-content");
    const [headline, ...details] = rowDetails(event);
    const heading = make("div", "evidence-row-heading");
    if (allowAction && event.kind === "action.started" && idPattern.test(event.actionId)) {
      const action = make("button", "evidence-action", headline);
      action.type = "button";
      action.dataset.actionId = event.actionId;
      action.addEventListener("click", () => explain(event.actionId));
      heading.append(action);
    } else {
      heading.append(make("strong", "", headline));
    }
    if (association) heading.append(make("span", `evidence-association ${association}`,
      association === "explicit" ? "显式关联" : "时间推测"));
    content.append(heading);
    if (details.some(Boolean)) content.append(make("span", "evidence-row-subtitle", details.filter(Boolean).join(" · ")));
    row.append(time, content);
    return row;
  }

  function display() {
    const view = state?.view || "session";
    element("evidence-views").hidden = !target;
    for (const button of buttons) {
      const name = button.dataset.evidenceView;
      button.hidden = name === "session" && !context?.legacy;
      button.setAttribute("aria-pressed", String(name === view));
    }
    element("legacy-timeline").hidden = view !== "session" || !context?.legacy;
    element("evidence-panel").hidden = view === "session" && !!context?.legacy;
    if (view === "session") {
      show("evidence-status", !context?.legacy ? "选择已建立应用 SDK 连接的设备后查看现场证据。" : "");
      show("evidence-age", "");
      element("evidence-refresh").hidden = true;
      element("evidence-detail").hidden = true;
      element("evidence-more").hidden = true;
      rows.replaceChildren();
      renderedRows = null;
      return;
    }

    const detail = state.detail;
    const page = state[view];
    const incident = page?.incident;
    const status = detail ? detail.error || (detail.pending ? "正在关联证据…" : "") :
      page?.error || (page?.pending && !page.loaded ? "正在读取现场证据…" : "") ||
      (!context.online ? "本地连接已断开。" : "");
    const data = detail?.data;
    const gap = detail ? data?.gap : page?.gap;
    const diagnostics = [status, gap ? "记录有缺口" : "",
      !detail && page?.persistence === "unavailable" ? "检查点不可用" : ""].filter(Boolean);
    if (!detail && !diagnostics.length && page?.loaded && !page.events.length)
      diagnostics.push(view === "incident" ? "尚无已冻结的故障窗口。" : "暂无现场事件。");
    if (detail && data?.truncated) diagnostics.push("关联证据已截断。");
    show("evidence-status", diagnostics.join(" · "));
    element("evidence-status").dataset.tone = gap ? "attention" : "";
    element("evidence-refresh").hidden = !!detail;
    element("evidence-refresh").disabled = !context.online || !!page?.pending;
    const latest = page?.events?.[0];
    const streamAge = snapshotAge(context.stream);
    const summary = view === "incident" && incident
      ? `${failure(incident.reason)} · ${timeLabel(incident.since)}–${timeLabel(incident.ts)}`
      : latest ? `最近事件 ${age(now() - latest.ts)} · SDK ${age(streamAge)}` : "";
    show("evidence-age", summary);

    element("evidence-detail").hidden = !detail;
    if (detail) {
      show("evidence-detail-title", data?.action ? actionText(data.action) : "动作解释");
      show("evidence-detail-outcome", data?.action ? data.action.result ?
        (data.action.result.ok ? "动作已完成" : `动作失败 · ${failure(data.action.result.code)}`) :
        "动作结果未知" : "");
      const missing = Array.isArray(data?.missing) ? data.missing.map(key => label(missingNames, key)).filter(Boolean) : [];
      show("evidence-detail-missing", missing.length ? `缺少证据 · ${missing.join("、")}` : "");
    }
    element("evidence-more").hidden = !!detail || !page?.older;
    element("evidence-more").disabled = !!page?.pending || !context.online;

    const displayRows = detail ? data?.evidence : page?.events;
    if (renderedRows !== displayRows) {
      const focused = rows.contains(document.activeElement) && document.activeElement.dataset.actionId;
      rows.replaceChildren(...(Array.isArray(displayRows) ? displayRows.slice(0, pageSize).map(entry =>
        detail ? buildRow(entry.event, entry.association, false) : buildRow(entry, null, true)) : []));
      renderedRows = displayRows;
      if (focused) [...rows.querySelectorAll("button")].find(button => button.dataset.actionId === focused)?.focus({preventScroll: true});
    }
  }

  function query(operation, args) {
    return api(target.action, {...target.args, operation, ...args}, 4500);
  }

  async function readPage({older = false, force = false} = {}) {
    if (!target || !context.online || !context.open || state.view === "session" || state.detail) return;
    const selected = state;
    const view = state.view;
    const page = state[view];
    const stillSelected = () => state === selected && context.online && context.open && state.view === view;
    if (page.pending || !force && !page.finalRefresh && (page.browsing || now() < page.next ||
        page.loaded && (view === "incident" || !context.active))) return;
    page.pending = true;
    page.finalRefresh = false;
    page.error = "";
    page.next = now() + refreshMs;
    display();
    try {
      let after = older ? Math.max(0, page.events.at(-1).cursor - pageSize - 1) :
        Math.max(0, page.latest - pageSize);
      const operation = view === "incident" ? "incident" : "list";
      let result = await query(operation, {after, limit: pageSize});
      if (!stillSelected()) return;
      let source = view === "incident" ? result.incident : result;
      const latest = cursor(source?.latestCursor ?? source?.cursor);
      let gap = !!source?.gap;
      const tail = Math.max(cursor(source?.after), latest - pageSize, 0);
      if (!older && tail > after) {
        result = await query(operation, {after: tail, limit: pageSize});
        if (!stillSelected()) return;
        source = view === "incident" ? result.incident : result;
        gap ||= !!source?.gap;
        after = tail;
      }
      const earliest = cursor(source?.earliestCursor ?? (source?.after ?? 0) + 1);
      const events = Array.isArray(source?.events) ? source.events.slice(0, pageSize).reverse() : [];
      if (page.events.length !== events.length || page.events.some((row, n) => row.cursor !== events[n].cursor)) {
        page.events = events;
        rows.scrollTop = 0;
      }
      Object.assign(page, {latest: cursor(source?.latestCursor ?? source?.cursor),
        incident: view === "incident" ? source : null, persistence: result.persistence,
        older: events.length > 0 && events.at(-1).cursor > earliest,
        loaded: true, browsing: older, gap});
    } catch {
      if (stillSelected()) page.error = "暂时无法读取时间线。";
    } finally {
      page.pending = false;
      if (stillSelected()) display();
    }
  }

  async function explain(actionId) {
    if (!target || !context.open || !context.online || !idPattern.test(actionId)) return;
    const selected = state;
    const detail = {actionId, pending: true};
    state.detail = detail;
    display();
    element("evidence-back").focus({preventScroll: true});
    const stillSelected = () => state === selected && state.detail === detail && context.open && context.online;
    try {
      const data = await query("explain", {actionId});
      if (stillSelected() && data.actionId === actionId) {
        detail.data = data;
        if (Array.isArray(data.evidence) && data.evidence.length > pageSize) data.truncated = true;
      }
    } catch {
      if (stillSelected()) detail.error = "暂时无法解释这次动作。";
    } finally {
      if (stillSelected()) {
        detail.pending = false;
        display();
      }
    }
  }

  function renderDebugger(session) {
    const debug = session?.debugger;
    const provenance = session?.provenance;
    const verifiedCrash = session?.error?.code === "APP_CRASHED";
    const exited = session?.stage === "diagnose_exit" || session?.error?.code === "APP_EXITED";
    const paused = context.online && !verifiedCrash && !exited &&
      session?.state === "running" && debug?.state === "stopped";
    const canRead = paused && idPattern.test(debug.stopId);
    const key = canRead ? JSON.stringify([session.id, debug.stopId, session.runtimeStream?.processInstance]) : null;
    if (key !== (debugRead?.key ?? null)) debugRead = key ? {key, sessionId: session.id, stopId: debug.stopId} : null;
    element("debug-context").hidden = !session || !(debug || provenance || verifiedCrash || exited);
    const status = verifiedCrash ? "已确认崩溃" : exited ? "应用进程已退出" :
      session?.state === "stopped" ? "会话已停止" : session?.state === "error" ? "会话出错" :
      !context.online ? "本地连接已断开" :
      label(debugNames, debug?.state, debug ? "调试器状态未知" : "未附加");
    show("debug-state", status);
    element("debug-state").dataset.tone = verifiedCrash ? "attention" : paused ? "pause" : "";
    const reason = paused ? [label(stopReasons, debug.reason, "暂停原因未知"),
      Number.isSafeInteger(debug.threadId) ? `线程 ${debug.threadId}` : "",
      idPattern.test(debug.stopId) ? `停止 ID ${debug.stopId.slice(0, 8)}` : "",
      Number.isFinite(snapshotAge(session.runtimeStream)) ? `SDK 数据 ${age(snapshotAge(session.runtimeStream))}` : ""
    ].filter(Boolean).join(" · ") :
      exited && !verifiedCrash ? (session?.stage === "diagnose_exit" ? "正在核对崩溃报告。" : "崩溃证据未确认。") : "";
    show("debug-reason", reason);
    const facts = [];
    if (provenance) {
      facts.push(["构建记录", label({measured: "已记录", source_changed: "源码已变动", unavailable: "不可用"}, provenance.status, "未知")]);
      for (const [key, name] of [["sourceDigest", "源码"], ["appDigest", "应用"], ["envFingerprint", "环境"]]) {
        const value = provenance[key];
        if (typeof value === "string" && /^[0-9a-f]{8,64}$/.test(value)) facts.push([name, value.slice(0, 8)]);
      }
      if (provenance.deviceType) facts.push(["设备", provenance.deviceType]);
      if (provenance.runtime) facts.push(["系统", provenance.runtime]);
    }
    if (debug?.used || debug?.nativeCommandUsed) facts.push(["调试干预", debug.nativeCommandUsed ? "使用过原生调试命令" : "使用过调试器"]);
    const frames = debugRead?.frames || [];
    const signature = JSON.stringify([session?.id, debugRead?.key, facts, frames]);
    if (debugSignature !== signature) {
      debugSignature = signature;
      const list = element("debug-provenance");
      list.replaceChildren(...facts.map(([key, value]) => {
        const pair = make("div");
        pair.append(make("dt", "", key), make("dd", "", value));
        return pair;
      }));
      list.hidden = !facts.length;
      const stack = element("debug-stack");
      stack.replaceChildren(...frames.map(frame => {
        const row = make("li");
        row.append(make("strong", "", frame.name || "未知栈帧"));
        if (frame.path) row.append(make("code", "", frame.line ? `${frame.path}:${frame.line}` : frame.path));
        return row;
      }));
      stack.hidden = !frames.length;
    }
    const trigger = element("debug-stack-read");
    trigger.hidden = !canRead;
    trigger.disabled = !!debugRead?.pending;
    trigger.textContent = debugRead?.frames ? "重新读取调用栈" : "读取调用栈";
    show("debug-stack-status", debugRead?.error || (debugRead?.pending ? "正在读取调用栈…" :
      debugRead?.frames && !frames.length ? "没有可用的栈帧。" : ""));
  }

  async function loadStack() {
    const read = debugRead;
    if (!read || read.pending || !context.online) return;
    read.pending = true;
    read.error = "";
    renderDebugger(context.session);
    try {
      const result = await api("debug", {sessionId: read.sessionId, operation: "stack",
        params: {stopId: read.stopId, levels: 8}}, 5000);
      if (debugRead !== read) return;
      const actual = result.debugger || result;
      if (actual.stopId !== read.stopId || actual.state !== "stopped") {
        read.frames = null;
        read.error = "暂停位置已变化。";
      } else {
        read.frames = Array.isArray(result.frames) ? result.frames.slice(0, 8) : [];
      }
    } catch {
      if (debugRead === read) {
        read.frames = null;
        read.error = "暂时无法读取调用栈。";
      }
    } finally {
      if (debugRead === read) {
        read.pending = false;
        renderDebugger(context.session);
      }
    }
  }

  const emptyPage = () => ({events: [], next: 0, latest: 0});
  function sync(next) {
    const prior = context;
    context = next;
    const sameTarget = target?.key === next.target?.key;
    target = next.target;
    if (!sameTarget || !state || prior?.online !== next.online) {
      state = {view: target ? "live" : "session", live: emptyPage(), incident: emptyPage()};
      renderedRows = null;
    }
    if (!next.open) state.detail = null;
    renderDebugger(next.session);
    display();
    if (next.open && next.online) {
      if (sameTarget && prior?.active && !next.active) state.live.finalRefresh = true;
      readPage();
    }
  }
  for (const button of buttons) {
    button.addEventListener("click", () => {
      state.view = button.dataset.evidenceView;
      state.detail = null;
      display();
      if (state.view === "session") onLegacy();
      else readPage({force: !state[state.view].loaded});
    });
  }
  element("evidence-back").addEventListener("click", () => {
    const id = state.detail?.actionId;
    state.detail = null;
    display();
    [...rows.querySelectorAll("button")].find(button => button.dataset.actionId === id)?.focus({preventScroll: true});
  });
  element("evidence-refresh").addEventListener("click", () => readPage({force: true}));
  element("evidence-more").addEventListener("click", () => readPage({older: true, force: true}));
  element("debug-stack-read").addEventListener("click", loadStack);
  return {sync, showingLegacy: () => !state || state.view === "session"};
}
