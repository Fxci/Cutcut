// Cutcut Interactive CS2 Timeline Editor (ES Module, zero build step)

const state = {
  demoPath: "",
  mapName: "",
  tickrate: 64,
  totalTicks: 0,
  totalDurationSec: 0,
  timelinePath: "",
  players: [],
  selectedPlayer: null,
  rounds: [],
  clips: [],
  activeClipId: null,
  activeRoundNum: null,
  pxPerSec: 12,
  eventSource: null,
};

const els = {
  demoSelect: document.getElementById("demoSelect"),
  demoPathInput: document.getElementById("demoPathInput"),
  loadDemoBtn: document.getElementById("loadDemoBtn"),
  refreshDemosBtn: document.getElementById("refreshDemosBtn"),
  matchMeta: document.getElementById("matchMeta"),
  playerSelect: document.getElementById("playerSelect"),
  ruleMinKills: document.getElementById("ruleMinKills"),
  ruleClutches: document.getElementById("ruleClutches"),
  ruleFast2k: document.getElementById("ruleFast2k"),
  rulePreRoll: document.getElementById("rulePreRoll"),
  rulePostRoll: document.getElementById("rulePostRoll"),
  reapplyRulesBtn: document.getElementById("reapplyRulesBtn"),
  roundMinimap: document.getElementById("roundMinimap"),
  timelineViewport: document.getElementById("timelineViewport"),
  timelineCanvas: document.getElementById("timelineCanvas"),
  zoomInBtn: document.getElementById("zoomInBtn"),
  zoomOutBtn: document.getElementById("zoomOutBtn"),
  fitTimelineBtn: document.getElementById("fitTimelineBtn"),
  zoomLabel: document.getElementById("zoomLabel"),
  clipInspector: document.getElementById("clipInspector"),
  inspTitle: document.getElementById("inspTitle"),
  inspMeta: document.getElementById("inspMeta"),
  btnNudgeInMinus: document.getElementById("btnNudgeInMinus"),
  btnNudgeInPlus: document.getElementById("btnNudgeInPlus"),
  btnNudgeOutMinus: document.getElementById("btnNudgeOutMinus"),
  btnNudgeOutPlus: document.getElementById("btnNudgeOutPlus"),
  btnSplitClip: document.getElementById("btnSplitClip"),
  btnMergeNext: document.getElementById("btnMergeNext"),
  btnToggleClip: document.getElementById("btnToggleClip"),
  btnDeleteClip: document.getElementById("btnDeleteClip"),
  clipList: document.getElementById("clipList"),
  selectAllBtn: document.getElementById("selectAllBtn"),
  clearAllBtn: document.getElementById("clearAllBtn"),
  statSelected: document.getElementById("statSelected"),
  statDuration: document.getElementById("statDuration"),
  statKills: document.getElementById("statKills"),
  dryRunCheck: document.getElementById("dryRunCheck"),
  saveTimelineBtn: document.getElementById("saveTimelineBtn"),
  runExportBtn: document.getElementById("runExportBtn"),
  statusToast: document.getElementById("statusToast"),
  jobPanel: document.getElementById("jobPanel"),
  jobStage: document.getElementById("jobStage"),
  jobPercent: document.getElementById("jobPercent"),
  jobProgressBar: document.getElementById("jobProgressBar"),
  jobLogs: document.getElementById("jobLogs"),
  tooltip: document.getElementById("tooltip"),
};

function fmtTime(sec) {
  const s = Math.max(0, sec);
  const mins = Math.floor(s / 60);
  const rem = s - mins * 60;
  return `${String(mins).padStart(2, "0")}:${rem.toFixed(1).padStart(4, "0")}`;
}

function tickToX(tick) {
  return (tick / state.tickrate) * state.pxPerSec + 40;
}

function xToTick(x) {
  const sec = Math.max(0, (x - 40) / state.pxPerSec);
  return Math.round(sec * state.tickrate);
}

function showToast(msg, isError = false) {
  els.statusToast.textContent = msg;
  els.statusToast.classList.toggle("error", isError);
}

function showTooltip(evt, html) {
  els.tooltip.innerHTML = html;
  els.tooltip.classList.remove("hidden");
  const pad = 14;
  let left = evt.clientX + pad;
  let top = evt.clientY + pad;
  const rect = els.tooltip.getBoundingClientRect();
  if (left + rect.width > window.innerWidth - 10) {
    left = evt.clientX - rect.width - pad;
  }
  if (top + rect.height > window.innerHeight - 10) {
    top = evt.clientY - rect.height - pad;
  }
  els.tooltip.style.left = `${left}px`;
  els.tooltip.style.top = `${top}px`;
}

function hideTooltip() {
  els.tooltip.classList.add("hidden");
}

function currentRules() {
  return {
    min_kills_per_round: Number(els.ruleMinKills.value) || 3,
    include_clutches: Boolean(els.ruleClutches.checked),
    min_clutch_vs: 2,
    include_fast_2k: Boolean(els.ruleFast2k.checked),
    fast_2k_window_sec: 2.5,
    max_kill_gap_sec: 12.0,
    pre_roll_sec: Math.max(0, Number(els.rulePreRoll.value) || 0),
    post_roll_sec: Math.max(0, Number(els.rulePostRoll.value) || 0),
    skip_warmup: true,
    ignore_teamkills: true,
    sort_by: "chronological",
  };
}

function applyRulesToInputs(rules) {
  if (!rules) return;
  els.ruleMinKills.value = rules.min_kills_per_round ?? 3;
  els.ruleClutches.checked = rules.include_clutches ?? true;
  els.ruleFast2k.checked = rules.include_fast_2k ?? false;
  els.rulePreRoll.value = rules.pre_roll_sec ?? 3.5;
  els.rulePostRoll.value = rules.post_roll_sec ?? 2.5;
}

async function apiJson(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || `HTTP ${resp.status}`);
  }
  return data;
}

function populateDemoSelect(demos) {
  const prev = els.demoPathInput.value;
  els.demoSelect.innerHTML = '<option value="">— 选择本地 Demo —</option>';
  for (const d of demos) {
    const opt = document.createElement("option");
    opt.value = d.path;
    const tag = d.compressed ? " [bz2]" : "";
    opt.textContent = `${d.name}${tag} (${d.size_mb} MB)`;
    els.demoSelect.appendChild(opt);
  }
  if (prev) {
    els.demoSelect.value = prev;
  }
}

function applyTimelineResponse(data) {
  state.demoPath = data.demo_path;
  state.mapName = data.map_name;
  state.tickrate = data.tickrate || 64;
  state.totalTicks = data.total_ticks || 0;
  state.totalDurationSec = data.total_duration_sec || 0;
  state.timelinePath = data.timeline_path;
  state.players = data.players || [];
  state.selectedPlayer = data.selected_player;
  state.rounds = data.rounds || [];
  state.clips = (data.clips || []).sort((a, b) => a.start_tick - b.start_tick);
  state.activeClipId = state.clips[0]?.clip_id || null;

  applyRulesToInputs(data.rules);

  els.matchMeta.textContent =
    `${state.mapName} · ${state.rounds.length} 回合 · ${fmtTime(state.totalDurationSec)} · ${state.tickrate}Hz`;
  els.demoPathInput.value = state.demoPath;

  els.playerSelect.innerHTML = "";
  for (const p of state.players) {
    const opt = document.createElement("option");
    opt.value = p.steamid;
    opt.textContent = `${p.name}  (${p.kills}K / ${p.deaths}D · ${p.auto_clip_count} 高光)`;
    if (state.selectedPlayer && p.steamid === state.selectedPlayer.steamid) {
      opt.selected = true;
    }
    els.playerSelect.appendChild(opt);
  }
  els.playerSelect.disabled = state.players.length === 0;
  els.reapplyRulesBtn.disabled = !state.selectedPlayer;
  els.saveTimelineBtn.disabled = !state.selectedPlayer;
  els.runExportBtn.disabled = !state.selectedPlayer;

  renderAll();

  if (state.clips.length > 0) {
    scrollToTick(state.clips[0].start_tick);
  }
}

function renderAll() {
  renderMinimap();
  renderTimeline();
  renderClipQueue();
  renderInspector();
  updateStats();
}

function renderMinimap() {
  els.roundMinimap.innerHTML = "";
  if (!state.rounds.length) {
    els.roundMinimap.innerHTML = '<div class="empty-hint">未检测到正式回合</div>';
    return;
  }

  for (const rnd of state.rounds) {
    const hasClip = state.clips.some(
      (c) => c.selected && c.start_tick <= rnd.end_tick && c.end_tick >= rnd.start_tick
    );
    const cell = document.createElement("div");
    cell.className = "round-cell";
    if (hasClip) cell.classList.add("has-clip");
    if (state.activeRoundNum === rnd.round_num) cell.classList.add("active");

    const top = document.createElement("div");
    top.className = "round-cell-top";
    top.innerHTML = `<span>R${String(rnd.round_num).padStart(2, "0")}</span>`;
    if (rnd.winner_team === 3 || rnd.winner_team === 2) {
      const pip = document.createElement("span");
      pip.className = `winner-pip ${rnd.winner_team === 3 ? "winner-ct" : "winner-t"}`;
      top.appendChild(pip);
    }

    const dots = document.createElement("div");
    dots.className = "round-cell-dots";
    for (const k of rnd.kills) {
      const dot = document.createElement("span");
      dot.className = `mini-k${k.headshot ? " hs" : ""}`;
      dots.appendChild(dot);
    }
    for (const _d of rnd.deaths) {
      const dot = document.createElement("span");
      dot.className = "mini-d";
      dots.appendChild(dot);
    }

    cell.appendChild(top);
    cell.appendChild(dots);
    cell.addEventListener("click", () => {
      state.activeRoundNum = rnd.round_num;
      scrollToTick(rnd.freeze_end_tick);
      renderMinimap();
    });
    cell.addEventListener("mouseenter", (e) => {
      showTooltip(
        e,
        `<strong>第 ${rnd.round_num} 回合</strong> (${fmtTime(rnd.start_sec)} ~ ${fmtTime(rnd.end_sec)})<br>` +
          `击杀: <b>${rnd.kills.length}</b> · 死亡: <b>${rnd.deaths.length}</b>`
      );
    });
    cell.addEventListener("mouseleave", hideTooltip);
    els.roundMinimap.appendChild(cell);
  }
}

function renderTimeline() {
  const canvas = els.timelineCanvas;
  canvas.innerHTML = "";
  if (!state.totalTicks) {
    canvas.innerHTML = '<div class="empty-hint">等待加载对局数据...</div>';
    return;
  }

  const totalWidth = Math.max(
    els.timelineViewport.clientWidth,
    Math.ceil(state.totalDurationSec * state.pxPerSec) + 120
  );
  canvas.style.width = `${totalWidth}px`;
  els.zoomLabel.textContent = `${state.pxPerSec.toFixed(0)} px/s`;

  // 1. Time Ruler
  const ruler = document.createElement("div");
  ruler.className = "tl-ruler";
  const stepSec = state.pxPerSec >= 24 ? 5 : state.pxPerSec >= 10 ? 15 : 30;
  for (let s = 0; s <= state.totalDurationSec; s += stepSec) {
    const mark = document.createElement("div");
    mark.className = "tl-tick-mark";
    mark.style.left = `${s * state.pxPerSec + 40}px`;
    mark.textContent = fmtTime(s);
    ruler.appendChild(mark);
  }
  canvas.appendChild(ruler);

  // 2. Round Background Bands
  const bg = document.createElement("div");
  bg.className = "tl-rounds-bg";
  for (const rnd of state.rounds) {
    const band = document.createElement("div");
    band.className = "tl-round-band";
    const x1 = tickToX(rnd.start_tick);
    const x2 = tickToX(rnd.end_tick);
    band.style.left = `${x1}px`;
    band.style.width = `${Math.max(4, x2 - x1)}px`;

    const lbl = document.createElement("span");
    lbl.className = "tl-round-label";
    lbl.textContent = `R${String(rnd.round_num).padStart(2, "0")}`;
    band.appendChild(lbl);
    bg.appendChild(band);
  }
  canvas.appendChild(bg);

  // 3. Events Lane (Kills + Deaths)
  const eventsLane = document.createElement("div");
  eventsLane.className = "tl-events-lane";
  eventsLane.innerHTML = '<span class="lane-tag">击杀 / 死亡事件轨</span>';

  const allKills = state.rounds.flatMap((r) => r.kills);
  const allDeaths = state.rounds.flatMap((r) => r.deaths);

  // Render vertical dashed death reference lines first
  for (const d of allDeaths) {
    const guide = document.createElement("div");
    guide.className = "ev-death-guide";
    guide.style.left = `${tickToX(d.tick)}px`;
    canvas.appendChild(guide);
  }

  for (const k of allKills) {
    const coveringClip = state.clips.find(
      (c) => k.tick >= c.start_tick && k.tick <= c.end_tick
    );
    const pin = document.createElement("div");
    pin.className = `ev-pin ev-kill${k.headshot ? " hs" : ""}${coveringClip ? " covered" : ""}`;
    pin.style.left = `${tickToX(k.tick)}px`;
    const shortWeapon = (k.weapon || "kill").replace("weapon_", "").slice(0, 7);
    const hsMark = k.headshot ? " 🎯" : "";
    pin.innerHTML = `<span class="ev-kill-pill">${shortWeapon}${hsMark}</span><span class="ev-stem"></span>`;

    pin.addEventListener("mouseenter", (e) => {
      const tagStr = k.tags.length ? `<br>标签: <b>${k.tags.join(", ")}</b>` : "";
      const tip = coveringClip
        ? `<br><span style="color:#86efac">✓ 已在剪辑片段中（点击选中该片段）</span>`
        : `<br><span style="color:#38bdf8">+ 点击此击杀新建剪辑片段</span>`;
      showTooltip(
        e,
        `<strong>击杀 · R${String(k.round_num).padStart(2, "0")}</strong> (${fmtTime(k.match_sec)})<br>` +
          `武器: <b>${k.weapon || "unknown"}</b> → <b>${k.other_player}</b>${tagStr}${tip}`
      );
    });
    pin.addEventListener("mouseleave", hideTooltip);
    pin.addEventListener("click", async (e) => {
      e.stopPropagation();
      if (coveringClip) {
        state.activeClipId = coveringClip.clip_id;
        renderAll();
      } else {
        await addClipFromTick(k.tick);
      }
    });
    eventsLane.appendChild(pin);
  }

  for (const d of allDeaths) {
    const pin = document.createElement("div");
    pin.className = "ev-pin ev-death";
    pin.style.left = `${tickToX(d.tick)}px`;
    pin.innerHTML = `<span class="ev-death-badge">💀 阵亡</span>`;

    pin.addEventListener("mouseenter", (e) => {
      const hsStr = d.headshot ? " (爆头)" : "";
      const cause = d.is_suicide
        ? `自杀 (${d.weapon || "unknown"})`
        : `被 <b>${d.other_player}</b> 用 <b>${d.weapon || "unknown"}</b>${hsStr} 击杀`;
      showTooltip(
        e,
        `<strong style="color:#fca5a5">死亡 · R${String(d.round_num).padStart(2, "0")}</strong> (${fmtTime(d.match_sec)})<br>` +
          `${cause}<br><span style="color:#94a3b8">提示：红色虚线标示本回合第一视角结束位置</span>`
      );
    });
    pin.addEventListener("mouseleave", hideTooltip);
    eventsLane.appendChild(pin);
  }
  canvas.appendChild(eventsLane);

  // 4. Clips Lane (with In/Out Trim Handles)
  const clipsLane = document.createElement("div");
  clipsLane.className = "tl-clips-lane";
  clipsLane.innerHTML = '<span class="lane-tag">剪辑片段轨（双击空白可建段）</span>';

  clipsLane.addEventListener("dblclick", async (e) => {
    if (e.target !== clipsLane) return;
    const rect = canvas.getBoundingClientRect();
    const clickX = e.clientX - rect.left;
    const anchorTick = xToTick(clickX);
    await addClipFromTick(anchorTick);
  });

  for (const clip of state.clips) {
    const block = document.createElement("div");
    block.className = "clip-block";
    if (clip.source === "manual") block.classList.add("manual");
    if (!clip.selected) block.classList.add("unselected");
    if (clip.clip_id === state.activeClipId) block.classList.add("active");

    const leftX = tickToX(clip.start_tick);
    const widthPx = Math.max(22, tickToX(clip.end_tick) - leftX);
    block.style.left = `${leftX}px`;
    block.style.width = `${widthPx}px`;

    const label = document.createElement("span");
    label.className = "clip-block-label";
    label.textContent = `${clip.title || clip.clip_id} (${clip.duration_sec.toFixed(1)}s)`;

    const leftHandle = document.createElement("div");
    leftHandle.className = "clip-handle clip-handle-left";
    leftHandle.title = "拖动调整入点 (Start)";

    const rightHandle = document.createElement("div");
    rightHandle.className = "clip-handle clip-handle-right";
    rightHandle.title = "拖动调整出点 (End)";

    block.appendChild(leftHandle);
    block.appendChild(label);
    block.appendChild(rightHandle);

    block.addEventListener("click", (e) => {
      e.stopPropagation();
      state.activeClipId = clip.clip_id;
      renderAll();
    });

    bindTrimDrag(leftHandle, clip, "start", block, label);
    bindTrimDrag(rightHandle, clip, "end", block, label);

    clipsLane.appendChild(block);
  }
  canvas.appendChild(clipsLane);
}

function bindTrimDrag(handle, clip, edge, blockEl, labelEl) {
  handle.addEventListener("mousedown", (downEvt) => {
    downEvt.stopPropagation();
    downEvt.preventDefault();
    state.activeClipId = clip.clip_id;

    const startMouseX = downEvt.clientX;
    const origStart = clip.start_tick;
    const origEnd = clip.end_tick;
    const minTicks = Math.round(0.5 * state.tickrate);

    const onMove = (moveEvt) => {
      const dx = moveEvt.clientX - startMouseX;
      const dTicks = Math.round((dx / state.pxPerSec) * state.tickrate);

      if (edge === "start") {
        clip.start_tick = Math.max(0, Math.min(origEnd - minTicks, origStart + dTicks));
      } else {
        const maxTick = state.totalTicks || origEnd + state.tickrate * 30;
        clip.end_tick = Math.min(maxTick, Math.max(origStart + minTicks, origEnd + dTicks));
      }
      clip.duration_sec = Number(((clip.end_tick - clip.start_tick) / state.tickrate).toFixed(2));
      clip.source = "manual";

      const lx = tickToX(clip.start_tick);
      const wx = Math.max(22, tickToX(clip.end_tick) - lx);
      blockEl.style.left = `${lx}px`;
      blockEl.style.width = `${wx}px`;
      labelEl.textContent = `${clip.title || clip.clip_id} (${clip.duration_sec.toFixed(1)}s)`;
    };

    const onUp = async () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      await syncRecalculatedClip(clip);
    };

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });
}

function renderClipQueue() {
  els.clipList.innerHTML = "";
  if (!state.clips.length) {
    els.clipList.innerHTML =
      '<div class="empty-hint">当前无剪辑片段，可点击时间轴上的击杀标记手动添加</div>';
    return;
  }

  state.clips.sort((a, b) => a.start_tick - b.start_tick);

  for (const clip of state.clips) {
    const card = document.createElement("div");
    card.className = "clip-card";
    if (clip.clip_id === state.activeClipId) card.classList.add("active");
    if (!clip.selected) card.classList.add("unselected");

    const head = document.createElement("div");
    head.className = "clip-card-head";

    const chk = document.createElement("input");
    chk.type = "checkbox";
    chk.checked = clip.selected;
    chk.addEventListener("click", (e) => e.stopPropagation());
    chk.addEventListener("change", () => {
      clip.selected = chk.checked;
      renderAll();
    });

    const title = document.createElement("span");
    title.className = "clip-card-title";
    title.textContent = clip.title || clip.clip_id;

    const pill = document.createElement("span");
    pill.className = `source-pill ${clip.source === "manual" ? "source-manual" : "source-auto"}`;
    pill.textContent = clip.source === "manual" ? "手动" : "推荐";

    head.appendChild(chk);
    head.appendChild(title);
    head.appendChild(pill);

    const meta = document.createElement("div");
    meta.className = "clip-card-meta";
    meta.innerHTML =
      `<span>${fmtTime(clip.start_tick / state.tickrate)} ~ ${fmtTime(clip.end_tick / state.tickrate)}</span>` +
      `<span><b>${clip.duration_sec.toFixed(1)}s</b> · ${clip.clip_kill_count}杀</span>`;

    const tags = document.createElement("div");
    tags.className = "clip-tags";
    for (const t of clip.tags || []) {
      const chip = document.createElement("span");
      chip.className = "tag-chip";
      chip.textContent = t;
      tags.appendChild(chip);
    }

    card.appendChild(head);
    card.appendChild(meta);
    card.appendChild(tags);

    card.addEventListener("click", () => {
      state.activeClipId = clip.clip_id;
      state.activeRoundNum = clip.round_num;
      scrollToTick(clip.start_tick);
      renderAll();
    });
    els.clipList.appendChild(card);
  }
}

function getActiveClipIndex() {
  return state.clips.findIndex((c) => c.clip_id === state.activeClipId);
}

function renderInspector() {
  const idx = getActiveClipIndex();
  if (idx < 0) {
    els.clipInspector.classList.add("hidden");
    return;
  }
  const clip = state.clips[idx];
  els.clipInspector.classList.remove("hidden");
  els.inspTitle.textContent = clip.title || clip.clip_id;
  els.inspMeta.textContent =
    `${fmtTime(clip.start_tick / state.tickrate)} → ${fmtTime(clip.end_tick / state.tickrate)} ` +
    `(时长 ${clip.duration_sec.toFixed(1)}s · Ticks ${clip.start_tick}..${clip.end_tick} · 含 ${clip.clip_kill_count} 杀)`;
  els.btnMergeNext.disabled = idx >= state.clips.length - 1;
}

function updateStats() {
  const selected = state.clips.filter((c) => c.selected);
  const totalSec = selected.reduce((acc, c) => acc + c.duration_sec, 0);
  const totalKills = selected.reduce((acc, c) => acc + c.clip_kill_count, 0);
  els.statSelected.textContent = `${selected.length}/${state.clips.length}`;
  els.statDuration.textContent = `${totalSec.toFixed(1)}s`;
  els.statKills.textContent = String(totalKills);
}

function scrollToTick(tick) {
  const x = Math.max(0, tickToX(tick) - 180);
  els.timelineViewport.scrollTo({ left: x, behavior: "smooth" });
}

async function addClipFromTick(anchorTick) {
  if (!state.selectedPlayer) return;
  try {
    const clip = await apiJson("/api/clips/from-event", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        player_steamid: state.selectedPlayer.steamid,
        anchor_tick: anchorTick,
        pre_roll_sec: Number(els.rulePreRoll.value) || 3.5,
        post_roll_sec: Number(els.rulePostRoll.value) || 2.5,
      }),
    });
    state.clips.push(clip);
    state.clips.sort((a, b) => a.start_tick - b.start_tick);
    state.activeClipId = clip.clip_id;
    renderAll();
    showToast(`已添加片段：${clip.title}`);
  } catch (err) {
    showToast(err.message, true);
  }
}

async function syncRecalculatedClip(clip) {
  try {
    const updated = await apiJson("/api/clips/recalculate", {
      method: "POST",
      body: JSON.stringify({ demo_path: state.demoPath, clip }),
    });
    const idx = state.clips.findIndex((c) => c.clip_id === clip.clip_id);
    if (idx >= 0) state.clips[idx] = updated;
    renderAll();
  } catch (err) {
    showToast(err.message, true);
  }
}

async function nudgeActiveClip(edge, deltaSec) {
  const idx = getActiveClipIndex();
  if (idx < 0) return;
  const clip = state.clips[idx];
  const dTicks = Math.round(deltaSec * state.tickrate);
  if (edge === "start") {
    clip.start_tick = Math.max(0, clip.start_tick + dTicks);
  } else {
    clip.end_tick = Math.max(clip.start_tick + Math.round(0.5 * state.tickrate), clip.end_tick + dTicks);
  }
  clip.source = "manual";
  await syncRecalculatedClip(clip);
}

async function loadDemo(demoPath, player = null, useSaved = true) {
  if (!demoPath) {
    showToast("请先输入或选择一个本地 .dem 文件路径", true);
    return;
  }
  els.loadDemoBtn.disabled = true;
  els.loadDemoBtn.textContent = "解析中...";
  showToast("正在解析 .dem 文件（首次解压 .bz2 可能需要数秒）...");
  try {
    const data = await apiJson("/api/load-demo", {
      method: "POST",
      body: JSON.stringify({
        demo_path: demoPath,
        player,
        rules: currentRules(),
        use_saved_timeline: useSaved,
      }),
    });
    applyTimelineResponse(data);
    showToast(`加载成功：${data.map_name}，共找到 ${data.clips.length} 段推荐高光`);
  } catch (err) {
    showToast(err.message, true);
  } finally {
    els.loadDemoBtn.disabled = false;
    els.loadDemoBtn.textContent = "加载解析";
  }
}

async function switchPlayerOrRules(useSaved = false) {
  if (!state.demoPath || !els.playerSelect.value) return;
  try {
    const data = await apiJson("/api/player-view", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        player_steamid: els.playerSelect.value,
        rules: currentRules(),
        use_saved_timeline: useSaved,
      }),
    });
    applyTimelineResponse(data);
    showToast(`已切换玩家：${data.selected_player?.name || ""}`);
  } catch (err) {
    showToast(err.message, true);
  }
}

function attachJobStream(jobId) {
  if (state.eventSource) {
    state.eventSource.close();
  }
  els.jobPanel.classList.remove("hidden");
  const es = new EventSource(`/api/jobs/${jobId}/events`);
  state.eventSource = es;

  es.onmessage = (evt) => {
    const job = JSON.parse(evt.data);
    els.jobStage.textContent = `${job.stage} (${job.status})`;
    const pct = Math.round((job.progress || 0) * 100);
    els.jobPercent.textContent = `${pct}%`;
    els.jobProgressBar.style.width = `${pct}%`;
    els.jobLogs.textContent = (job.logs || []).join("\n");
    els.jobLogs.scrollTop = els.jobLogs.scrollHeight;

    if (job.status === "completed") {
      es.close();
      els.runExportBtn.disabled = false;
      showToast(`完成！输出路径：${job.final_output_path || job.timeline_path}`);
    } else if (job.status === "failed") {
      es.close();
      els.runExportBtn.disabled = false;
      showToast(`任务失败：${job.error}`, true);
    }
  };
  es.onerror = () => {
    es.close();
    els.runExportBtn.disabled = false;
  };
}

// Event Bindings
els.demoSelect.addEventListener("change", () => {
  if (els.demoSelect.value) {
    els.demoPathInput.value = els.demoSelect.value;
    loadDemo(els.demoSelect.value);
  }
});

els.loadDemoBtn.addEventListener("click", () => {
  loadDemo(els.demoPathInput.value.trim());
});

els.refreshDemosBtn.addEventListener("click", async () => {
  try {
    const demos = await apiJson("/api/demos");
    populateDemoSelect(demos);
    showToast(`已扫描到本地 ${demos.length} 个 Demo 文件`);
  } catch (err) {
    showToast(err.message, true);
  }
});

els.playerSelect.addEventListener("change", () => switchPlayerOrRules(false));
els.reapplyRulesBtn.addEventListener("click", () => switchPlayerOrRules(false));

els.zoomInBtn.addEventListener("click", () => {
  state.pxPerSec = Math.min(60, state.pxPerSec * 1.35);
  renderTimeline();
});

els.zoomOutBtn.addEventListener("click", () => {
  state.pxPerSec = Math.max(2, state.pxPerSec / 1.35);
  renderTimeline();
});

els.fitTimelineBtn.addEventListener("click", () => {
  if (!state.totalDurationSec) return;
  const avail = Math.max(400, els.timelineViewport.clientWidth - 100);
  state.pxPerSec = Math.max(2, Math.min(40, avail / state.totalDurationSec));
  renderTimeline();
});

els.timelineViewport.addEventListener(
  "wheel",
  (e) => {
    if (e.ctrlKey) {
      e.preventDefault();
      state.pxPerSec =
        e.deltaY < 0
          ? Math.min(60, state.pxPerSec * 1.15)
          : Math.max(2, state.pxPerSec / 1.15);
      renderTimeline();
    }
  },
  { passive: false }
);

els.btnNudgeInMinus.addEventListener("click", () => nudgeActiveClip("start", -1));
els.btnNudgeInPlus.addEventListener("click", () => nudgeActiveClip("start", 1));
els.btnNudgeOutMinus.addEventListener("click", () => nudgeActiveClip("end", -1));
els.btnNudgeOutPlus.addEventListener("click", () => nudgeActiveClip("end", 1));

els.btnSplitClip.addEventListener("click", async () => {
  const idx = getActiveClipIndex();
  if (idx < 0) return;
  const clip = state.clips[idx];
  const midTick = Math.round((clip.start_tick + clip.end_tick) / 2);
  try {
    const [left, right] = await apiJson("/api/clips/split", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        clip,
        split_tick: midTick,
      }),
    });
    state.clips.splice(idx, 1, left, right);
    state.activeClipId = left.clip_id;
    renderAll();
    showToast("已将片段一分为二");
  } catch (err) {
    showToast(err.message, true);
  }
});

els.btnMergeNext.addEventListener("click", async () => {
  const idx = getActiveClipIndex();
  if (idx < 0 || idx >= state.clips.length - 1) return;
  try {
    const merged = await apiJson("/api/clips/merge", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        clip_a: state.clips[idx],
        clip_b: state.clips[idx + 1],
      }),
    });
    state.clips.splice(idx, 2, merged);
    state.activeClipId = merged.clip_id;
    renderAll();
    showToast(`已合并为：${merged.title}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

els.btnToggleClip.addEventListener("click", () => {
  const idx = getActiveClipIndex();
  if (idx < 0) return;
  state.clips[idx].selected = !state.clips[idx].selected;
  renderAll();
});

els.btnDeleteClip.addEventListener("click", () => {
  const idx = getActiveClipIndex();
  if (idx < 0) return;
  state.clips.splice(idx, 1);
  state.activeClipId = state.clips[Math.min(idx, state.clips.length - 1)]?.clip_id || null;
  renderAll();
});

els.selectAllBtn.addEventListener("click", () => {
  state.clips.forEach((c) => {
    c.selected = true;
  });
  renderAll();
});

els.clearAllBtn.addEventListener("click", () => {
  state.clips.forEach((c) => {
    c.selected = false;
  });
  renderAll();
});

els.saveTimelineBtn.addEventListener("click", async () => {
  if (!state.selectedPlayer) return;
  try {
    const res = await apiJson("/api/timeline/save", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        player_steamid: state.selectedPlayer.steamid,
        clips: state.clips,
      }),
    });
    state.clips = res.clips;
    renderAll();
    showToast(`已保存 ${res.selected_count} 段 (${res.total_duration_sec}s) -> ${res.timeline_path}`);
  } catch (err) {
    showToast(err.message, true);
  }
});

els.runExportBtn.addEventListener("click", async () => {
  if (!state.selectedPlayer) return;
  els.runExportBtn.disabled = true;
  try {
    const job = await apiJson("/api/jobs/run", {
      method: "POST",
      body: JSON.stringify({
        demo_path: state.demoPath,
        player_steamid: state.selectedPlayer.steamid,
        clips: state.clips,
        dry_run: Boolean(els.dryRunCheck.checked),
      }),
    });
    attachJobStream(job.job_id);
  } catch (err) {
    els.runExportBtn.disabled = false;
    showToast(err.message, true);
  }
});

// Bootstrap on load
(async function init() {
  try {
    const boot = await apiJson("/api/bootstrap");
    applyRulesToInputs(boot.default_rules);
    populateDemoSelect(boot.demos || []);
    if (boot.initial_demo) {
      els.demoPathInput.value = boot.initial_demo;
      await loadDemo(boot.initial_demo, boot.initial_player, true);
    }
  } catch (err) {
    showToast(`初始化失败: ${err.message}`, true);
  }
})();
