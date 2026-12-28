/* Cutcut Studio Workbench — Direction 1 Hardware Console + Direction 3 Step 2 Gallery */

(() => {
  "use strict";

  const state = {
    step: 3,
    bootstrap: null,
    doctor: null,
    workspace: null, // StudioWorkspaceResponse
    alignments: [],
    selectedProjectPaths: new Set(),
    selectedDemoPaths: new Set(),
    customDemos: [],
    activeClipId: null,
    clipFilter: "kept",
    selectedStyle: "native",
    defaultStyle: "native",
    bgmPath: "",
    outputSubdir: "",
    provider: "local",
    mode: "deep",
    timeoutSec: 600,
    preset: "share",
    aspectRatio: "16:9",
    verticalLayout: "blur_pad",
    encoder: "auto",
    bgmShiftMs: 0,
    snapBeats: true,
    beatDebug: false,
    playTimer: null,
    beatPreviewTimer: null,
    saveHintTimer: null,
    jobPollTimer: null,
    activeEventSource: null,
    activeJobId: null,
    softTimeoutAckJobId: null,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      throw new Error(data?.detail || `请求失败 (${resp.status})`);
    }
    return data;
  }

  function initialStepFromUrl() {
    const params = new URLSearchParams(window.location.search);
    const qStep = Number(params.get("step") || window.location.hash.replace("#step=", ""));
    return qStep >= 1 && qStep <= 4 ? qStep : null;
  }

  /* ============================================================
   * Derived View Helpers (Merge Timeline Clips + Director Plan)
   * ============================================================ */
  function getUnifiedClips() {
    const ws = state.workspace;
    if (!ws) return [];

    const tlClips = ws.timeline?.clips || [];
    const tlById = new Map(tlClips.map((c) => [c.clip_id, c]));
    const alignById = new Map((state.alignments || []).map((a) => [a.clip_id, a]));
    const thumbUrls = ws.thumb_urls || {};
    const planClips = ws.plan?.clips || [];

    if (planClips.length > 0) {
      const seen = new Set();
      const merged = planClips
        .slice()
        .sort((a, b) => (a.keep === b.keep ? a.order_index - b.order_index : a.keep ? -1 : 1))
        .map((dc) => {
          seen.add(dc.clip_id);
          const baseId = dc.clip_id.replace(/__s\d+$/, "");
          seen.add(baseId);
          const tc = tlById.get(dc.clip_id) || tlById.get(baseId);
          const al = alignById.get(dc.clip_id);
          return {
            clip_id: dc.clip_id,
            title: dc.title || tc?.title || dc.clip_id,
            map_name: tc?.source_map_name || ws.timeline?.map_name || "--",
            round_num: dc.round_num ?? tc?.round_num ?? 0,
            keep: Boolean(dc.keep),
            favorite: Boolean(tc?.favorite),
            order_index: dc.order_index,
            trim_start_sec: dc.trim_start_sec,
            duration_sec: dc.duration_sec,
            speed: dc.speed || 1.0,
            tail_slowmo_sec: dc.tail_slowmo_sec || 0.0,
            tail_slowmo_speed: dc.tail_slowmo_speed || 1.0,
            target_beat_sec: dc.target_beat_sec,
            transition_after: dc.transition_after || "hard_cut",
            score: tc?.score ?? 30,
            kills: dc.kill_offsets_sec?.length || tc?.clip_kill_count || 1,
            headshots: tc?.headshot_count ?? 0,
            tags: tc?.tags || [],
            reason: dc.reason || "",
            recorded: Boolean(tc?.recorded_path || dc.source_path),
            thumb_url: thumbUrls[dc.clip_id] || thumbUrls[baseId] || "",
            error_ms: al ? al.error_ms : null,
            start_sec: al ? al.start_sec : null,
            from_plan: true,
          };
        });

      // Append any timeline clip missing from director plan
      tlClips.forEach((tc, idx) => {
        if (seen.has(tc.clip_id)) return;
        merged.push({
          clip_id: tc.clip_id,
          title: tc.title || tc.clip_id,
          map_name: tc.source_map_name || ws.timeline?.map_name || "--",
          round_num: tc.round_num,
          keep: false,
          favorite: Boolean(tc.favorite),
          order_index: merged.length + idx + 1,
          trim_start_sec: tc.trim_start_sec || 0,
          duration_sec: tc.duration_sec,
          speed: 1.0,
          target_beat_sec: null,
          transition_after: "hard_cut",
          score: tc.score,
          kills: tc.clip_kill_count,
          headshots: tc.headshot_count,
          tags: tc.tags || [],
          reason: "时间轴新增片段，尚未纳入当前导演方案。",
          recorded: Boolean(tc.recorded_path),
          thumb_url: thumbUrls[tc.clip_id] || "",
          error_ms: null,
          start_sec: null,
          from_plan: false,
        });
      });
      return merged;
    }

    // Timeline-only mode (no director_plan.json yet)
    return tlClips.map((tc, idx) => {
      const weapons = Array.from(
        new Set((tc.kill_markers || []).map((m) => m.weapon).filter(Boolean))
      ).join(" / ");
      const tagText = (tc.tags || []).join(" · ");
      return {
        clip_id: tc.clip_id,
        title: tc.title || tc.clip_id,
        map_name: tc.source_map_name || ws.timeline?.map_name || "--",
        round_num: tc.round_num,
        keep: Boolean(tc.selected),
        favorite: Boolean(tc.favorite),
        order_index: idx + 1,
        trim_start_sec: tc.trim_start_sec || 0,
        duration_sec: tc.duration_sec,
        speed: 1.0,
        target_beat_sec: null,
        transition_after: "hard_cut",
        score: tc.score,
        kills: tc.clip_kill_count,
        headshots: tc.headshot_count,
        tags: tc.tags || [],
        reason: weapons
          ? `武器：${weapons}${tagText ? `（${tagText}）` : ""}。评分 ${tc.score.toFixed(1)}。`
          : `标签：${tagText || "自动高光"}，评分 ${tc.score.toFixed(1)}。`,
        recorded: Boolean(tc.recorded_path),
        thumb_url: thumbUrls[tc.clip_id] || "",
        error_ms: null,
        start_sec: null,
        from_plan: false,
      };
    });
  }

  function findDropClipId(keptClips) {
    if (!keptClips.length) return null;
    // Prefer the climactic ACE (especially its final part) or the highest-scored clip with a beat
    const aces = keptClips.filter((c) => (c.tags || []).includes("ACE"));
    if (aces.length > 0) {
      return aces[aces.length - 1].clip_id;
    }
    const withBeats = keptClips.filter((c) => c.target_beat_sec != null);
    const pool = withBeats.length > 0 ? withBeats : keptClips;
    return pool.reduce((best, cur) => ((cur.score || 0) >= (best.score || 0) ? cur : best), pool[0])
      .clip_id;
  }

  function getCurrentTimelinePaths() {
    if (state.workspace?.source_timeline_paths?.length) {
      return state.workspace.source_timeline_paths;
    }
    if (state.workspace?.timeline_path) {
      return [state.workspace.timeline_path];
    }
    return [];
  }

  function getActiveTimelinePaths() {
    if (state.selectedProjectPaths.size > 0) {
      return Array.from(state.selectedProjectPaths);
    }
    return getCurrentTimelinePaths();
  }

  /* ============================================================
   * Step Navigation & Upper Deck Rendering
   * ============================================================ */
  function setStep(step) {
    state.step = step;
    document.querySelectorAll(".step-key").forEach((btn) => {
      const s = Number(btn.dataset.step);
      btn.classList.toggle("active", s === step);
      btn.classList.toggle("done", s < step && Boolean(state.workspace));
    });
    for (let i = 1; i <= 4; i += 1) {
      $(`stepPanel${i}`).classList.toggle("hidden", i !== step);
    }
    updateCliPreviews();
  }

  function findClipEl(container, clipId) {
    if (!container || !clipId) return null;
    if (typeof CSS !== "undefined" && typeof CSS.escape === "function") {
      return container.querySelector(`[data-clip-id="${CSS.escape(clipId)}"]`);
    }
    return (
      Array.from(container.querySelectorAll("[data-clip-id]")).find(
        (el) => el.dataset.clipId === clipId
      ) || null
    );
  }

  function syncActiveClipHighlight(prevId, nextId) {
    const targets = [
      [$("beatPads"), "active"],
      [$("clipGallery"), "previewing"],
    ];
    for (const [container, cls] of targets) {
      if (!container) continue;
      if (prevId && prevId !== nextId) {
        findClipEl(container, prevId)?.classList.remove(cls);
      }
      Array.from(container.getElementsByClassName(cls)).forEach((el) => {
        if (el.dataset.clipId !== nextId) el.classList.remove(cls);
      });
      if (nextId) {
        findClipEl(container, nextId)?.classList.add(cls);
      }
    }
  }

  function stopPlaybackSim() {
    if (state.playTimer) {
      clearInterval(state.playTimer);
      state.playTimer = null;
    }
    const btn = $("playSimBtn");
    if (btn) {
      btn.textContent = "顺序试看";
      btn.classList.remove("active");
    }
  }

  function selectClip(clipId) {
    const prevId = state.activeClipId;
    state.activeClipId = clipId;
    renderMonitor();
    syncActiveClipHighlight(prevId, state.activeClipId);
  }

  function renderMonitor() {
    const clips = getUnifiedClips();
    const kept = clips.filter((c) => c.keep);
    let active = clips.find((c) => c.clip_id === state.activeClipId);
    if (!active && kept.length > 0) {
      const dropId = findDropClipId(kept);
      active = kept.find((c) => c.clip_id === dropId) || kept[0];
      state.activeClipId = active.clip_id;
    } else if (!active && clips.length > 0) {
      active = clips[0];
      state.activeClipId = active.clip_id;
    }

    const imgEl = $("monImg");
    const fallbackEl = $("monFallback");

    if (!active) {
      imgEl.classList.add("hidden");
      fallbackEl.classList.remove("hidden");
      $("monFallbackText").textContent = "请先在「1 导入解析」载入已有项目或解析 .dem 文件";
      $("monMap").textContent = "--";
      $("monStatus").textContent = "待命";
      $("monStatus").className = "hud-chip";
      $("monTitle").textContent = "尚未选择高光片段";
      $("monMeta").textContent = "载入对局后即可实时核对每一杀入点与卡点误差";
      $("monErr").textContent = "--";
      $("monCounter").textContent = "00 / 00";
      return;
    }

    const dropId = findDropClipId(kept);
    const isDrop = active.clip_id === dropId && active.keep;

    $("monMap").textContent = active.map_name || "--";
    if (!active.keep) {
      $("monStatus").textContent = "已淘汰";
      $("monStatus").className = "hud-chip warn";
    } else if (isDrop) {
      $("monStatus").textContent = active.favorite ? "★ 喜爱 · Drop 压轴" : "Drop 高潮压轴";
      $("monStatus").className = "hud-chip signal";
    } else if (active.favorite) {
      $("monStatus").textContent = "★ 喜爱必留";
      $("monStatus").className = "hud-chip fav";
    } else {
      $("monStatus").textContent = "保留上片";
      $("monStatus").className = "hud-chip ok";
    }

    $("monTitle").textContent = active.title;
    const beatPart =
      active.target_beat_sec != null
        ? `拍点 ${active.target_beat_sec.toFixed(1)}s`
        : `${active.kills} 杀 · 评分 ${Number(active.score || 0).toFixed(0)}`;
    $("monMeta").textContent = `入点 ${Number(active.trim_start_sec || 0).toFixed(1)}s / 时长 ${Number(
      active.duration_sec || 0
    ).toFixed(1)}s / ${beatPart}`;

    if (active.error_ms != null) {
      const sign = active.error_ms >= 0 ? "+" : "";
      $("monErr").textContent = `误差 ${sign}${active.error_ms.toFixed(1)}ms`;
    } else {
      $("monErr").textContent = active.recorded ? "已录制" : "待录制";
    }

    const posIdx = kept.findIndex((c) => c.clip_id === active.clip_id);
    if (posIdx >= 0) {
      $("monCounter").textContent = `${String(posIdx + 1).padStart(2, "0")} / ${String(
        kept.length
      ).padStart(2, "0")}`;
    } else {
      $("monCounter").textContent = `未入选 / ${kept.length}`;
    }

    if (active.thumb_url) {
      imgEl.onload = () => {
        imgEl.classList.remove("hidden");
        fallbackEl.classList.add("hidden");
      };
      imgEl.onerror = () => {
        imgEl.classList.add("hidden");
        fallbackEl.classList.remove("hidden");
        $("monFallbackText").textContent = active.recorded
          ? "该片段尚未生成缩略图（本地无 FFmpeg 时可在台式机查看）"
          : "片段尚未录制，完成 CS2 自动录片后显示实机画面";
      };
      if (imgEl.dataset.src !== active.thumb_url) {
        imgEl.dataset.src = active.thumb_url;
        imgEl.src = active.thumb_url;
      }
    } else {
      imgEl.classList.add("hidden");
      fallbackEl.classList.remove("hidden");
      $("monFallbackText").textContent = "片段尚未录制，暂不可预览画面";
    }
  }

  function renderSequencer() {
    const clips = getUnifiedClips();
    const kept = clips.filter((c) => c.keep);
    const plan = state.workspace?.plan;
    const isNative = state.selectedStyle === "native";

    $("seqKept").textContent = `${kept.length} 段`;
    const totalDur = kept.reduce((sum, c) => {
      const dur = Number(c.duration_sec || 0);
      const spd = Number(c.speed || 1);
      const slowSec = Number(c.tail_slowmo_sec || 0);
      const slowSpd = Number(c.tail_slowmo_speed || 1);
      if (slowSec > 0.05 && slowSpd < 0.999 && slowSec < dur - 0.1) {
        return sum + (dur - slowSec) / spd + slowSec / slowSpd;
      }
      return sum + dur / spd;
    }, 0);
    const introDur = !isNative && plan?.intro?.enabled ? Number(plan.intro.duration_sec || 0) : 0;
    const outroDur = !isNative && plan?.outro?.enabled ? Number(plan.outro.duration_sec || 0) : 0;
    const estTotal = totalDur + introDur + outroDur;
    $("seqDur").textContent = `${estTotal.toFixed(1)}s`;

    const dropId = findDropClipId(kept);
    const dropClip = kept.find((c) => c.clip_id === dropId);
    const dropSec = dropClip?.target_beat_sec ?? null;
    $("seqDrop").textContent = !isNative && dropSec != null ? `${Number(dropSec).toFixed(1)}s` : "无";

    const errValues = kept.map((c) => c.error_ms).filter((v) => v != null && Number.isFinite(v));
    if (!isNative && errValues.length > 0) {
      const avgAbs = errValues.reduce((s, v) => s + Math.abs(v), 0) / errValues.length;
      $("seqAvgErr").textContent = `±${avgAbs.toFixed(1)}ms`;
    } else {
      $("seqAvgErr").textContent = isNative ? "无损拼接" : "--";
    }

    const hasBeats = kept.some((c) => c.target_beat_sec != null);
    $("seqHeading").textContent = isNative
      ? "原生顺序拼接模式（native 受保护风格）"
      : hasBeats
        ? `节拍步进轨 · ${kept.length} 段卡点（点击格块核对每一杀落点）`
        : "片段顺序步进轨（点击「生成 AI 导演方案」自动对齐 BGM 拍点）";

    $("seqBeatWrap").classList.toggle("hidden", isNative);
    $("seqControlsBar").classList.toggle("hidden", isNative);
    $("seqNativeNotice").classList.toggle("hidden", !isNative);

    updateExportEstimates(estTotal);

    if (isNative) return;

    const padsEl = $("beatPads");
    if (kept.length === 0) {
      padsEl.style.setProperty("--pad-cols", "1");
      padsEl.innerHTML = `<div class="pad-empty">当前没有已保留的高光片段，请在「2 选片录片」勾选保留片段。</div>`;
      return;
    }

    const cols = Math.min(Math.max(kept.length, 6), 15);
    padsEl.style.setProperty("--pad-cols", String(cols));

    const dropIdx = kept.findIndex((c) => c.clip_id === dropId);
    const firstBeat = kept[0]?.target_beat_sec;
    const lastBeat = kept[kept.length - 1]?.target_beat_sec;
    $("rulerStart").textContent =
      plan?.bgm_start_offset_sec != null
        ? `${Number(plan.bgm_start_offset_sec).toFixed(1)}s 起播`
        : firstBeat != null
          ? `${firstBeat.toFixed(1)}s 起播`
          : "01 开场";
    const dropEl = $("rulerDrop");
    dropEl.textContent =
      dropSec != null && dropIdx >= 0
        ? `▼ Drop ${Number(dropSec).toFixed(1)}s（${String(dropIdx + 1).padStart(2, "0")} 号）`
        : "主高潮落点";
    if (dropIdx >= 0 && cols > 0) {
      const colIdx = dropIdx % cols;
      const pct = Math.min(82, Math.max(18, ((colIdx + 0.5) / cols) * 100));
      dropEl.style.left = `${pct.toFixed(2)}%`;
    } else {
      dropEl.style.left = "50%";
    }
    $("rulerEnd").textContent =
      lastBeat != null ? `${lastBeat.toFixed(1)}s 收官` : `${estTotal.toFixed(1)}s 收官`;

    const maxScore = Math.max(...kept.map((c) => Number(c.score || 30)), 40);
    padsEl.innerHTML = kept
      .map((clip, i) => {
        const isActive = clip.clip_id === state.activeClipId;
        const isDrop = clip.clip_id === dropId;
        const heightPct = Math.max(
          26,
          Math.min(100, Math.round((Number(clip.score || 30) / maxScore) * 95))
        );
        let label = `${Number(clip.duration_sec || 0).toFixed(1)}s`;
        let offCls = "";
        if (clip.error_ms != null) {
          const rounded = Math.round(clip.error_ms);
          if (rounded === 0) {
            label = "0ms";
          } else {
            label = `${rounded > 0 ? "+" : ""}${rounded}ms`;
          }
          if (Math.abs(clip.error_ms) > 25) offCls = "off";
        }
        return `
          <button
            class="beat-pad ${isActive ? "active" : ""} ${isDrop ? "drop-pad" : ""}"
            type="button"
            data-clip-id="${esc(clip.clip_id)}"
            title="${esc(clip.title)}"
          >
            <div class="pad-bar-slot">
              <div class="pad-bar" style="height:${heightPct}%"></div>
            </div>
            <span class="pad-idx">${String(i + 1).padStart(2, "0")}</span>
            <span class="pad-err ${offCls}">${esc(label)}</span>
          </button>
        `;
      })
      .join("");

    padsEl.querySelectorAll(".beat-pad").forEach((btn) => {
      btn.addEventListener("click", () => selectClip(btn.dataset.clipId));
    });
  }

  /* ============================================================
   * Step 1: Projects & Local Demos
   * ============================================================ */
  function renderStep1() {
    const boot = state.bootstrap;
    if (!boot) return;

    const projects = boot.workspace_projects || [];
    const projEl = $("projectList");
    if (projects.length === 0) {
      projEl.innerHTML = `<div class="empty-notice">work/ 目录下暂无已解析项目，请切换到「.dem 录像」解析新对局。</div>`;
    } else {
      projEl.innerHTML = projects
        .map((p) => {
          const checked = state.selectedProjectPaths.has(p.timeline_path);
          const kindTag =
            p.kind === "compilation"
              ? `<span class="pill-tag ok">合辑</span>`
              : `<span class="pill-tag">${esc(p.map_name || "单局")}</span>`;
          const planBadge = p.director_plan_path ? "含导演方案" : `${p.selected_count} 段高光`;
          return `
            <label class="match-item ${checked ? "checked" : ""}">
              <span class="match-item-left">
                <input
                  type="checkbox"
                  class="ctrl-check-sm proj-check"
                  data-path="${esc(p.timeline_path)}"
                  ${checked ? "checked" : ""}
                />
                <span style="min-width:0;">
                  <div class="match-item-title mono">${esc(p.name)}</div>
                  <div class="field-desc">${esc(p.player_name || "全部玩家")} · ${esc(planBadge)}</div>
                </span>
              </span>
              ${kindTag}
            </label>
          `;
        })
        .join("");

      projEl.querySelectorAll(".proj-check").forEach((chk) => {
        chk.addEventListener("change", () => {
          const p = chk.dataset.path;
          if (chk.checked) state.selectedProjectPaths.add(p);
          else state.selectedProjectPaths.delete(p);
          chk.closest(".match-item").classList.toggle("checked", chk.checked);
          updateCliPreviews();
        });
      });
    }

    const demos = [...(boot.demos || []), ...state.customDemos];
    const demoEl = $("demoList");
    if (demos.length === 0) {
      demoEl.innerHTML = `<div class="empty-notice">未自动扫描到 .dem 文件，可在下方输入框粘贴绝对路径添加。</div>`;
    } else {
      demoEl.innerHTML = demos
        .map((d) => {
          const checked = state.selectedDemoPaths.has(d.path);
          return `
            <label class="match-item ${checked ? "checked" : ""}">
              <span class="match-item-left">
                <input
                  type="checkbox"
                  class="ctrl-check-sm demo-check"
                  data-path="${esc(d.path)}"
                  ${checked ? "checked" : ""}
                />
                <span style="min-width:0;">
                  <div class="match-item-title mono">${esc(d.name)}</div>
                  <div class="field-desc mono">${d.size_mb ? `${d.size_mb} MB` : "自定义路径"}</div>
                </span>
              </span>
              <span class="pill-tag">${d.compressed ? ".bz2" : ".dem"}</span>
            </label>
          `;
        })
        .join("");

      demoEl.querySelectorAll(".demo-check").forEach((chk) => {
        chk.addEventListener("change", () => {
          const p = chk.dataset.path;
          if (chk.checked) state.selectedDemoPaths.add(p);
          else state.selectedDemoPaths.delete(p);
          chk.closest(".match-item").classList.toggle("checked", chk.checked);
          updateCliPreviews();
        });
      });
    }

    // Workspace summary
    const ws = state.workspace;
    if (ws) {
      const clips = getUnifiedClips();
      const kept = clips.filter((c) => c.keep);
      const matchCount = Math.max(1, (ws.timeline?.source_demos || []).length);
      const maps = Array.from(new Set(clips.map((c) => c.map_name).filter(Boolean))).join("、");
      $("step1ReadyPill").textContent = `${clips.length} 段就绪`;
      $("step1ReadyPill").className = "pill-tag ok";
      $("step1SummaryText").textContent = `当前已载入 ${matchCount} 局对局（${
        maps || ws.timeline?.map_name || "CS2"
      }），共识别 ${clips.length} 段候选高光，其中 ${kept.length} 段已标记保留上片。`;
    } else {
      $("step1ReadyPill").textContent = "待载入";
      $("step1ReadyPill").className = "pill-tag";
    }
  }

  /* ============================================================
   * Step 2: Direction 3 Editorial Clip Gallery
   * ============================================================ */
  function renderClipGallery() {
    const clips = getUnifiedClips();
    const kept = clips.filter((c) => c.keep);
    const favorites = clips.filter((c) => c.favorite);
    const dropped = clips.filter((c) => !c.keep);

    const pills = $("clipFilterPills").querySelectorAll(".pill-btn");
    pills.forEach((btn) => {
      const f = btn.dataset.filter;
      btn.classList.toggle("active", f === state.clipFilter);
      if (f === "kept") btn.textContent = `已选上片（${kept.length}）`;
      if (f === "favorite") btn.textContent = `★ 喜爱（${favorites.length}）`;
      if (f === "all") btn.textContent = `全部候选（${clips.length}）`;
      if (f === "dropped") btn.textContent = `已淘汰（${dropped.length}）`;
    });

    const filtered =
      state.clipFilter === "kept"
        ? kept
        : state.clipFilter === "favorite"
          ? favorites
          : state.clipFilter === "dropped"
            ? dropped
            : clips;

    const grid = $("clipGallery");
    if (filtered.length === 0) {
      grid.innerHTML = `<div class="empty-notice" style="grid-column:1 / -1;">当前筛选分类下没有高光片段。</div>`;
      return;
    }

    grid.innerHTML = filtered
      .map((c) => {
        const isPreview = c.clip_id === state.activeClipId;
        const beatLabel =
          c.target_beat_sec != null
            ? `${c.target_beat_sec.toFixed(2)}s 拍`
            : `${c.kills} 杀 · 评分 ${Number(c.score || 0).toFixed(0)}`;
        const slowSuffix =
          c.tail_slowmo_sec > 0.05 && c.tail_slowmo_speed < 0.999
            ? ` / 尾慢 ${Number(c.tail_slowmo_speed).toFixed(2)}x`
            : "";
        const metrics = `${Number(c.duration_sec || 0).toFixed(1)}s / ${beatLabel} / ${Number(
          c.speed || 1
        ).toFixed(2)}x${slowSuffix}`;
        const recPill = c.recorded
          ? `<span class="pill-tag ok">已录制</span>`
          : `<span class="pill-tag">待录制</span>`;
        const thumbHtml = c.thumb_url
          ? `<img src="${esc(c.thumb_url)}" alt="${esc(c.title)}" loading="lazy"
               onerror="this.classList.add('hidden');this.nextElementSibling.classList.remove('hidden');" />
             <div class="clip-thumb-placeholder hidden">
               <span class="mono">${esc(c.map_name)}</span>
               <span>${c.recorded ? "暂无缩略图" : "待录制原片"}</span>
             </div>`
          : `<div class="clip-thumb-placeholder">
               <span class="mono">${esc(c.map_name)}</span>
               <span>${c.recorded ? "暂无缩略图" : "待录制原片"}</span>
             </div>`;

        const flagCls = !c.keep ? "off" : c.favorite ? "fav" : "";
        const flagText = !c.keep ? "已淘汰" : c.favorite ? "★ 喜爱必留" : "保留上片";

        return `
          <article
            class="clip-card ${c.keep ? "" : "dropped"} ${c.favorite ? "favorited" : ""} ${
              isPreview ? "previewing" : ""
            }"
            data-clip-id="${esc(c.clip_id)}"
          >
            <div class="clip-img-wrap">
              ${thumbHtml}
              <span class="clip-flag ${flagCls}">${flagText}</span>
            </div>
            <div class="clip-info">
              <div class="clip-name">${esc(c.title)}</div>
              <div class="clip-metrics">${esc(metrics)}</div>
              <div class="clip-note">${esc(c.reason || "等待 AI 导演分析画面与节奏。")}</div>
              <div class="clip-card-foot">
                ${recPill}
                <div class="clip-card-actions">
                  <button
                    class="clip-fav-btn ${c.favorite ? "active" : ""}"
                    type="button"
                    data-fav-id="${esc(c.clip_id)}"
                    title="标记为喜爱片段，AI 导演编排时不会淘汰该片段"
                  >${c.favorite ? "★ 已喜爱" : "☆ 喜爱"}</button>
                  <button
                    class="clip-toggle-btn"
                    type="button"
                    data-toggle-id="${esc(c.clip_id)}"
                  >${c.keep ? "改为淘汰" : "恢复上片"}</button>
                </div>
              </div>
            </div>
          </article>
        `;
      })
      .join("");

    grid.querySelectorAll(".clip-card").forEach((card) => {
      card.addEventListener("click", () => selectClip(card.dataset.clipId));
      card.addEventListener("dblclick", () => toggleClipKeep(card.dataset.clipId));
    });
    grid.querySelectorAll(".clip-fav-btn").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        toggleClipFavorite(btn.dataset.favId);
      });
    });
    grid.querySelectorAll(".clip-toggle-btn").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        toggleClipKeep(btn.dataset.toggleId);
      });
    });
  }

  async function saveClipState(tlSelected, tlFavorites) {
    const ws = state.workspace;
    if (!ws) return;
    try {
      await apiJson("/api/studio/plan/save", {
        method: "POST",
        body: JSON.stringify({
          timeline_path: ws.timeline_path,
          source_timeline_paths: ws.source_timeline_paths || [],
          director_plan_path: ws.director_plan_path,
          timeline_selected: tlSelected,
          timeline_favorites: tlFavorites,
          plan: ws.plan || null,
        }),
      });
      const hint = $("saveStateHint");
      hint.classList.remove("hidden");
      clearTimeout(state.saveHintTimer);
      state.saveHintTimer = setTimeout(() => hint.classList.add("hidden"), 2200);
      if (ws.plan) {
        scheduleBeatPreview();
      }
    } catch (err) {
      showErrorBanner(`保存选片状态失败：${err.message}`);
    }
  }

  async function toggleClipFavorite(clipId) {
    const ws = state.workspace;
    if (!ws) return;

    const baseId = clipId.replace(/__s\d+$/, "");
    const tlClips = ws.timeline?.clips || [];
    const tlTarget = tlClips.find((c) => c.clip_id === clipId) || tlClips.find((c) => c.clip_id === baseId);
    if (!tlTarget) return;

    const nextFav = !Boolean(tlTarget.favorite);
    tlTarget.favorite = nextFav;
    const tlFavorites = { [tlTarget.clip_id]: nextFav };
    const tlSelected = {};

    if (nextFav) {
      if (!tlTarget.selected) {
        tlTarget.selected = true;
        tlSelected[tlTarget.clip_id] = true;
      }
      if (ws.plan?.clips) {
        const planTarget = ws.plan.clips.find((c) => c.clip_id === clipId);
        if (planTarget) {
          planTarget.keep = true;
        } else {
          const matching = ws.plan.clips.filter(
            (c) => c.clip_id.replace(/__s\d+$/, "") === tlTarget.clip_id
          );
          if (matching.length > 0 && !matching.some((c) => c.keep)) {
            matching[0].keep = true;
          }
        }
      }
    }

    renderClipGallery();
    renderMonitor();
    renderSequencer();
    renderStep3Summary();
    await saveClipState(tlSelected, tlFavorites);
  }

  async function toggleClipKeep(clipId) {
    const ws = state.workspace;
    if (!ws) return;

    const baseId = clipId.replace(/__s\d+$/, "");
    const tlClips = ws.timeline?.clips || [];
    const tlTarget = tlClips.find((c) => c.clip_id === clipId) || tlClips.find((c) => c.clip_id === baseId);
    const tlSelected = {};
    const tlFavorites = {};

    if (ws.plan?.clips) {
      const target = ws.plan.clips.find((c) => c.clip_id === clipId);
      if (target) {
        target.keep = !target.keep;
        if (!target.keep && tlTarget?.favorite) {
          const anyKept = ws.plan.clips.some(
            (c) => c.keep && c.clip_id.replace(/__s\d+$/, "") === tlTarget.clip_id
          );
          if (!anyKept) {
            tlTarget.favorite = false;
            tlFavorites[tlTarget.clip_id] = false;
          }
        }
      } else if (tlTarget) {
        tlTarget.selected = !tlTarget.selected;
        tlSelected[tlTarget.clip_id] = tlTarget.selected;
        if (!tlTarget.selected && tlTarget.favorite) {
          tlTarget.favorite = false;
          tlFavorites[tlTarget.clip_id] = false;
        }
      }
    } else if (tlTarget) {
      tlTarget.selected = !tlTarget.selected;
      tlSelected[tlTarget.clip_id] = tlTarget.selected;
      if (!tlTarget.selected && tlTarget.favorite) {
        tlTarget.favorite = false;
        tlFavorites[tlTarget.clip_id] = false;
      }
    }

    renderClipGallery();
    renderMonitor();
    renderSequencer();
    renderStep3Summary();
    await saveClipState(tlSelected, tlFavorites);
  }

  /* ============================================================
   * Step 3: Styles, BGM & AI Director
   * ============================================================ */
  function renderStyles() {
    const rawStyles = state.workspace?.styles || state.bootstrap?.styles || [];
    const styles = rawStyles.slice();
    const planStyle = state.workspace?.plan?.style_name;
    if (planStyle && !styles.some((s) => s.name === planStyle)) {
      styles.unshift({
        name: planStyle,
        status: "ready",
        source_videos: [],
        ordering_strategy: "climax_at_drop",
        description: "当前载入的导演方案使用了此风格配方（可在台式机 styles/ 目录查看完整定义）。",
        _fromPlanOnly: true,
      });
    }
    const container = $("styleCards");
    if (styles.length === 0) {
      container.innerHTML = `<div class="empty-notice">未找到剪辑风格配置。</div>`;
      return;
    }

    container.innerHTML = styles
      .map((s) => {
        const isActive = s.name === state.selectedStyle;
        const isDefault = s.name === state.defaultStyle;
        const isNative = s.name === "native";
        const isReady = s.status === "ready";
        const refCount = (s.source_videos || []).length;
        const badge = s._fromPlanOnly
          ? `<span class="pill-tag ok">当前方案风格</span>`
          : isNative
            ? `<span class="pill-tag ok">内置受保护</span>`
            : isReady
              ? `<span class="pill-tag ok">就绪 · ${refCount} 参考</span>`
              : `<span class="pill-tag warn">待导入视频</span>`;
        const defaultTag = s._fromPlanOnly
          ? `<span class="pill-tag">来自导演方案</span>`
          : isDefault
            ? `<span class="pill-tag">当前默认</span>`
            : `<button class="style-default-btn" type="button" data-default-style="${esc(s.name)}">设为默认</button>`;

        return `
          <div class="style-card ${isActive ? "active" : ""}" data-style="${esc(s.name)}" role="button" tabindex="0">
            <div class="style-card-top">
              <span>${esc(s.name)}</span>
              ${badge}
            </div>
            <div class="field-desc">${esc(s.description || "自定义剪辑风格配方")}</div>
            <div class="style-card-foot">
              <span class="mono field-desc">${esc(s.ordering_strategy || "chronological")}</span>
              ${defaultTag}
            </div>
          </div>
        `;
      })
      .join("");

    container.querySelectorAll(".style-card").forEach((card) => {
      card.addEventListener("click", () => {
        state.selectedStyle = card.dataset.style;
        renderStyles();
        renderSequencer();
        renderStep3Summary();
        updateCliPreviews();
      });
    });

    container.querySelectorAll(".style-default-btn").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        const name = btn.dataset.defaultStyle;
        try {
          await apiJson("/api/styles/use", {
            method: "POST",
            body: JSON.stringify({ style_name: name }),
          });
          state.defaultStyle = name;
          state.selectedStyle = name;
          renderStyles();
          renderSequencer();
          updateCliPreviews();
        } catch (err) {
          showErrorBanner(`切换默认风格失败：${err.message}`);
        }
      });
    });
  }

  function renderBgmSelect() {
    const bgms = state.bootstrap?.bgm_files || [];
    const sel = $("bgmSelect");
    const opts = [`<option value="">不使用外置 BGM（保留原生游戏音）</option>`];
    const knownPaths = new Set();

    // If plan's bgm_path came from another PC, match by filename against local bgm/ directory
    if (state.bgmPath && !bgms.some((b) => b.path === state.bgmPath)) {
      const base = state.bgmPath.split(/[\\/]/).pop()?.toLowerCase();
      const matched = bgms.find((b) => b.name.toLowerCase() === base);
      if (matched) state.bgmPath = matched.path;
    }

    bgms.forEach((b) => {
      knownPaths.add(b.path);
      opts.push(`<option value="${esc(b.path)}">${esc(b.name)} (${b.size_mb} MB)</option>`);
    });
    if (state.bgmPath && !knownPaths.has(state.bgmPath)) {
      const baseName = state.bgmPath.split(/[\\/]/).pop() || state.bgmPath;
      opts.push(`<option value="${esc(state.bgmPath)}">${esc(baseName)}（方案指定）</option>`);
    }
    opts.push(`<option value="__custom__">手动输入自定义音频路径...</option>`);

    sel.innerHTML = opts.join("");
    sel.value = state.bgmPath || "";
    $("bgmCustomInput").classList.add("hidden");
    $("bgmStatusPill").textContent = state.bgmPath ? "已选择" : "无 BGM";
    $("bgmStatusPill").className = state.bgmPath ? "pill-tag ok" : "pill-tag";
  }

  function renderStep3Summary() {
    const ws = state.workspace;
    const plan = ws?.plan;
    const clips = getUnifiedClips();
    const kept = clips.filter((c) => c.keep);
    const localModel = state.bootstrap?.director_defaults?.local_model || "qwen3:8b";
    $("providerPill").textContent =
      state.provider === "local"
        ? `local · ${localModel}`
        : `${state.provider} / ${state.mode}`;

    if (state.selectedStyle === "native") {
      $("planReadyPill").textContent = "原生模式";
      $("planReadyPill").className = "pill-tag ok";
      $("directorSummary").textContent = `已选「native 原生无特效」风格：共 ${kept.length} 段高光将按比赛与回合顺序无损拼接，可直接进入压制导出。`;
      return;
    }

    if (plan) {
      $("planReadyPill").textContent = "方案就绪";
      $("planReadyPill").className = "pill-tag ok";
      const droppedCount = clips.length - kept.length;
      $("directorSummary").textContent =
        plan.reasoning_summary ||
        `${clips.length} 段候选保留 ${kept.length} 段（淘汰 ${droppedCount} 段）。可直接压制导出，或调整参数后重新运行 AI 导演。`;
    } else {
      $("planReadyPill").textContent = "待编排";
      $("planReadyPill").className = "pill-tag warn";
      $("directorSummary").textContent = `当前已载入 ${kept.length} 段高光，尚未生成「${state.selectedStyle}」风格的 AI 导演方案。点击下方按钮即可自动编排。`;
    }
  }

  /* ============================================================
   * Step 4: Export Presets & Equivalent CLI Bar
   * ============================================================ */
  function updateExportEstimates(durationSec) {
    const dur = Math.max(durationSec || 60, 10);
    const mbLight = Math.max(4, Math.round(dur * 0.36));
    const mbShare = Math.max(10, Math.round(dur * 0.94));
    const mbArchive = Math.max(35, Math.round(dur * 3.85));
    $("estLight").textContent = `约 ${mbLight} MB（微信直发）`;
    $("estShare").textContent = `约 ${mbShare} MB（画质体积平衡）`;
    $("estArchive").textContent = `约 ${mbArchive} MB（近无损收藏）`;
  }

  function updateCliPreviews() {
    const demoArgs = Array.from(state.selectedDemoPaths).map((p) => `"${p}"`).join(" ") || "<demo.dem>";
    const player = $("playerInput").value.trim() || "<玩家名>";
    const fast2k = $("fast2kCheck").checked ? " --fast-2k" : "";
    $("cliPreview1").textContent = `uv run cutcut analyze ${demoArgs} -p "${player}"${fast2k}`;

    const tlPaths = getActiveTimelinePaths();
    const tlArg = tlPaths.length ? tlPaths.map((p) => `"${p}"`).join(" ") : "work\\<项目>";
    const bgmFlag = state.bgmPath ? ` --bgm "${state.bgmPath}"` : "";
    const outSub = state.outputSubdir.trim();
    const outDirFlag = outSub ? ` -o "output\\${outSub}\\director_plan.json"` : "";
    $("cliPreview3").textContent =
      state.selectedStyle === "native"
        ? `uv run cutcut render ${tlArg}`
        : `uv run cutcut direct ${tlArg}${bgmFlag} --style ${state.selectedStyle} --provider ${state.provider} --mode ${state.mode} --timeout ${state.timeoutSec}${outDirFlag}`;

    const planPath =
      state.workspace?.director_plan_path ||
      (outSub ? `output\\${outSub}\\director_plan.json` : "output\\<项目>_director_plan.json");
    const aspectFlag = state.aspectRatio !== "16:9" ? ` --aspect ${state.aspectRatio}` : "";
    const vLayoutFlag =
      state.aspectRatio !== "16:9" && state.verticalLayout !== "blur_pad"
        ? ` --vertical-layout ${state.verticalLayout}`
        : "";
    if (state.selectedStyle === "native" || !state.workspace?.director_plan_path) {
      $("cliPreview4").textContent =
        `uv run cutcut render ${tlArg} --encoder ${state.encoder}${aspectFlag}${vLayoutFlag}`;
    } else {
      const snap = state.snapBeats ? " --snap-beats" : "";
      const shift =
        state.bgmShiftMs !== 0 ? ` --bgm-shift ${(state.bgmShiftMs / 1000).toFixed(2)}` : "";
      const dbg = state.beatDebug ? " --beat-debug" : "";
      const dry = $("produceDryRunCheck").checked ? " --dry-run" : "";
      $("cliPreview4").textContent =
        `uv run cutcut produce "${planPath}"${snap}${shift}${dbg}${aspectFlag}${vLayoutFlag}${dry}`;
    }
  }

  /* ============================================================
   * Live Beat Alignment Preview (debounced API call)
   * ============================================================ */
  function scheduleBeatPreview() {
    if (!state.workspace?.plan || state.selectedStyle === "native") return;
    clearTimeout(state.beatPreviewTimer);
    state.beatPreviewTimer = setTimeout(async () => {
      try {
        const rows = await apiJson("/api/studio/beat-preview", {
          method: "POST",
          body: JSON.stringify({
            plan: state.workspace.plan,
            bgm_shift_sec: state.bgmShiftMs / 1000,
            snap_beats: state.snapBeats,
            fps: state.bootstrap?.render_defaults?.fps || 60,
          }),
        });
        state.alignments = rows;
        renderSequencer();
        renderMonitor();
      } catch {
        // Keep current alignment view if preview calculation fails
      }
    }, 120);
  }

  /* ============================================================
   * Doctor Diagnostics Modal
   * ============================================================ */
  async function loadDoctor() {
    try {
      const rep = await apiJson("/api/doctor");
      state.doctor = rep;
      $("doctorBtnText").textContent = `环境体检 ${rep.ok_count}/${rep.total_count} 就绪`;
      const dot = $("doctorLedDot");
      dot.classList.toggle("warn", rep.ok_count < rep.total_count);

      const ffCheck = rep.items.find((it) => it.key === "ffmpeg");
      const nvencBadge = $("nvencBadge");
      if (nvencBadge && ffCheck) {
        if (ffCheck.status === "ok") {
          nvencBadge.textContent = "RTX NVENC 硬件加速";
          nvencBadge.className = "pill-tag ok";
        } else if (ffCheck.status === "warn") {
          nvencBadge.textContent = "软件编码模式";
          nvencBadge.className = "pill-tag warn";
        } else {
          nvencBadge.textContent = "本机未装 FFmpeg（可演练）";
          nvencBadge.className = "pill-tag";
        }
      }

      $("doctorBody").innerHTML = rep.items
        .map((it) => {
          const badgeCls = it.status === "ok" ? "ok" : it.status === "warn" ? "warn" : "offline";
          const badgeText = it.status === "ok" ? "已就绪" : it.status === "warn" ? "需注意" : "未就绪";
          return `
            <div class="field-row">
              <div>
                <strong>${esc(it.label)}</strong>
                <div class="field-desc">${esc(it.detail)}</div>
              </div>
              <span class="pill-tag ${badgeCls}">${badgeText}</span>
            </div>
          `;
        })
        .join("");
    } catch (err) {
      $("doctorBtnText").textContent = "体检失败";
      $("doctorBody").innerHTML = `<div class="field-desc">环境体检出错：${esc(err.message)}</div>`;
    }
  }

  /* ============================================================
   * SSE Job Streaming & Error Banner
   * ============================================================ */
  function showErrorBanner(msg) {
    const banner = $("jobBanner");
    banner.classList.remove("hidden");
    $("jobLed").className = "job-led failed";
    $("jobStage").textContent = "操作提示";
    $("jobPct").textContent = "";
    $("jobProgFill").style.width = "100%";
    $("jobLogBox").textContent = msg;
  }

  function clearJobWatchers() {
    if (state.activeEventSource) {
      state.activeEventSource.close();
      state.activeEventSource = null;
    }
    if (state.jobPollTimer) {
      clearTimeout(state.jobPollTimer);
      state.jobPollTimer = null;
    }
  }

  function watchJob(job, { onComplete, mirrorExport = false } = {}) {
    clearJobWatchers();

    state.activeJobId = job.job_id;
    state.softTimeoutAckJobId = null;
    let finalized = false;

    const banner = $("jobBanner");
    banner.classList.remove("hidden");
    const cancelBtn = $("cancelJobBtn");
    const timeoutModal = $("softTimeoutModal");
    cancelBtn.classList.add("hidden");
    cancelBtn.disabled = false;
    cancelBtn.textContent = "手动终止进程";
    timeoutModal.classList.remove("open");

    const applyStatus = (st) => {
      const pct = Math.round((st.progress || 0) * 100);
      $("jobLed").className = `job-led ${st.status}`;
      $("jobStage").textContent = st.stage || st.status;
      $("jobPct").textContent = `${pct}%`;
      $("jobProgFill").style.width = `${pct}%`;
      $("jobLogBox").textContent = (st.logs || []).join("\n");
      $("jobLogBox").scrollTop = $("jobLogBox").scrollHeight;

      if (st.status === "running" && st.soft_timed_out) {
        const tailText =
          st.latest_output || (st.logs || []).slice(-20).join("\n") || "（进程仍在后台运行）";
        $("softTimeoutLog").textContent = tailText;
        $("softTimeoutLog").scrollTop = $("softTimeoutLog").scrollHeight;
        if (state.softTimeoutAckJobId !== st.job_id) {
          timeoutModal.classList.add("open");
        } else if (st.can_cancel) {
          cancelBtn.classList.remove("hidden");
        }
      }

      if (st.status === "completed" || st.status === "failed") {
        timeoutModal.classList.remove("open");
        cancelBtn.classList.add("hidden");
        cancelBtn.disabled = false;
        cancelBtn.textContent = "手动终止进程";
        if (state.activeJobId === st.job_id) {
          state.activeJobId = null;
        }
      }

      if (mirrorExport) {
        $("exportPct").textContent =
          st.status === "completed" ? "完成" : st.status === "failed" ? "失败" : `${pct}%`;
        $("exportProg").style.width = `${pct}%`;
        const lastLog = (st.logs || [])[st.logs.length - 1] || st.stage || "";
        $("exportLog").textContent = st.final_output_path
          ? `输出文件：${st.final_output_path}`
          : lastLog;
      }
    };

    const finalize = async (st) => {
      if (finalized) return;
      finalized = true;
      clearJobWatchers();
      applyStatus(st);
      if (st.status === "completed" && onComplete) {
        try {
          await onComplete(st);
        } catch (err) {
          showErrorBanner(`任务已完成，但刷新界面状态失败：${err.message}`);
        }
      }
    };

    const handleUnreachable = (err) => {
      if (finalized || state.activeJobId !== job.job_id) return;
      finalized = true;
      clearJobWatchers();
      timeoutModal.classList.remove("open");
      cancelBtn.classList.add("hidden");
      cancelBtn.disabled = false;
      cancelBtn.textContent = "手动终止进程";
      if (state.activeJobId === job.job_id) {
        state.activeJobId = null;
      }
      const detail = err?.message || "服务暂不可达";
      const msg = `实时进度流已断开，且无法查询任务状态：${detail}`;
      $("jobLed").className = "job-led failed";
      $("jobStage").textContent = "连接中断";
      const logBox = $("jobLogBox");
      logBox.textContent = logBox.textContent ? `${logBox.textContent}\n${msg}` : msg;
      logBox.scrollTop = logBox.scrollHeight;
      if (mirrorExport) {
        $("exportPct").textContent = "中断";
        $("exportLog").textContent = msg;
      }
    };

    const pollAfterDisconnect = async () => {
      if (finalized || state.activeJobId !== job.job_id) return;
      try {
        const st = await apiJson(`/api/jobs/${encodeURIComponent(job.job_id)}`);
        if (finalized || state.activeJobId !== job.job_id) return;
        if (st.status === "completed" || st.status === "failed") {
          await finalize(st);
          return;
        }
        applyStatus(st);
        $("jobStage").textContent = `${st.stage || st.status}（连接中断，已切换轮询）`;
        state.jobPollTimer = setTimeout(pollAfterDisconnect, 1500);
      } catch (err) {
        handleUnreachable(err);
      }
    };

    if (job.status === "completed" || job.status === "failed") {
      finalize(job);
      return;
    }
    applyStatus(job);

    const es = new EventSource(`/api/jobs/${encodeURIComponent(job.job_id)}/events`);
    state.activeEventSource = es;
    es.onmessage = async (ev) => {
      if (finalized || state.activeJobId !== job.job_id) return;
      let st;
      try {
        st = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (st.status === "completed" || st.status === "failed") {
        await finalize(st);
      } else {
        applyStatus(st);
      }
    };
    es.onerror = () => {
      const isCurrent = state.activeEventSource === es;
      es.close();
      if (isCurrent) {
        state.activeEventSource = null;
      }
      if (!isCurrent || finalized || state.activeJobId !== job.job_id) return;
      pollAfterDisconnect();
    };
  }

  function renderSavedPlansSelect() {
    const saved = state.bootstrap?.saved_plans || [];
    const row = $("savedPlansRow");
    const sel = $("savedPlansSelect");
    if (!row || !sel) return;
    if (saved.length === 0) {
      row.classList.add("hidden");
      return;
    }
    row.classList.remove("hidden");
    const curPath = state.workspace?.director_plan_path || "";
    const opts = [`<option value="">选择已有方案...</option>`];
    saved.forEach((sp) => {
      opts.push(`<option value="${esc(sp.director_plan_path)}">${esc(sp.label)}</option>`);
    });
    sel.innerHTML = opts.join("");
    sel.value = saved.some((sp) => sp.director_plan_path === curPath) ? curPath : "";
  }

  /* ============================================================
   * Workspace Loading & Bootstrap
   * ============================================================ */
  async function loadWorkspace({ timelinePaths = [], directorPlanPath = null } = {}) {
    stopPlaybackSim();
    const ws = await apiJson("/api/studio/load-workspace", {
      method: "POST",
      body: JSON.stringify({
        timeline_paths: timelinePaths,
        director_plan_path: directorPlanPath,
      }),
    });
    state.workspace = ws;
    state.alignments = ws.alignments || [];
    state.activeClipId = null;

    const projectName = ws.project_dir.split(/[\\/]/).filter(Boolean).pop() || "workspace";
    const badgeName = ws.output_subdir ? `${projectName} / ${ws.output_subdir}` : projectName;
    $("workspaceBadge").textContent = badgeName;
    $("workspaceBadge").title = ws.director_plan_path || ws.project_dir;

    if (ws.output_subdir !== undefined) {
      state.outputSubdir = ws.output_subdir || "";
      $("outputSubdirInput").value = state.outputSubdir;
    }

    if (ws.timeline?.target_players?.length && !$("playerInput").value.trim()) {
      $("playerInput").value = ws.timeline.target_players[0];
    }

    if (ws.plan?.style_name) {
      state.selectedStyle = ws.plan.style_name;
    }
    if (ws.plan?.bgm_path) {
      state.bgmPath = ws.plan.bgm_path;
    } else if (!state.bgmPath && state.bootstrap?.bgm_files?.length) {
      state.bgmPath = state.bootstrap.bgm_files[0].path;
    }

    if (ws.plan?.provider && ["local", "codex", "agy", "rule"].includes(ws.plan.provider)) {
      state.provider = ws.plan.provider;
      syncSwitch("providerSwitch", state.provider);
    }

    renderStep1();
    renderStyles();
    renderBgmSelect();
    renderSavedPlansSelect();
    renderMonitor();
    renderClipGallery();
    renderSequencer();
    renderStep3Summary();
    updateCliPreviews();

    const hasInitialAlignments =
      Array.isArray(ws.alignments) &&
      ws.alignments.length > 0 &&
      state.bgmShiftMs === 0 &&
      !state.snapBeats;
    if (ws.plan && !hasInitialAlignments) {
      scheduleBeatPreview();
    }
  }

  function syncSwitch(containerId, val) {
    $(containerId)
      .querySelectorAll(".switch-opt")
      .forEach((btn) => btn.classList.toggle("active", btn.dataset.val === val));
  }

  async function refreshBootstrap({ preserveSelection } = {}) {
    const hadBootstrap = Boolean(state.bootstrap);
    const boot = await apiJson("/api/bootstrap");
    state.bootstrap = boot;
    state.defaultStyle = boot.director_defaults?.default_style || "native";
    const availableStyles = new Set((boot.styles || []).map((s) => s.name));
    const shouldPreserveStyle =
      (preserveSelection ?? (hadBootstrap && Boolean(state.workspace))) &&
      Boolean(state.selectedStyle) &&
      availableStyles.has(state.selectedStyle);
    if (!shouldPreserveStyle) {
      state.selectedStyle = state.defaultStyle;
    }
    state.provider = ["local", "codex", "agy", "rule"].includes(boot.director_defaults?.provider)
      ? boot.director_defaults.provider
      : "local";
    state.mode = boot.director_defaults?.mode === "fast" ? "fast" : "deep";
    state.timeoutSec = boot.director_defaults?.timeout_sec || 600;
    state.aspectRatio = ["16:9", "9:16", "both"].includes(boot.render_defaults?.aspect_ratio)
      ? boot.render_defaults.aspect_ratio
      : "16:9";
    state.verticalLayout = ["blur_pad", "crop"].includes(boot.render_defaults?.vertical_layout)
      ? boot.render_defaults.vertical_layout
      : "blur_pad";

    if (boot.initial_player) $("playerInput").value = boot.initial_player;
    $("minKillsSelect").value = String(boot.default_rules?.min_kills_per_round ?? 3);
    $("fast2kCheck").checked = Boolean(boot.default_rules?.include_fast_2k);
    $("clutchCheck").checked = Boolean(boot.default_rules?.include_clutches ?? true);
    $("quitAfterCheck").checked = Boolean(boot.quit_after_record ?? true);
    $("timeoutSelect").value = String(state.timeoutSec);
    const encSel = $("encoderSelect");
    const allowedEnc = new Set(Array.from(encSel.options).map((o) => o.value));
    const defaultEnc = boot.render_defaults?.encoder || "auto";
    state.encoder = allowedEnc.has(defaultEnc) ? defaultEnc : "auto";
    encSel.value = state.encoder;
    syncSwitch("providerSwitch", state.provider);
    syncSwitch("modeSwitch", state.mode);
    syncSwitch("aspectSwitch", state.aspectRatio);
    syncSwitch("verticalLayoutSwitch", state.verticalLayout);
    $("verticalLayoutRow").classList.toggle("hidden", state.aspectRatio === "16:9");

    if (boot.bgm_files?.length && !state.bgmPath) {
      state.bgmPath = boot.bgm_files[0].path;
    }
    if (boot.initial_demo) {
      state.selectedDemoPaths.add(boot.initial_demo);
    }
    renderStep1();
    renderStyles();
    renderBgmSelect();
    renderSavedPlansSelect();
    updateCliPreviews();
    return boot;
  }

  /* ============================================================
   * Event Wiring
   * ============================================================ */
  function bindEvents() {
    document.querySelectorAll(".step-key").forEach((btn) => {
      btn.addEventListener("click", () => setStep(Number(btn.dataset.step)));
    });
    document.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => setStep(Number(btn.dataset.goto)));
    });

    // Source tabs in Step 1
    $("sourceTabSwitch")
      .querySelectorAll(".switch-opt")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          const tab = btn.dataset.tab;
          $("sourceTabSwitch")
            .querySelectorAll(".switch-opt")
            .forEach((b) => b.classList.toggle("active", b === btn));
          $("projectsPane").classList.toggle("hidden", tab !== "projects");
          $("demosPane").classList.toggle("hidden", tab !== "demos");
        });
      });

    $("loadSelectedProjectsBtn").addEventListener("click", async () => {
      const paths = Array.from(state.selectedProjectPaths);
      if (paths.length === 0) {
        showErrorBanner("请先勾选至少 1 个已有对局项目。");
        return;
      }
      try {
        await loadWorkspace({ timelinePaths: paths });
      } catch (err) {
        showErrorBanner(`载入项目失败：${err.message}`);
      }
    });

    const addManualDemo = () => {
      const raw = $("manualDemoInput").value.trim();
      if (!raw) return;
      const name = raw.split(/[\\/]/).pop() || raw;
      state.customDemos.push({
        name,
        path: raw,
        size_mb: 0,
        compressed: name.toLowerCase().endsWith(".bz2"),
      });
      state.selectedDemoPaths.add(raw);
      $("manualDemoInput").value = "";
      renderStep1();
      updateCliPreviews();
    };
    $("addManualDemoBtn").addEventListener("click", addManualDemo);
    $("manualDemoInput").addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") addManualDemo();
    });

    $("runAnalyzeBtn").addEventListener("click", async () => {
      const demos = Array.from(state.selectedDemoPaths);
      const player = $("playerInput").value.trim();
      if (demos.length === 0) {
        showErrorBanner("请切换到「.dem 录像」并勾选至少 1 个录像文件。");
        return;
      }
      try {
        const job = await apiJson("/api/jobs/analyze-batch", {
          method: "POST",
          body: JSON.stringify({
            demo_paths: demos,
            player,
            rules: {
              ...(state.bootstrap?.default_rules || {}),
              min_kills_per_round: Number($("minKillsSelect").value),
              include_fast_2k: $("fast2kCheck").checked,
              include_clutches: $("clutchCheck").checked,
            },
          }),
        });
        watchJob(job, {
          onComplete: async (st) => {
            await refreshBootstrap({ preserveSelection: true });
            const tls =
              st.result_data?.timeline_paths?.length > 0
                ? st.result_data.timeline_paths
                : st.timeline_path
                  ? [st.timeline_path]
                  : [];
            if (tls.length > 0) {
              state.selectedProjectPaths = new Set(tls);
              await loadWorkspace({ timelinePaths: tls });
              setStep(2);
            }
          },
        });
      } catch (err) {
        showErrorBanner(`启动解析失败：${err.message}`);
      }
    });

    // Step 2: Filter pills & Record
    $("clipFilterPills")
      .querySelectorAll(".pill-btn")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.clipFilter = btn.dataset.filter;
          renderClipGallery();
        });
      });

    $("runRecordBtn").addEventListener("click", async () => {
      const tlPaths = getActiveTimelinePaths();
      if (tlPaths.length === 0) {
        showErrorBanner("当前未载入任何对局，请先在步骤 1 导入或解析。");
        return;
      }
      try {
        const job = await apiJson("/api/jobs/record", {
          method: "POST",
          body: JSON.stringify({
            timeline_paths: tlPaths,
            quit_after_record: $("quitAfterCheck").checked,
            force: $("recordForceCheck").checked,
            dry_run: $("recordDryRunCheck").checked,
          }),
        });
        watchJob(job, {
          onComplete: async () => {
            await refreshBootstrap({ preserveSelection: true });
            if (state.workspace) {
              await loadWorkspace({
                timelinePaths: getCurrentTimelinePaths(),
                directorPlanPath: state.workspace.director_plan_path,
              });
            }
          },
        });
      } catch (err) {
        showErrorBanner(`启动录制任务失败：${err.message}`);
      }
    });

    // Monitor Transport
    const stepClip = (delta) => {
      const kept = getUnifiedClips().filter((c) => c.keep);
      if (kept.length === 0) return;
      const curIdx = kept.findIndex((c) => c.clip_id === state.activeClipId);
      const nextIdx = curIdx < 0 ? 0 : (curIdx + delta + kept.length) % kept.length;
      selectClip(kept[nextIdx].clip_id);
    };
    $("prevClipBtn").addEventListener("click", () => stepClip(-1));
    $("nextClipBtn").addEventListener("click", () => stepClip(1));
    $("playSimBtn").addEventListener("click", () => {
      if (state.playTimer) {
        stopPlaybackSim();
        return;
      }
      if (!getUnifiedClips().some((c) => c.keep)) return;
      const btn = $("playSimBtn");
      btn.textContent = "停止试看";
      btn.classList.add("active");
      stepClip(1);
      state.playTimer = setInterval(() => stepClip(1), 950);
    });

    // Sequencer controls
    $("bgmShiftRange").addEventListener("input", (ev) => {
      state.bgmShiftMs = Number(ev.target.value);
      $("bgmShiftVal").textContent = `${state.bgmShiftMs >= 0 ? "+" : ""}${state.bgmShiftMs} ms`;
      updateCliPreviews();
      scheduleBeatPreview();
    });

    $("snapToggleBtn").addEventListener("click", () => {
      state.snapBeats = !state.snapBeats;
      $("snapToggleBtn").textContent = `60fps 自动踩拍：${state.snapBeats ? "开" : "关"}`;
      $("snapToggleBtn").classList.toggle("active", state.snapBeats);
      updateCliPreviews();
      scheduleBeatPreview();
    });

    $("clickToggleBtn").addEventListener("click", () => {
      state.beatDebug = !state.beatDebug;
      $("clickToggleBtn").textContent = `节拍器滴答试听：${state.beatDebug ? "开" : "关"}`;
      $("clickToggleBtn").classList.toggle("active", state.beatDebug);
      updateCliPreviews();
    });

    // Step 3: BGM, Provider, Mode, Timeout & Run Direct
    $("bgmSelect").addEventListener("change", (ev) => {
      const v = ev.target.value;
      if (v === "__custom__") {
        $("bgmCustomInput").classList.remove("hidden");
        $("bgmCustomInput").focus();
      } else {
        $("bgmCustomInput").classList.add("hidden");
        state.bgmPath = v;
        $("bgmStatusPill").textContent = v ? "已选择" : "无 BGM";
        $("bgmStatusPill").className = v ? "pill-tag ok" : "pill-tag";
        updateCliPreviews();
      }
    });
    $("bgmCustomInput").addEventListener("input", (ev) => {
      state.bgmPath = ev.target.value.trim();
      $("bgmStatusPill").textContent = state.bgmPath ? "自定义" : "无 BGM";
      updateCliPreviews();
    });

    $("providerSwitch")
      .querySelectorAll(".switch-opt")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.provider = btn.dataset.val;
          syncSwitch("providerSwitch", state.provider);
          renderStep3Summary();
          updateCliPreviews();
        });
      });

    $("modeSwitch")
      .querySelectorAll(".switch-opt")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.mode = btn.dataset.val;
          syncSwitch("modeSwitch", state.mode);
          renderStep3Summary();
          updateCliPreviews();
        });
      });

    $("timeoutSelect").addEventListener("change", (ev) => {
      state.timeoutSec = Number(ev.target.value);
      updateCliPreviews();
    });

    $("outputSubdirInput").addEventListener("input", (ev) => {
      state.outputSubdir = ev.target.value.trim();
      updateCliPreviews();
    });

    $("savedPlansSelect").addEventListener("change", async (ev) => {
      const targetPlan = ev.target.value;
      if (!targetPlan) return;
      try {
        await loadWorkspace({ directorPlanPath: targetPlan });
      } catch (err) {
        showErrorBanner(`切换已存方案失败：${err.message}`);
      }
    });

    $("runDirectBtn").addEventListener("click", async () => {
      const tlPaths = getActiveTimelinePaths();
      if (tlPaths.length === 0) {
        showErrorBanner("请先在步骤 1 载入至少 1 个对局项目。");
        return;
      }
      try {
        const job = await apiJson("/api/jobs/direct", {
          method: "POST",
          body: JSON.stringify({
            timeline_paths: tlPaths,
            bgm_path: state.bgmPath || null,
            style_ref: state.selectedStyle,
            provider: state.provider,
            mode: state.mode,
            timeout_sec: state.timeoutSec,
            output_subdir: state.outputSubdir || null,
          }),
        });
        watchJob(job, {
          onComplete: async (st) => {
            await refreshBootstrap({ preserveSelection: true });
            if (st.director_plan_path) {
              await loadWorkspace({ directorPlanPath: st.director_plan_path });
            }
          },
        });
      } catch (err) {
        showErrorBanner(`启动 AI 导演失败：${err.message}`);
      }
    });

    // Step 4: Presets, Encoder & Produce
    $("presetGrid")
      .querySelectorAll(".preset-btn")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.preset = btn.dataset.preset;
          $("presetGrid")
            .querySelectorAll(".preset-btn")
            .forEach((b) => b.classList.toggle("active", b === btn));
          updateCliPreviews();
        });
      });

    $("aspectSwitch")
      .querySelectorAll(".switch-opt")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.aspectRatio = btn.dataset.val;
          syncSwitch("aspectSwitch", state.aspectRatio);
          $("verticalLayoutRow").classList.toggle("hidden", state.aspectRatio === "16:9");
          updateCliPreviews();
        });
      });

    $("verticalLayoutSwitch")
      .querySelectorAll(".switch-opt")
      .forEach((btn) => {
        btn.addEventListener("click", () => {
          state.verticalLayout = btn.dataset.val;
          syncSwitch("verticalLayoutSwitch", state.verticalLayout);
          updateCliPreviews();
        });
      });

    $("encoderSelect").addEventListener("change", (ev) => {
      state.encoder = ev.target.value;
      updateCliPreviews();
    });
    $("produceDryRunCheck").addEventListener("change", updateCliPreviews);
    $("playerInput").addEventListener("input", updateCliPreviews);
    $("fast2kCheck").addEventListener("change", updateCliPreviews);

    $("runExportBtn").addEventListener("click", async () => {
      const useDirector =
        state.selectedStyle !== "native" && Boolean(state.workspace?.director_plan_path);
      const tlPaths = getActiveTimelinePaths();
      if (!useDirector && tlPaths.length === 0) {
        showErrorBanner("当前未载入可导出的时间轴或导演方案。");
        return;
      }
      try {
        const job = await apiJson("/api/jobs/produce", {
          method: "POST",
          body: JSON.stringify({
            director_plan_path: useDirector ? state.workspace.director_plan_path : null,
            timeline_paths: tlPaths,
            quality_preset: state.preset,
            encoder: state.encoder,
            aspect_ratio: state.aspectRatio,
            vertical_layout: state.verticalLayout,
            snap_beats: state.snapBeats,
            bgm_shift_sec: state.bgmShiftMs / 1000,
            beat_debug: state.beatDebug,
            dry_run: $("produceDryRunCheck").checked,
            output_subdir: state.outputSubdir || null,
          }),
        });
        watchJob(job, { mirrorExport: true });
      } catch (err) {
        showErrorBanner(`启动压制导出失败：${err.message}`);
      }
    });

    // Modals & Banner close
    $("closeJobBannerBtn").addEventListener("click", () => {
      $("jobBanner").classList.add("hidden");
    });

    $("confirmSoftTimeoutBtn").addEventListener("click", () => {
      state.softTimeoutAckJobId = state.activeJobId;
      $("softTimeoutModal").classList.remove("open");
      if (state.activeJobId) {
        $("cancelJobBtn").classList.remove("hidden");
      }
    });

    $("cancelJobBtn").addEventListener("click", async () => {
      const jid = state.activeJobId;
      if (!jid) return;
      const btn = $("cancelJobBtn");
      btn.disabled = true;
      btn.textContent = "正在终止...";
      try {
        await apiJson(`/api/jobs/${encodeURIComponent(jid)}/cancel`, { method: "POST" });
      } catch (err) {
        btn.disabled = false;
        btn.textContent = "手动终止进程";
        showErrorBanner(`手动终止失败：${err.message}`);
      }
    });

    $("openDoctorBtn").addEventListener("click", () => {
      $("doctorModal").classList.add("open");
      loadDoctor();
    });
    $("refreshDoctorBtn").addEventListener("click", loadDoctor);
    $("closeDoctorBtn").addEventListener("click", () => $("doctorModal").classList.remove("open"));
    $("doctorModal").addEventListener("click", (ev) => {
      if (ev.target === $("doctorModal")) $("doctorModal").classList.remove("open");
    });

    $("openImportStyleBtn").addEventListener("click", () => {
      $("importStyleModal").classList.add("open");
    });
    $("closeImportModalBtn").addEventListener("click", () => {
      $("importStyleModal").classList.remove("open");
    });
    $("importStyleModal").addEventListener("click", (ev) => {
      if (ev.target === $("importStyleModal")) $("importStyleModal").classList.remove("open");
    });

    $("submitImportStyleBtn").addEventListener("click", async () => {
      const styleName = $("styleNameInput").value.trim();
      const paths = $("stylePathsInput")
        .value.split(/\r?\n|,/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!styleName || paths.length === 0) {
        showErrorBanner("请填写风格名称和至少 1 个参考视频路径或目录。");
        return;
      }
      const useAfter = $("styleUseAfterCheck").checked;
      $("importStyleModal").classList.remove("open");
      try {
        const job = await apiJson("/api/jobs/style-import", {
          method: "POST",
          body: JSON.stringify({
            video_paths: paths,
            style_name: styleName,
            provider: $("styleImportProvider").value,
            use_after: useAfter,
          }),
        });
        watchJob(job, {
          onComplete: async () => {
            await refreshBootstrap({ preserveSelection: !useAfter });
            if (state.workspace) {
              await loadWorkspace({
                timelinePaths: getCurrentTimelinePaths(),
                directorPlanPath: state.workspace.director_plan_path,
              });
            }
          },
        });
      } catch (err) {
        showErrorBanner(`启动风格提取失败：${err.message}`);
      }
    });

    window.addEventListener("beforeunload", () => {
      stopPlaybackSim();
      clearJobWatchers();
      if (state.beatPreviewTimer) {
        clearTimeout(state.beatPreviewTimer);
        state.beatPreviewTimer = null;
      }
      if (state.saveHintTimer) {
        clearTimeout(state.saveHintTimer);
        state.saveHintTimer = null;
      }
    });
  }

  /* ============================================================
   * Boot Sequence
   * ============================================================ */
  async function init() {
    bindEvents();
    const urlStep = initialStepFromUrl();

    try {
      const boot = await refreshBootstrap();
      loadDoctor();

      const projects = boot.workspace_projects || [];
      if (boot.initial_demo) {
        const stem = boot.initial_demo
          .split(/[\\/]/)
          .pop()
          .replace(/\.dem(\.bz2)?$/i, "");
        const matchedProj = projects.find((p) => p.name.toLowerCase() === stem.toLowerCase());
        if (matchedProj) {
          state.selectedProjectPaths = new Set([matchedProj.timeline_path]);
          await loadWorkspace({
            timelinePaths: [matchedProj.timeline_path],
            directorPlanPath: matchedProj.director_plan_path,
          });
          setStep(urlStep || (matchedProj.director_plan_path ? 3 : 2));
        } else {
          const demoTabBtn = $("sourceTabSwitch").querySelector('[data-tab="demos"]');
          if (demoTabBtn) demoTabBtn.click();
          setStep(urlStep || 1);
        }
      } else if (projects.length > 0) {
        const preferred =
          projects.find((p) => p.director_plan_path) || projects[0];
        state.selectedProjectPaths = new Set([preferred.timeline_path]);
        await loadWorkspace({
          timelinePaths: [preferred.timeline_path],
          directorPlanPath: preferred.director_plan_path,
        });
        setStep(urlStep || (preferred.director_plan_path ? 3 : 2));
      } else {
        setStep(urlStep || 1);
      }
    } catch (err) {
      setStep(urlStep || 1);
      showErrorBanner(`初始化失败：${err.message}`);
    }
  }

  init();
})();
