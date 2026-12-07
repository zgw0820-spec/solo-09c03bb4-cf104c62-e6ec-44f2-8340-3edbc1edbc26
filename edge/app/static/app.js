/* HLS 边缘切流值班台前端逻辑（原生 JS，无构建依赖） */
"use strict";

const POLL_MS = 1000;
const PLAYLIST_TEXT_MS = 1500;
const ARCHIVE_POLL_MS = 2000;
const ARCHIVE_TABLE_MAX = 200;

const state = {
  data: null,
  archive: null,
  selectedTarget: null,
  lastActive: null,
  playerReady: false,
};

const $ = (id) => document.getElementById(id);

// ---------------------------------------------------------------------------
// 通用工具
// ---------------------------------------------------------------------------
function toast(message, kind = "") {
  const el = $("toast");
  el.textContent = message;
  el.className = "toast" + (kind ? ` ${kind}` : "");
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => { el.hidden = true; }, 3600);
}

async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  if (opts.body && typeof opts.body !== "string") opts.body = JSON.stringify(opts.body);
  const resp = await fetch(path, opts);
  let data = null;
  try { data = await resp.json(); } catch (_) { /* 非 JSON */ }
  if (!resp.ok) {
    throw new Error((data && data.error) || `请求失败 HTTP ${resp.status}`);
  }
  return data;
}

function fmtPdt(pdt) {
  if (!pdt) return "—";
  return pdt.replace("T", " ").replace("Z", " UTC");
}

function localTime(pdt) {
  if (!pdt) return "";
  const d = new Date(pdt);
  if (isNaN(d)) return "";
  return d.toLocaleString("zh-CN", { hour12: false });
}

function reasonText(reason) {
  return {
    source_unreachable: "新源不可达（M3U8 获取失败 / 断线）",
    missing_segment: "新源缺段（对齐节目时间的 2 秒整段不存在）",
    fetch_failed: "新源分片取片失败",
  }[reason] || reason;
}

// ---------------------------------------------------------------------------
// 源站卡片（DOM 只构建一次，随后按状态原地更新，避免拖动延迟滑块时被重建）
// ---------------------------------------------------------------------------
function buildSourceCards() {
  const wrap = $("source-cards");
  wrap.innerHTML = "";
  ["a", "b"].forEach((sid) => {
    const card = document.createElement("div");
    card.className = "source-card";
    card.id = `card-${sid}`;
    card.innerHTML = `
      <div class="source-head">
        <div class="source-name">
          <span class="dot" id="dot-${sid}"></span>
          <span id="name-${sid}">源站 ${sid.toUpperCase()}</span>
        </div>
        <div>
          <span class="tag" id="tag-active-${sid}" hidden>● 边缘在播</span>
          <span class="tag" id="tag-target-${sid}" hidden>准备目标</span>
        </div>
      </div>
      <div class="source-body">
        <div class="source-meta" id="meta-${sid}"></div>
        <div class="stat-grid">
          <div class="stat"><div class="k">回源分片字节</div><div class="v bytes" id="bytes-${sid}">0 B</div></div>
          <div class="stat"><div class="k">回源分片数</div><div class="v" id="segs-${sid}">0</div></div>
          <div class="stat"><div class="k">清单检查</div><div class="v" id="checks-${sid}">0</div></div>
        </div>
        <div class="byte-bar" id="bytebar-${sid}"><i id="bytebar-fill-${sid}" style="width:0%;background:${sid === "a" ? "var(--a-color)" : "var(--b-color)"}"></i></div>
        <div class="source-meta" id="grid-${sid}"></div>
        <div class="ctrl-row">
          <button class="btn btn-small" id="btn-produce-${sid}">暂停出片</button>
          <button class="btn btn-small btn-danger" id="btn-disconnect-${sid}">模拟断线</button>
          <button class="btn btn-small btn-ghost" id="btn-reset-${sid}">重置源站</button>
        </div>
        <div class="latency-box">
          <span class="ctrl-label">回源延迟</span>
          <input type="range" min="0" max="8" step="0.5" value="0" id="latency-${sid}" data-latency-sid="${sid}" />
          <span class="latency-val" id="latency-val-${sid}">0.0s</span>
        </div>
        <div id="err-${sid}"></div>
      </div>`;
    wrap.appendChild(card);

    $(`btn-produce-${sid}`).addEventListener("click", () => toggleProduce(sid));
    $(`btn-disconnect-${sid}`).addEventListener("click", () => toggleDisconnect(sid));
    $(`btn-reset-${sid}`).addEventListener("click", () => resetSource(sid));
    const range = $(`latency-${sid}`);
    range.addEventListener("input", () => { $(`latency-val-${sid}`).textContent = `${parseFloat(range.value).toFixed(1)}s`; });
    range.addEventListener("change", () => setLatency(sid, parseFloat(range.value)));
  });
}

function updateSourceCards(data) {
  const maxBytes = Math.max(1, ...["a", "b"].map((s) => data.sources[s].stats.bytes_fetched));
  for (const sid of ["a", "b"]) {
    const s = data.sources[sid];
    const c = s.control || {};
    const ctrlOk = !!s.control;
    const active = data.edge.active_source === sid;
    const isTarget = data.edge.phase === "preparing" && data.edge.pending_target === sid;

    $(`card-${sid}`).classList.toggle("sel-active", active);
    $(`tag-active-${sid}`).hidden = !active;
    $(`tag-target-${sid}`).hidden = !isTarget;
    $(`name-${sid}`).textContent = s.label;
    $(`meta-${sid}`).innerHTML = `回源地址 <b>${s.base_url}</b>`;

    // 状态灯：断线红 > 暂停黄 > 正常绿（控制面未知灰）
    const dot = $(`dot-${sid}`);
    dot.className = "dot";
    if (c.disconnected) dot.classList.add("down");
    else if (c.producing === false) dot.classList.add("off");
    else if (ctrlOk) dot.classList.add("on");

    $(`bytes-${sid}`).textContent = s.stats.bytes_fetched_human;
    $(`segs-${sid}`).textContent = s.stats.segments_fetched;
    $(`checks-${sid}`).textContent = s.stats.playlist_checks;
    $(`bytebar-fill-${sid}`).style.width = `${(s.stats.bytes_fetched / maxBytes) * 100}%`;

    $(`grid-${sid}`).innerHTML = ctrlOk
      ? `最新整段 <b>seq=${c.latest_seq ?? "—"}</b> · 节目时间 <b>${fmtPdt(c.latest_pdt)}</b> · 后端 ${c.media_backend || "—"} · 累计出片 ${c.segment_count_total ?? 0} 段`
      : `<span style="color:#fca5a5">边缘暂未获取到该源控制面状态</span>`;

    // 按钮状态（拖动滑块时不重建滑块值）
    const btnProduce = $(`btn-produce-${sid}`);
    btnProduce.textContent = c.producing === false ? "恢复出片" : "暂停出片";
    btnProduce.disabled = !ctrlOk;
    const btnDisc = $(`btn-disconnect-${sid}`);
    btnDisc.textContent = c.disconnected ? "恢复链路" : "模拟断线";
    btnDisc.classList.toggle("on", !!c.disconnected);
    btnDisc.disabled = !ctrlOk;
    $(`btn-reset-${sid}`).disabled = false;

    const range = $(`latency-${sid}`);
    if (document.activeElement !== range) {
      const lat = c.latency_seconds ?? 0;
      range.value = String(lat);
      $(`latency-val-${sid}`).textContent = `${Number(lat).toFixed(1)}s`;
    }
    range.disabled = !ctrlOk;

    const errBox = $(`err-${sid}`);
    const errs = [];
    if (s.stats.last_error) errs.push(s.stats.last_error);
    if (s.prepare && !s.prepare.ok && s.prepare.error) errs.push(`预检：${s.prepare.error}`);
    if (errs.length) {
      errBox.innerHTML = `<div class="src-error">⚠ ${errs.map(escapeHtml).join("<br>⚠ ")}</div>`;
    } else {
      errBox.innerHTML = s.stats.last_ok_at ? `<div class="src-ok-note">● 回源正常，最近清单检查 ${s.stats.last_ok_at}</div>` : "";
    }
  }
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (ch) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
  ));
}

// ---------------------------------------------------------------------------
// 源控制动作
// ---------------------------------------------------------------------------
async function toggleProduce(sid) {
  const cur = state.data.sources[sid].control || {};
  const enabled = cur.producing === false;
  try {
    await api(`/api/control/${sid}/produce`, { method: "POST", body: { enabled } });
    toast(`源站 ${sid.toUpperCase()} 已${enabled ? "恢复出片" : "暂停出片"}`, "ok");
    await refresh();
  } catch (e) { toast(`出片控制失败：${e.message}`, "error"); }
}

async function setLatency(sid, seconds) {
  try {
    await api(`/api/control/${sid}/latency`, { method: "POST", body: { seconds } });
    toast(`源站 ${sid.toUpperCase()} 延迟设为 ${seconds.toFixed(1)}s`, "ok");
    await refresh();
  } catch (e) { toast(`延迟设置失败：${e.message}`, "error"); }
}

async function toggleDisconnect(sid) {
  const cur = state.data.sources[sid].control || {};
  const disconnected = !cur.disconnected;
  try {
    await api(`/api/control/${sid}/disconnect`, { method: "POST", body: { disconnected } });
    toast(`源站 ${sid.toUpperCase()} 已${disconnected ? "模拟断线（HLS 数据面 503）" : "恢复链路"}`,
      disconnected ? "error" : "ok");
    await refresh();
  } catch (e) { toast(`断线控制失败：${e.message}`, "error"); }
}

async function resetSource(sid) {
  if (!window.confirm(`确定重置源站 ${sid.toUpperCase()}？将清空其分片并恢复出片/延迟/链路默认状态。`)) return;
  try {
    await api(`/api/control/${sid}/reset`, { method: "POST" });
    toast(`源站 ${sid.toUpperCase()} 已重置`, "ok");
    await refresh();
  } catch (e) { toast(`重置失败：${e.message}`, "error"); }
}

// ---------------------------------------------------------------------------
// 切流面板
// ---------------------------------------------------------------------------
function buildTargetPicker() {
  const wrap = $("target-picker");
  wrap.innerHTML = "";
  ["a", "b"].forEach((sid) => {
    const opt = document.createElement("button");
    opt.type = "button";
    opt.className = "target-opt";
    opt.id = `target-opt-${sid}`;
    opt.innerHTML = `
      <div class="t-title"><span class="t-dot ${sid}"></span>目标源 ${sid.toUpperCase()}</div>
      <div class="t-sub" id="target-sub-${sid}"></div>`;
    opt.addEventListener("click", () => {
      if (opt.classList.contains("disabled")) return;
      state.selectedTarget = sid;
      renderSwitchPanel(state.data);
    });
    wrap.appendChild(opt);
  });
}

function renderSwitchPanel(data) {
  const edge = data.edge;
  // 首次或切换成功后，默认选中“另一条源”
  if (state.lastActive && state.lastActive !== edge.active_source) {
    state.selectedTarget = edge.active_source === "a" ? "b" : "a";
    state.lastActive = edge.active_source;
  }
  if (!state.lastActive) state.lastActive = edge.active_source;
  if (!state.selectedTarget) state.selectedTarget = edge.active_source === "a" ? "b" : "a";

  for (const sid of ["a", "b"]) {
    const opt = $(`target-opt-${sid}`);
    const s = data.sources[sid];
    const isCurrent = edge.active_source === sid;
    opt.classList.toggle("selected", state.selectedTarget === sid);
    opt.classList.toggle("disabled", isCurrent || edge.phase === "preparing");
    $(`target-sub-${sid}`).innerHTML =
      `${escapeHtml(s.label)}<br>当前状态：${isCurrent ? "● 边缘在播" : "○ 未在播"} · ` +
      `回源 ${s.stats.bytes_fetched_human} / ${s.stats.segments_fetched} 段`;
  }

  const preparing = edge.phase === "preparing";
  const target = edge.pending_target || state.selectedTarget;
  $("btn-prepare").disabled = preparing || target === edge.active_source;
  $("btn-commit").disabled = !preparing;
  $("btn-cancel").disabled = !preparing;

  // 步骤条
  const step1 = $("step-1"), step2 = $("step-2"), step3 = $("step-3");
  step1.className = "step done";
  step2.className = "step" + (preparing ? " active" : "");
  step3.className = "step" + (preparing && edge.commit_armed ? " active" : "");
  const lastEv = edge.events[0];
  if (!preparing && lastEv && lastEv.kind === "switch_success") {
    step2.className = "step done";
    step3.className = "step done";
  }

  // 阶段行
  let phaseHtml = "";
  if (preparing) {
    phaseHtml = edge.commit_armed
      ? `🟡 已准备并<b>已排队生效</b>：等待旧源下一个 2 秒边界，对齐目标源同节目时间槽位后切换…`
      : `🟡 准备中：目标 <b>${target.toUpperCase()}</b>，旧路 <b>${edge.active_source.toUpperCase()}</b> 继续照常出片；预检结果见下。`;
  } else {
    phaseHtml = `🟢 当前边缘在播源：<b>${edge.active_source.toUpperCase()}</b> · 最新边缘序号 <b>#${edge.last_edge_seq ?? "—"}</b> · 最近节目时间 <b>${fmtPdt(edge.last_pdt)}</b>`;
  }
  $("phase-line").innerHTML = phaseHtml;

  // 预检框
  const pf = data.sources[target] ? data.sources[target].prepare : null;
  const pfBox = $("preflight-box");
  if (preparing && pf) {
    if (pf.ok) {
      pfBox.innerHTML = `<span class="ok">✔ 预检通过</span>：目标源清单可达，窗口 ${pf.count} 段；` +
        `最新源序号 <code>${pf.latest_seq ?? "—"}</code>，节目时间 <code>${fmtPdt(pf.latest_pdt)}</code>。` +
        `生效时将要求节目时间与旧路边界段严格对齐。`;
    } else {
      pfBox.innerHTML = `<span class="bad">✘ 预检失败</span>：${escapeHtml(pf.error || "未知错误")}<br>` +
        `仍可尝试生效；若边界处缺段/取片失败将自动沿用旧路并在此显示原因。`;
    }
  } else {
    pfBox.textContent = "操作流程：选择目标源 → 点“准备切换”做清单预检（旧路不停）→ 点“确认生效”，引擎在下一个两秒分片边界完成对齐切换。";
  }

  // 错误/成功横幅
  const errBox = $("switch-error");
  if (edge.switch_error) {
    const e = edge.switch_error;
    errBox.hidden = false;
    errBox.innerHTML = `<div class="reason">⛔ 切换未生效，已沿用旧路 ${edge.active_source.toUpperCase()} — ${reasonText(e.reason)}</div>` +
      `<div>时间 ${e.at} · 目标 ${(e.target || "").toUpperCase()}</div><div>${escapeHtml(e.detail)}</div>`;
  } else {
    errBox.hidden = true;
  }
  const okBox = $("switch-ok");
  if (!preparing && lastEv && lastEv.kind === "switch_success") {
    okBox.hidden = false;
    okBox.innerHTML = `✅ 切换已生效：${(lastEv.from || "").toUpperCase()} → ${(lastEv.to || "").toUpperCase()} · ` +
      `新源首段边缘序号 <b>#${lastEv.edge_seq}</b>（紧接清单末段 #${lastEv.edge_seq - 1}）· ` +
      `已标 <b>EXT-X-DISCONTINUITY</b> · 节目时间 ${fmtPdt(lastEv.pdt)} · SHA ${escapeHtml(lastEv.sha256 || "")}`;
  } else {
    okBox.hidden = true;
  }

  renderEventLog(edge.events);
}

async function prepareSwitch() {
  const target = state.selectedTarget;
  if (!target) { toast("请先选择目标源", "error"); return; }
  try {
    await api("/api/switch/prepare", { method: "POST", body: { target } });
    toast(`已开始准备切换到源 ${target.toUpperCase()}，旧路继续出片`, "ok");
    await refresh();
  } catch (e) { toast(`准备失败：${e.message}`, "error"); }
}

async function commitSwitch() {
  try {
    const r = await api("/api/switch/commit", { method: "POST" });
    toast(r.message || "切换已排队", "ok");
    await refresh();
  } catch (e) { toast(`生效失败：${e.message}`, "error"); }
}

async function cancelSwitch() {
  try {
    await api("/api/switch/cancel", { method: "POST" });
    toast("已取消准备，继续使用当前源", "");
    await refresh();
  } catch (e) { toast(`取消失败：${e.message}`, "error"); }
}

function renderEventLog(events) {
  const ul = $("event-log");
  if (!events || !events.length) { ul.innerHTML = '<li class="muted">暂无事件</li>'; return; }
  ul.innerHTML = events.map((e) => {
    const cls = `ev-${e.kind}`;
    const t = (e.at || "").split("T")[1]?.replace("Z", "") || e.at || "";
    let text = "";
    switch (e.kind) {
      case "switch_prepare": text = `准备切换：${(e.from_source || "").toUpperCase()} → ${(e.target || "").toUpperCase()}`; break;
      case "switch_commit_armed": text = `确认生效已排队（目标 ${(e.target || "").toUpperCase()}），等待边界`; break;
      case "switch_success": text = `✅ 切换成功 ${(e.from || "").toUpperCase()}→${(e.to || "").toUpperCase()}，边缘 #${e.edge_seq}，PDT ${e.pdt}，DISC`; break;
      case "switch_failed": text = `⛔ 切换失败（${reasonText(e.reason)}）：${(e.detail || "").slice(0, 160)}`; break;
      case "switch_cancel": text = `取消准备（目标 ${(e.target || "").toUpperCase()}），在播 ${(e.active || "").toUpperCase()}`; break;
      case "segment_fetch_failed": text = `取片失败 源${(e.source || "").toUpperCase()} seq=${e.source_seq}：${e.error}`; break;
      case "engine_start": text = `边缘引擎启动，初始源 ${(e.active || "").toUpperCase()}`; break;
      case "archive_flush":
        text = `归档组 #${e.group} → ${e.file}：${(e.segments || []).length} 段${e.partial ? "（暂停出片，不足组先落盘）" : ""}，释放独立 TS ${e.freed_files} 个${e.resumed_after_failure ? "（写盘恢复后续归档）" : ""}`;
        break;
      case "archive_write_failed":
        text = `⛔ 归档写盘失败（组 #${e.group}）：${e.error}；原字节继续供片，${e.retry_in_seconds}s 后重试`;
        break;
      case "archive_recovered": text = `启动恢复归档分片 ${e.segments} 个（已知共 ${e.total_known} 段）`; break;
      case "archive_fault_toggle": text = e.enabled ? "演练：归档磁盘故障注入已打开（写入将失败）" : "演练：归档磁盘故障注入已关闭（恢复写入）"; break;
      default: text = `${e.kind} ${JSON.stringify(e).slice(0, 160)}`;
    }
    return `<li class="${cls}"><span class="ev-time">${escapeHtml(t)}</span>${escapeHtml(text)}</li>`;
  }).join("");
}

// ---------------------------------------------------------------------------
// 边缘清单表格 / 播放器 / 原文
// ---------------------------------------------------------------------------
function renderSegmentTable(data) {
  const tbody = $("seg-tbody");
  const win = data.edge.playlist_window || [];
  if (!win.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted" style="padding:16px;text-align:center">边缘尚未发布分片，等待源站出片…</td></tr>`;
    return;
  }
  // 表格按最新在上展示，便于值班；序号列保持真实顺序
  const rows = [...win].reverse();
  const newestSeq = data.edge.last_edge_seq;
  tbody.innerHTML = rows.map((s) => `
    <tr class="${s.edge_seq === newestSeq ? "is-newest" : ""}">
      <td class="mono"><b>#${s.edge_seq}</b></td>
      <td>${s.discontinuity
        ? '<span class="disc-flag">⚠ EXT-X-DISCONTINUITY</span>'
        : '<span class="disc-none">—</span>'}</td>
      <td><span class="src-pill ${s.source_id}">${s.source_id.toUpperCase()}</span></td>
      <td class="mono">${s.source_seq}</td>
      <td class="mono" title="本地时间 ${escapeHtml(localTime(s.pdt))}">${fmtPdt(s.pdt)}</td>
      <td class="mono">${s.size_human}</td>
      <td class="mono" title="${s.sha256}">${s.sha256.slice(0, 12)}</td>
      <td class="row-actions">
        <a class="btn btn-small" href="${s.url}" target="_blank" rel="noopener">打开</a>
        <a class="btn btn-small btn-ghost" href="${s.download_url}">下载</a>
      </td>
    </tr>`).join("");
}

function initPlayer() {
  const video = $("player");
  const note = $("player-note");
  const url = "/edge/playlist.m3u8";
  if (window.Hls && Hls.isSupported()) {
    const hls = new Hls({ liveSyncDurationCount: 3, enableWorker: true });
    hls.loadSource(url);
    hls.attachMedia(video);
    hls.on(Hls.Events.MANIFEST_PARSED, () => {
      note.textContent = "hls.js 播放中（直播边缘清单）";
      state.playerReady = true;
    });
    hls.on(Hls.Events.ERROR, (_evt, info) => {
      if (info.fatal) {
        note.textContent = `播放器错误：${info.type}/${info.details}（清单与下载接口不受影响）`;
      }
    });
  } else if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.src = url;
    note.textContent = "原生 HLS 播放（Safari）";
  } else {
    note.textContent = "当前浏览器不支持内嵌 HLS 播放；可点“打开 M3U8”或下载分片验证";
  }
}

async function refreshPlaylistText() {
  try {
    const r = await fetch("/edge/playlist.m3u8", { cache: "no-store" });
    const text = await r.text();
    $("playlist-text").textContent = text;
  } catch (e) {
    $("playlist-text").textContent = `清单获取失败：${e.message}`;
  }
}

// ---------------------------------------------------------------------------
// 归档面板（独立 2s 轮询 /api/archive）
// ---------------------------------------------------------------------------
function archiveGroupLabel(seg) {
  if (seg.archive_group === null || seg.archive_group === undefined) return "—";
  return `archive-${String(seg.archive_group + 1).padStart(8, "0")}.ear`;
}

function renderArchivePanel(data) {
  state.archive = data;
  const summary = $("archive-summary");
  const faultBadge = data.fault_injection ? ' <span class="arch-fault">● 写盘故障注入中</span>' : "";
  summary.innerHTML = `
    <div class="arch-stat-grid">
      <div class="stat"><div class="k">归档数据文件数</div><div class="v">${data.data_file_count}</div></div>
      <div class="stat"><div class="k">已归档分片</div><div class="v">${data.archived_count}</div></div>
      <div class="stat"><div class="k">归档字节</div><div class="v">${data.archived_bytes_human}</div></div>
      <div class="stat"><div class="k">常驻内存分片/字节</div><div class="v">${data.resident_segments} / ${data.resident_bytes_human}</div></div>
      <div class="stat"><div class="k">写盘失败次数</div><div class="v">${data.write_failures}</div></div>
      <div class="stat"><div class="k">每组段数</div><div class="v">${data.group_size}</div></div>
    </div>${faultBadge}`;

  const errBox = $("archive-error");
  if (data.last_error) {
    errBox.hidden = false;
    errBox.innerHTML = `<div class="reason">⛔ 归档写入失败：组 #${data.last_error.group}（段 ${(data.last_error.segments || []).join(", ")}）</div>` +
      `<div>时间 ${data.last_error.at} · ${escapeHtml(data.last_error.error)}</div>` +
      `<div>先前已归档分片仍可下载；未归档成功的分片继续用原字节供片，写入恢复后自动补归档。</div>`;
  } else {
    errBox.hidden = true;
  }

  const tbody = $("archive-tbody");
  const segs = [...(data.archived_segments || [])].reverse().slice(0, ARCHIVE_TABLE_MAX);
  if (!segs.length) {
    tbody.innerHTML = `<tr><td colspan="7" class="muted" style="padding:12px;text-align:center">尚无退窗归档分片（直播清单最近三段之外的旧片会在退窗后进入归档）</td></tr>`;
    return;
  }
  tbody.innerHTML = segs.map((s) => `
    <tr>
      <td class="mono"><b>#${s.edge_seq}</b></td>
      <td class="mono" title="组 #${s.archive_group}">${archiveGroupLabel(s)}</td>
      <td><span class="src-pill ${s.source_id}">${(s.source_id || "?").toUpperCase()}</span></td>
      <td class="mono">${s.source_seq || "—"}</td>
      <td class="mono">${fmtPdt(s.pdt)}</td>
      <td class="mono">${s.size_human}</td>
      <td class="row-actions">
        <a class="btn btn-small" href="${s.url}" target="_blank" rel="noopener">打开</a>
        <a class="btn btn-small btn-ghost" href="${s.download_url}">下载</a>
      </td>
    </tr>`).join("");
}

async function refreshArchive() {
  try {
    const data = await api("/api/archive");
    renderArchivePanel(data);
  } catch (e) {
    const summary = $("archive-summary");
    if (summary) summary.textContent = `归档状态获取失败：${e.message}`;
  }
}

// ---------------------------------------------------------------------------
// 总渲染与轮询
// ---------------------------------------------------------------------------
function renderAll(data) {
  state.data = data;
  const edge = data.edge;

  const badge = $("edge-badge");
  if (edge.phase === "preparing") {
    badge.textContent = `🟡 准备切换 → ${(edge.pending_target || "").toUpperCase()}（在播 ${edge.active_source.toUpperCase()}）`;
    badge.className = "badge badge-prep";
  } else if (edge.switch_error) {
    badge.textContent = `🔴 切换失败，沿用 ${edge.active_source.toUpperCase()}`;
    badge.className = "badge badge-error";
  } else {
    badge.textContent = `🟢 边缘在播：源 ${edge.active_source.toUpperCase()} · 序号 #${edge.last_edge_seq ?? 0}`;
    badge.className = "badge badge-live";
  }

  updateSourceCards(data);
  renderSwitchPanel(data);
  renderSegmentTable(data);
}

async function refresh() {
  try {
    const data = await api("/api/state");
    renderAll(data);
  } catch (e) {
    $("edge-badge").textContent = "边缘 API 不可达";
    $("edge-badge").className = "badge badge-error";
  }
}

function tickClock() {
  const d = new Date();
  $("clock").textContent = d.toLocaleTimeString("zh-CN", { hour12: false });
}

// ---------------------------------------------------------------------------
// 启动
// ---------------------------------------------------------------------------
buildSourceCards();
buildTargetPicker();
initPlayer();
$("btn-prepare").addEventListener("click", prepareSwitch);
$("btn-commit").addEventListener("click", commitSwitch);
$("btn-cancel").addEventListener("click", cancelSwitch);
$("btn-copy-url").addEventListener("click", async () => {
  const url = `${location.origin}/edge/playlist.m3u8`;
  try {
    await navigator.clipboard.writeText(url);
    toast("边缘 M3U8 地址已复制：" + url, "ok");
  } catch (_) {
    window.prompt("复制边缘 M3U8 地址：", url);
  }
});
tickClock();
setInterval(tickClock, 1000);
refresh();
setInterval(refresh, POLL_MS);
refreshPlaylistText();
setInterval(refreshPlaylistText, PLAYLIST_TEXT_MS);
refreshArchive();
setInterval(refreshArchive, ARCHIVE_POLL_MS);
