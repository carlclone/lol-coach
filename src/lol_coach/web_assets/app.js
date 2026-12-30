(() => {
  "use strict";

  const state = {
    matches: [],
    summary: { total_matches: 0, total_analyses: 0, total_frames: 0, wins: 0, losses: 0, in_progress: 0 },
    reviewStats: {
      recent_window: 0,
      recent_reviewed: 0,
      recent_rate_pct: 0,
      target_pct: 50,
      meets_target: false,
      top_death_tags: [],
    },
    learningGoals: [],
    deathCauseTags: ["没看打野", "努力过度", "技能CD误判", "贪线贪镀层", "团战站位", "情绪上头"],
    matchesDir: "",
    selectedMatchId: null,
    selectedDetail: null,
    activeTab: "overview", // overview | review | timeline | pregame | scoreboard | markdown
    listFilter: "all", // all | unreviewed | live | win | lose | frames
    listSearch: "",
    timelineFilter: "all", // all | notified | manual | frames | silent | error
    timelineSearch: "",
    timelineDesc: true,
    coachRunning: false,
    activeMatchId: "",
    logsOpen: false,
    pendingDeleteId: null,
    lightbox: {
      open: false,
      items: [],
      index: 0,
      scale: 1,
      mode: "fit", // fit | actual | custom
      tx: 0,
      ty: 0,
      dragging: false,
      dragStartX: 0,
      dragStartY: 0,
    },
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    if (str === null || str === undefined) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function showToast(msg, kind = "ok") {
    const stack = $("toast-stack");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, 2800);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { error: text };
    }
    if (!res.ok) {
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  function formatShortDate(iso) {
    if (!iso) return "--";
    const s = String(iso).replace("T", " ");
    return s.slice(5, 16);
  }

  function formatFullDate(iso) {
    if (!iso) return "--";
    return String(iso).replace("T", " ").slice(0, 19);
  }

  function formatGoldDiff(diff) {
    const n = Number(diff || 0);
    if (n > 0) return `+${n}`;
    return String(n);
  }

  function resultBadgeHtml(match) {
    const res = String(match.result || "").toLowerCase();
    const status = String(match.status || "");
    if (status === "in_game") return `<span class="tag tag-live">对局进行中</span>`;
    if (status === "pregame") return `<span class="tag tag-draft">选人阶段</span>`;
    if (res === "win") return `<span class="tag tag-win">胜利</span>`;
    if (res === "lose" || res === "loss") return `<span class="tag tag-lose">失败</span>`;
    if (status === "ended_in_champ_select") return `<span class="tag tag-draft">选人结束</span>`;
    if (status === "interrupted") return `<span class="tag tag-warn">中途保存</span>`;
    return `<span class="tag tag-neutral">${esc(match.status_label || "已完成")}</span>`;
  }

  function urgencyInfo(dec) {
    if (dec && dec.raw_error) {
      return { cls: "urg-error", badgeCls: "tag-lose", label: "分析失败" };
    }
    const u = String((dec && dec.urgency) || "medium").toLowerCase();
    if (u === "high") return { cls: "urg-high", badgeCls: "tag-high", label: "高紧急" };
    if (u === "low") return { cls: "urg-low", badgeCls: "tag-low", label: "低优先" };
    return { cls: "urg-medium", badgeCls: "tag-medium", label: "常规" };
  }

  function heroInitial(name) {
    const s = String(name || "?").trim();
    return s ? s.slice(0, 1).toUpperCase() : "?";
  }

  // ---------------- Status & Live Coach ----------------

  async function refreshStatus() {
    try {
      const data = await api("/api/status");
      const coach = data.coach || {};
      const cfg = data.config || {};
      state.coachRunning = Boolean(coach.running);
      state.activeMatchId = data.active_match_id || "";

      const pill = $("coach-status-pill");
      const text = $("coach-status-text");
      const toggleBtn = $("btn-coach-toggle");
      const toggleLbl = $("btn-coach-toggle-label");
      const manualBtn = $("btn-manual-analyze");
      const overlayBtn = $("btn-toggle-overlay");

      if (state.coachRunning) {
        if (data.active_match_status === "in_game") {
          pill.dataset.state = "live";
          text.textContent = `对局监听中 · PID ${coach.pid}`;
        } else if (data.active_match_status === "pregame") {
          pill.dataset.state = "live";
          text.textContent = `选人阶段 · PID ${coach.pid}`;
        } else {
          pill.dataset.state = "running";
          text.textContent = `教练运行中 · PID ${coach.pid}`;
        }
        toggleBtn.classList.remove("btn-primary");
        toggleBtn.classList.add("btn-stop");
        toggleBtn.querySelector(".btn-icon").textContent = "■";
        toggleLbl.textContent = "停止实时教练";
        manualBtn.disabled = false;
        overlayBtn.disabled = false;
      } else {
        pill.dataset.state = "stopped";
        text.textContent = "实时教练未启动";
        toggleBtn.classList.remove("btn-stop");
        toggleBtn.classList.add("btn-primary");
        toggleBtn.querySelector(".btn-icon").textContent = "▶";
        toggleLbl.textContent = "启动实时教练";
        manualBtn.disabled = true;
        overlayBtn.disabled = true;
      }

      $("kbd-hotkey").textContent = cfg.hotkey || "F8";
      $("kbd-plan-hotkey").textContent = cfg.plan_hotkey || "F7";
      const modelDesc = cfg.opening_model
        ? `${cfg.model || "-"} (局前: ${cfg.opening_model})`
        : cfg.model || "-";
      $("config-subtitle").textContent = `模型: ${modelDesc} · 代理: ${cfg.http_proxy || "直连"}`;
      if (cfg.matches_dir) {
        $("empty-matches-dir").textContent = cfg.matches_dir;
      }

      renderLogs(coach.logs || [], coach);
    } catch (err) {
      console.error("refreshStatus failed:", err);
    }
  }

  function renderLogs(logs, coach) {
    $("log-count-badge").textContent = String(logs.length);
    $("log-meta-info").textContent = coach.running
      ? `PID ${coach.pid} · 启动于 ${formatShortDate(coach.started_at)}`
      : coach.last_exit_code !== null && coach.last_exit_code !== undefined
      ? `上次退出码 ${coach.last_exit_code}`
      : "未运行";

    const box = $("log-lines");
    const wasAtBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    if (!logs.length) {
      box.innerHTML = `<div class="muted">暂无日志。点击「启动实时教练」后将在此实时显示监听状态与分析输出。</div>`;
      return;
    }
    box.innerHTML = logs
      .map(
        (item) =>
          `<div class="log-line level-${esc(item.level || "info")}"><span class="log-time">${esc(
            item.time
          )}</span><span>${esc(item.text)}</span></div>`
      )
      .join("");
    if (wasAtBottom) {
      box.scrollTop = box.scrollHeight;
    }
  }

  // ---------------- Match List ----------------

  async function refreshMatches({ keepSelection = true, reloadDetail = false } = {}) {
    const data = await api("/api/matches");
    state.matches = data.matches || [];
    state.summary = data.summary || state.summary;
    state.reviewStats = data.review_stats || state.reviewStats;
    state.learningGoals = data.learning_goals || [];
    if (Array.isArray(data.death_cause_tags) && data.death_cause_tags.length) {
      state.deathCauseTags = data.death_cause_tags;
    }
    state.matchesDir = data.matches_dir || "";

    $("kpi-total-matches").textContent = String(state.summary.total_matches || 0);
    $("kpi-total-analyses").textContent = String(state.summary.total_analyses || 0);
    $("kpi-total-frames").textContent = String(state.summary.total_frames || 0);
    renderMindsetStrip();

    if (state.matches.length === 0) {
      state.selectedMatchId = null;
      state.selectedDetail = null;
      renderMatchList();
      $("empty-state").classList.remove("hidden");
      $("match-detail").classList.add("hidden");
      return;
    }

    $("empty-state").classList.add("hidden");
    $("match-detail").classList.remove("hidden");

    const exists = state.matches.some((m) => m.match_id === state.selectedMatchId);
    if (!keepSelection || !exists) {
      state.selectedMatchId = state.matches[0].match_id;
      reloadDetail = true;
    }

    renderMatchList();
    if (reloadDetail && state.selectedMatchId) {
      await loadMatchDetail(state.selectedMatchId);
    }
  }

  function renderMindsetStrip() {
    const rs = state.reviewStats || {};
    const rateEl = $("mindset-review-rate");
    if (rateEl) {
      const win = rs.recent_window || 0;
      const rev = rs.recent_reviewed || 0;
      const pct = rs.recent_rate_pct || 0;
      const target = rs.target_pct || 50;
      rateEl.textContent = win > 0 ? `${pct}% (${rev}/${win}) · 目标≥${target}%` : "暂无已完赛对局";
      rateEl.classList.toggle("met", Boolean(rs.meets_target));
    }

    const tagsEl = $("mindset-top-tags");
    if (tagsEl) {
      const topTags = rs.top_death_tags || [];
      if (!topTags.length) {
        tagsEl.innerHTML = `<span class="muted" style="font-size:11px">完成死亡复盘后将统计高频可控失误 Top 3</span>`;
      } else {
        tagsEl.innerHTML = topTags
          .map((t) => `<span class="tag tag-lose">${esc(t.tag)} ×${t.count}</span>`)
          .join("");
      }
    }

    const goalsEl = $("mindset-goals-display");
    if (goalsEl) {
      const goals = state.learningGoals || [];
      if (!goals.length) {
        goalsEl.innerHTML = `<span class="muted" style="font-size:11.5px">未设定（建议每局设 1~2 个刻意练习目标）</span>`;
      } else {
        goalsEl.innerHTML = goals
          .map((g, i) => `<div class="mindset-goal-item">${i + 1}. ${esc(g)}</div>`)
          .join("");
      }
    }
  }

  function getFilteredMatches() {
    const q = state.listSearch.trim().toLowerCase();
    return state.matches.filter((m) => {
      if (
        state.listFilter === "unreviewed" &&
        (m.reviewed || !["completed", "interrupted"].includes(m.status))
      ) {
        return false;
      }
      if (state.listFilter === "live" && !["pregame", "in_game"].includes(m.status)) return false;
      if (state.listFilter === "win" && String(m.result || "").toLowerCase() !== "win") return false;
      if (state.listFilter === "lose" && !["lose", "loss"].includes(String(m.result || "").toLowerCase())) {
        return false;
      }
      if (state.listFilter === "frames" && !(m.stats && m.stats.archived_frames_count > 0)) return false;
      if (!q) return true;
      const hay = [
        m.match_id,
        m.champion,
        m.position_label,
        m.mode,
        m.latest_direction,
        m.result_label,
        m.status_label,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }

  function renderMatchList() {
    const container = $("match-list");
    const items = getFilteredMatches();
    if (!items.length) {
      container.innerHTML = `<div class="match-list-empty">${
        state.matches.length ? "没有符合筛选条件的对局记录" : "暂无归档对局"
      }</div>`;
      return;
    }

    container.innerHTML = items
      .map((m) => {
        const selected = m.match_id === state.selectedMatchId ? "selected" : "";
        const kdaTxt = m.kda ? `KDA ${m.kda}` : "选人记录";
        const durTxt = m.duration_text || "--:--";
        const preview = m.latest_direction
          ? `<div class="match-item-preview" title="${esc(m.latest_direction)}">[${esc(
              m.latest_game_time || "--:--"
            )}] ${esc(m.latest_direction)}</div>`
          : "";
        return `
          <button class="match-item ${selected}" type="button" data-match-id="${esc(m.match_id)}">
            <div class="match-item-top">
              <div class="match-hero-group">
                <div class="hero-avatar">${esc(heroInitial(m.champion))}</div>
                <div style="min-width:0">
                  <div class="match-hero-name">${esc(m.champion)}</div>
                  <div class="match-sub-meta">
                    <span>${esc(m.position_label)}</span>
                    <span>·</span>
                    <span>${esc(m.mode)}</span>
                  </div>
                </div>
              </div>
              ${resultBadgeHtml(m)}
            </div>
            <div class="match-item-mid">
              <span>${esc(kdaTxt)} · ${esc(durTxt)}</span>
              <span>分析 ${m.stats.total_analyses} · 图 ${m.stats.archived_frames_count}</span>
            </div>
            <div class="match-item-mid" style="margin-top:3px;color:var(--text-muted)">
              <span>${esc(formatShortDate(m.created_at))}</span>
              <span>${
                m.reviewed
                  ? `<span style="color:#34d399;font-weight:600">✓ 已复盘</span>`
                  : ["completed", "interrupted"].includes(m.status)
                  ? `<span style="color:#fbbf24">待复盘</span>`
                  : esc(m.score || "")
              }</span>
            </div>
            ${preview}
          </button>
        `;
      })
      .join("");
  }

  // ---------------- Match Detail ----------------

  async function loadMatchDetail(matchId, { preserveScroll = false } = {}) {
    const pane = $("detail-pane");
    const prevScroll = preserveScroll ? pane.scrollTop : 0;
    try {
      const detail = await api(`/api/matches/${encodeURIComponent(matchId)}`);
      state.selectedMatchId = matchId;
      state.selectedDetail = detail;
      renderMatchList();
      renderMatchDetail();
      if (preserveScroll) {
        pane.scrollTop = prevScroll;
      } else {
        pane.scrollTop = 0;
      }
    } catch (err) {
      showToast(err.message, "err");
    }
  }

  function renderMatchDetail() {
    const d = state.selectedDetail;
    const container = $("match-detail");
    if (!d) {
      container.innerHTML = "";
      return;
    }

    const player = d.player || {};
    const game = d.game || {};
    const stats = d.stats || {};
    const summary = d.final_summary || d.opening_lineup || null;
    const me = summary && summary.me ? summary.me : null;
    const obj = summary && summary.objectives ? summary.objectives : {};
    const analyses = d.analyses || [];
    const pickRecs = (d.draft && d.draft.pick_recommendations) || [];
    const plan = d.pregame_plan && d.pregame_plan.role_identity ? d.pregame_plan : null;

    const champ = player.champion || "待选英雄";
    const pos = player.position_label || player.position || "未知分路";
    const mode = game.mode || "DRAFT";
    const sideTag = player.side ? `<span class="tag tag-neutral">${esc(player.side)}</span>` : "";

    const myStatsMain = me
      ? `Lv${me.level || 1} · ${me.kills || 0}/${me.deaths || 0}/${me.assists || 0}`
      : "暂无战绩";
    const myItems = me && me.major_items && me.major_items.length ? me.major_items.join("、") : "无成装记录";
    const myStatsSub = me
      ? `CS ${me.cs || 0} · 视野 ${me.ward_score || 0} · ${myItems}`
      : "对局尚未进入或无实时数据";

    const teamMain = summary && summary.score
      ? `${summary.score}（差 ${formatGoldDiff(summary.item_gold_diff)}）`
      : "暂无比分";
    const teamSub = summary
      ? `小龙 ${obj.ally_dragons || 0}:${obj.enemy_dragons || 0} · 推塔 ${obj.ally_turrets || 0}:${
          obj.enemy_turrets || 0
        } · 大龙 ${obj.ally_barons || 0}:${obj.enemy_barons || 0}`
      : "进入对局后自动采集";

    const aiMain = `共 ${stats.total_analyses || 0} 次 · 截图 ${stats.archived_frames_count || 0} 张`;
    const aiSub = `弹窗 ${stats.notified_count || 0} · 手动 ${stats.manual_count || 0} · 失败 ${
      stats.error_count || 0
    } · 均耗 ${Number(stats.avg_latency_sec || 0).toFixed(2)}s`;

    const deathAnalyses = analyses.filter((a) => a.is_death);
    const isReviewed = Boolean(d.review && d.review.reviewed);
    const tabs = [
      { id: "overview", label: "复盘总览" },
      { id: "review", label: `死亡复盘${isReviewed ? " ✓" : deathAnalyses.length ? ` (${deathAnalyses.length})` : ""}` },
      { id: "timeline", label: `局中时间线 (${analyses.length})` },
      { id: "pregame", label: `局前 BP 与战术` },
      { id: "scoreboard", label: "双方战绩表" },
      { id: "markdown", label: "Markdown 原文" },
    ];

    let tabBodyHtml = "";
    if (state.activeTab === "overview") {
      tabBodyHtml = `
        ${plan ? `<section class="section-block"><div class="section-header"><h3 class="section-title">局前战术简报</h3></div>${renderPlanCardHtml(plan, champ)}</section>` : ""}
        <section class="section-block">
          <div class="section-header">
            <h3 class="section-title">局中宏观分析时间线（共 ${analyses.length} 条）</h3>
          </div>
          ${renderTimelineBlockHtml(analyses, { showControls: true })}
        </section>
        ${summary ? `<section class="section-block"><div class="section-header"><h3 class="section-title">${d.final_summary ? "最终阵容与战绩" : "开局双方阵容"}</h3></div>${renderScoreboardHtml(summary, player.champion)}</section>` : ""}
      `;
    } else if (state.activeTab === "review") {
      tabBodyHtml = renderDeathReviewHtml(d, deathAnalyses);
    } else if (state.activeTab === "timeline") {
      tabBodyHtml = `
        <section class="section-block">
          ${renderTimelineBlockHtml(analyses, { showControls: true })}
        </section>
      `;
    } else if (state.activeTab === "pregame") {
      tabBodyHtml = `
        <section class="section-block">
          <div class="section-header"><h3 class="section-title">局前战术简报</h3></div>
          ${plan ? renderPlanCardHtml(plan, champ) : `<div class="muted">本局未生成局前战术简报。</div>`}
        </section>
        <section class="section-block">
          <div class="section-header"><h3 class="section-title">BP 英雄推荐历史 (${pickRecs.length})</h3></div>
          ${renderBpRecsHtml(pickRecs)}
        </section>
      `;
    } else if (state.activeTab === "scoreboard") {
      tabBodyHtml = summary
        ? `<section class="section-block">${renderScoreboardHtml(summary, player.champion)}</section>`
        : `<div class="muted">本局暂无双方战绩数据。</div>`;
    } else if (state.activeTab === "markdown") {
      tabBodyHtml = `
        <div class="md-box">
          <div class="md-box-head">
            <span class="muted">report.md · UTF-8</span>
            <div style="display:flex;gap:8px">
              <button class="btn btn-xs btn-ghost" id="btn-copy-md" type="button">复制 Markdown</button>
              <a class="btn btn-xs btn-gold" href="/api/matches/${encodeURIComponent(d.match_id)}/report.md">下载 report.md</a>
            </div>
          </div>
          <pre class="md-pre">${esc(d.report_md || "")}</pre>
        </div>
      `;
    }

    container.innerHTML = `
      <section class="detail-hero">
        <div class="detail-hero-top">
          <div>
            <div class="detail-title-row">
              <h1 class="detail-title">${esc(champ)}</h1>
              <span class="tag tag-gold">${esc(pos)}</span>
              <span class="tag tag-neutral">${esc(mode)}</span>
              ${sideTag}
              ${resultBadgeHtml(d)}
            </div>
            <div class="detail-meta-line">
              <span>归档 <code>${esc(d.match_id)}</code></span>
              <span>创建 ${esc(formatFullDate(d.created_at))}</span>
              ${d.ended_at ? `<span>结束 ${esc(formatFullDate(d.ended_at))}</span>` : ""}
              ${game.duration_text ? `<span>时长 <strong>${esc(game.duration_text)}</strong></span>` : ""}
              ${d.model ? `<span>模型 <code>${esc(d.model)}</code></span>` : ""}
            </div>
          </div>
          <div class="detail-actions">
            <a class="btn btn-gold" href="/api/matches/${encodeURIComponent(d.match_id)}/report.md">导出 Markdown</a>
            <button class="btn btn-ghost" id="btn-open-match-dir" type="button">打开文件夹</button>
            <button class="btn btn-danger" id="btn-delete-match" type="button">删除记录</button>
          </div>
        </div>

        <div class="metrics-grid">
          <div class="metric-box">
            <div class="metric-box-label">我的战绩</div>
            <div class="metric-box-main">${esc(myStatsMain)}</div>
            <div class="metric-box-sub">${esc(myStatsSub)}</div>
          </div>
          <div class="metric-box">
            <div class="metric-box-label">团队比分与资源</div>
            <div class="metric-box-main">${esc(teamMain)}</div>
            <div class="metric-box-sub">${esc(teamSub)}</div>
          </div>
          <div class="metric-box">
            <div class="metric-box-label">AI 分析统计</div>
            <div class="metric-box-main">${esc(aiMain)}</div>
            <div class="metric-box-sub">${esc(aiSub)}</div>
          </div>
        </div>
      </section>

      <nav class="tabs-bar" id="detail-tabs">
        ${tabs
          .map(
            (t) =>
              `<button class="tab-btn ${state.activeTab === t.id ? "active" : ""}" data-tab="${
                t.id
              }" type="button">${esc(t.label)}</button>`
          )
          .join("")}
      </nav>

      <div id="detail-tab-body">${tabBodyHtml}</div>
    `;

    bindDetailEvents();
  }

  function renderDeathReviewHtml(detail, deathAnalyses) {
    const review = detail.review || {};
    const tagsPool =
      (Array.isArray(detail.death_cause_tags) && detail.death_cause_tags.length
        ? detail.death_cause_tags
        : state.deathCauseTags) || [];
    const matchGoals =
      Array.isArray(detail.learning_goals) && detail.learning_goals.length
        ? detail.learning_goals
        : state.learningGoals || [];
    const currentRating = review.goal_rating || "";
    const primaryTags = new Set(review.primary_tags || []);
    const notesByIndex = new Map();
    for (const dn of review.death_notes || []) {
      notesByIndex.set(Number(dn.index), dn);
    }

    const deathsHtml = deathAnalyses.length
      ? deathAnalyses
          .map((item) => {
            const dec = item.decision || {};
            const snap = item.snapshot || {};
            const saved = notesByIndex.get(Number(item.index)) || { tags: [], note: "" };
            const savedTags = new Set(saved.tags || []);
            const hasPre = Boolean(item.pre_death_screenshot_exists && item.pre_death_screenshot_url);
            const hasDeath = Boolean(item.screenshot_exists && item.screenshot_url);

            const shotsHtml =
              hasPre || hasDeath
                ? `
                  <div class="death-shots-grid">
                    ${
                      hasPre
                        ? `
                          <div class="death-shot-box">
                            <div class="death-shot-label">死前关键画面 (${esc(item.pre_death_game_time || "阵亡前")})</div>
                            <button class="thumb-btn" type="button" data-open-url="${esc(item.pre_death_screenshot_url)}" data-open-title="死前画面 [${esc(item.pre_death_game_time || item.game_time)}]" data-open-caption="${esc(dec.direction || "阵亡前 5~10 秒关键站位与小地图")}">
                              <img src="${esc(item.pre_death_screenshot_url)}" alt="死前画面" loading="lazy" />
                              <div class="thumb-overlay">点击放大看打野位置与站位</div>
                            </button>
                          </div>
                        `
                        : ""
                    }
                    ${
                      hasDeath
                        ? `
                          <div class="death-shot-box">
                            <div class="death-shot-label" style="color:#fda4af">阵亡瞬间 (${esc(item.game_time || "--:--")})</div>
                            <button class="thumb-btn" type="button" data-open-url="${esc(item.screenshot_url)}" data-open-title="阵亡瞬间 [${esc(item.game_time || "--:--")}]" data-open-caption="${esc(dec.direction || item.trigger_reason || "")}">
                              <img src="${esc(item.screenshot_url)}" alt="阵亡画面" loading="lazy" />
                              <div class="thumb-overlay">点击放大查看</div>
                            </button>
                          </div>
                        `
                        : ""
                    }
                  </div>
                `
                : `<div class="muted" style="font-size:12px;margin:6px 0">该次阵亡未归档截图</div>`;

            return `
              <div class="death-item-card" data-death-index="${item.index}" data-death-time="${esc(item.game_time || "")}">
                <div class="analysis-head">
                  <span class="time-pill">阵亡 #${item.index} · ${esc(item.game_time || "--:--")}</span>
                  ${snap.score ? `<span class="tag tag-neutral">${esc(snap.score)} (差 ${formatGoldDiff(snap.item_gold_diff)})</span>` : ""}
                  ${dec.direction ? `<span class="tag tag-medium">AI建议: ${esc(dec.direction)}</span>` : ""}
                </div>
                ${shotsHtml}
                <div class="muted" style="font-size:12px;margin-top:6px">这波阵亡的可控失误原因（只找自身可控因素）：</div>
                <div class="tag-toggle-group">
                  ${tagsPool
                    .map(
                      (tag) =>
                        `<button class="tag-toggle death-tag-btn ${savedTags.has(tag) ? "active" : ""}" type="button" data-tag="${esc(
                          tag
                        )}">${esc(tag)}</button>`
                    )
                    .join("")}
                </div>
                <input
                  class="form-input form-input-sm death-note-input"
                  type="text"
                  placeholder="一句话复盘：如果重来，3 秒前我应该怎么做？"
                  value="${esc(saved.note || "")}"
                />
              </div>
            `;
          })
          .join("")
      : `<div class="muted" style="padding:8px 0">本局未记录阵亡触发点（可能为 0 死亡或阵亡处于冷却期），仍可在下方完成本局学习目标与四步法复盘。</div>`;

    return `
      <div class="review-panel" id="death-review-form">
        <div class="review-card">
          <div class="review-card-head">
            <div>
              <h3 class="section-title">1. 本局学习目标完成度（Process &gt; LP）</h3>
              <div class="muted" style="font-size:12px;margin-top:4px">
                ${
                  matchGoals.length
                    ? `本局目标：${matchGoals.map((g, i) => `${i + 1}) ${esc(g)}`).join(" ； ")}`
                    : "本局未设定学习目标（可在左侧面板设定 1~2 条，下局自动注入局前与局中教练）"
                }
              </div>
            </div>
            ${review.reviewed ? `<span class="tag tag-win">已复盘 · ${esc(formatShortDate(review.reviewed_at))}</span>` : `<span class="tag tag-warn">待复盘</span>`}
          </div>
          <div class="rating-group" id="review-rating-group">
            <button class="rating-btn ${currentRating === "done" ? "active" : ""}" type="button" data-rating="done">✓ 已做到</button>
            <button class="rating-btn ${currentRating === "partial" ? "active" : ""}" type="button" data-rating="partial">◐ 部分做到</button>
            <button class="rating-btn ${currentRating === "missed" ? "active" : ""}" type="button" data-rating="missed">✕ 未做到</button>
          </div>
        </div>

        <div class="review-card">
          <div class="review-card-head">
            <h3 class="section-title">2. 阵亡与关键失误复盘（共 ${deathAnalyses.length} 次记录 · 精彩操作不复盘）</h3>
          </div>
          ${deathsHtml}
        </div>

        <div class="review-card">
          <div class="review-card-head">
            <h3 class="section-title">3. 四步法总结 → 转化为下一局学习目标</h3>
          </div>
          <div class="muted" style="font-size:12px;margin-bottom:6px">本局主要可控失误标签（将计入左侧高频失误 Top 3）：</div>
          <div class="tag-toggle-group" id="review-primary-tags">
            ${tagsPool
              .map(
                (tag) =>
                  `<button class="tag-toggle primary-tag-btn ${primaryTags.has(tag) ? "active" : ""}" type="button" data-tag="${esc(
                    tag
                  )}">${esc(tag)}</button>`
              )
              .join("")}
          </div>
          <div class="form-field" style="margin-top:10px">
            <label for="review-takeaway-input">下局改进动作（一句话，越具体越易形成肌肉记忆）</label>
            <input
              id="review-takeaway-input"
              class="form-input"
              type="text"
              placeholder="例如：3:15 前插河道眼，没看到敌方打野露头不过河道中线"
              value="${esc(review.next_game_takeaway || "")}"
            />
          </div>
          <div class="review-actions-bar">
            <button class="btn btn-gold" id="btn-save-review" type="button">保存复盘</button>
            <button class="btn btn-primary" id="btn-save-review-as-goal" type="button">保存并设为下局学习目标</button>
          </div>
        </div>
      </div>
    `;
  }

  function renderPlanCardHtml(plan, champ) {
    const srcLabel = plan.source === "champ_select" ? "选人定阵生成" : "开局兜底生成";
    const wrText =
      plan.win_probability != null || plan.winrate_assessment
        ? `${plan.win_probability != null ? `预估 ${plan.win_probability}% · ` : ""}${plan.winrate_assessment || ""}`
        : "";
    const wrColor =
      plan.win_probability != null && plan.win_probability < 40
        ? "#fb7185"
        : plan.win_probability != null && plan.win_probability < 45
          ? "#fbbf24"
          : plan.win_probability != null && plan.win_probability >= 53
            ? "#34d399"
            : "#38bdf8";
    const dodgeColor =
      (plan.dodge_advice || "").includes("强烈建议秒退") || (plan.win_probability != null && plan.win_probability < 40)
        ? "#fb7185"
        : (plan.dodge_advice || "").includes("可考虑秒退") || (plan.win_probability != null && plan.win_probability < 45)
          ? "#fbbf24"
          : "#34d399";
    const cells = [
      { label: "胜算与胜率", color: wrColor, text: wrText },
      { label: "秒退建议", color: dodgeColor, text: plan.dodge_advice },
      { label: "制胜条件", color: "#2dd4bf", text: plan.win_condition },
      { label: "技能核心用法", color: "#c084fc", text: plan.skill_tips },
      { label: "前期 (0-14m)", color: "#38bdf8", text: plan.early_game },
      { label: "中期 (14-25m)", color: "#34d399", text: plan.mid_game },
      { label: "后期 (25m+)", color: "#fbbf24", text: plan.late_game },
      { label: "团战打法", color: "#fb7185", text: plan.teamfight_plan },
    ].filter((c) => c.text);

    return `
      <div class="plan-card">
        <div class="plan-identity">
          <span class="tag tag-draft" style="margin-right:8px">${esc(champ)} · ${esc(srcLabel)} · ${Number(
            plan.duration_sec || 0
          ).toFixed(1)}s</span>
          身份定位：${esc(plan.role_identity)}
        </div>
        <div class="plan-grid">
          ${cells
            .map(
              (c) => `
            <div class="plan-cell">
              <div class="plan-cell-label" style="color:${c.color}">${esc(c.label)}</div>
              <div class="plan-cell-body">${esc(c.text)}</div>
            </div>
          `
            )
            .join("")}
        </div>
        ${
          plan.compact_memory
            ? `<div class="plan-memory"><strong>局中继承记忆：</strong>${esc(plan.compact_memory)}</div>`
            : ""
        }
      </div>
    `;
  }

  function renderBpRecsHtml(pickRecs) {
    if (!pickRecs.length) {
      return `<div class="muted">本局未记录选人阶段 BP 英雄推荐。</div>`;
    }
    return pickRecs
      .map((rec, idx) => ({ rec, num: idx + 1 }))
      .reverse()
      .map(
        ({ rec, num }) => `
        <div class="bp-card">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
            <span class="tag tag-warn">推荐 #${num}</span>
            <span class="muted" style="font-size:12px">${esc(formatFullDate(rec.recorded_at))} · 耗时 ${Number(
              rec.duration_sec || 0
            ).toFixed(1)}s</span>
          </div>
          ${rec.draft_summary ? `<div class="bp-summary">阵容判断：${esc(rec.draft_summary)}</div>` : ""}
          ${
            rec.win_probability != null || rec.winrate_assessment
              ? `<div class="bp-summary" style="color:${
                  rec.win_probability != null && rec.win_probability < 40
                    ? "#fb7185"
                    : rec.win_probability != null && rec.win_probability < 45
                      ? "#fbbf24"
                      : "#38bdf8"
                }">胜算评估：${rec.win_probability != null ? `预估 ${esc(rec.win_probability)}% · ` : ""}${esc(
                  rec.winrate_assessment || ""
                )}</div>`
              : ""
          }
          ${
            rec.dodge_advice
              ? `<div class="bp-summary" style="color:${
                  rec.dodge_advice.includes("强烈建议秒退") || (rec.win_probability != null && rec.win_probability < 40)
                    ? "#fb7185"
                    : rec.dodge_advice.includes("可考虑秒退") || (rec.win_probability != null && rec.win_probability < 45)
                      ? "#fbbf24"
                      : "#34d399"
                }">秒退建议：${esc(rec.dodge_advice)}</div>`
              : ""
          }
          ${rec.swap_suggestion ? `<div class="bp-summary" style="color:#34d399">换位建议：${esc(rec.swap_suggestion)}</div>` : ""}
          ${rec.teammate_notes ? `<div class="bp-summary" style="color:#c084fc">队友画像：${esc(rec.teammate_notes)}</div>` : ""}
          <div class="bp-rec-list">
            ${(rec.recommendations || [])
              .map(
                (r, i) => `
              <div class="bp-rec-item">
                <div class="bp-rec-hero">常用 ${i + 1}. ${esc(r.champion)}</div>
                <div class="bp-rec-reason">${esc(r.reason)}</div>
              </div>
            `
              )
              .join("")}
          </div>
          ${
            (rec.unfamiliar_recommendations || []).length
              ? `<div class="bp-summary" style="color:#38bdf8;margin-top:8px">非熟练但切合阵容推荐</div>
                 <div class="bp-rec-list">
                   ${rec.unfamiliar_recommendations
                     .map(
                       (r, i) => `
                     <div class="bp-rec-item">
                       <div class="bp-rec-hero" style="color:#38bdf8">阵容 ${i + 1}. ${esc(r.champion)}</div>
                       <div class="bp-rec-reason">${esc(r.reason)}</div>
                     </div>
                   `
                     )
                     .join("")}
                 </div>`
              : ""
          }
        </div>
      `
      )
      .join("");
  }

  function filterAnalyses(analyses) {
    const q = state.timelineSearch.trim().toLowerCase();
    let list = analyses.filter((item) => {
      const dec = item.decision || {};
      const hasErr = Boolean(dec.raw_error);
      if (state.timelineFilter === "notified" && (hasErr || !dec.should_notify)) return false;
      if (state.timelineFilter === "vision" && item.kind !== "vision") return false;
      if (state.timelineFilter === "manual" && !item.is_manual) return false;
      if (state.timelineFilter === "frames" && !item.screenshot_exists) return false;
      if (state.timelineFilter === "silent" && (hasErr || dec.should_notify)) return false;
      if (state.timelineFilter === "error" && !hasErr) return false;
      if (!q) return true;
      const hay = [
        item.game_time,
        item.trigger_reason,
        dec.direction,
        dec.missing_prediction,
        dec.reason,
        dec.next_objective,
        dec.raw_error,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
    if (state.timelineDesc) {
      list = [...list].reverse();
    }
    return list;
  }

  function renderTimelineBlockHtml(analyses, { showControls = true } = {}) {
    const filtered = filterAnalyses(analyses);
    const controls = showControls
      ? `
        <div class="timeline-toolbar">
          <div class="filter-pills" id="tl-filters">
            ${[
              ["all", "全部"],
              ["vision", "视野预判"],
              ["notified", "已弹窗"],
              ["manual", "手动 F8"],
              ["frames", "含截图"],
              ["silent", "静默"],
              ["error", "失败"],
            ]
              .map(
                ([id, lbl]) =>
                  `<button class="chip ${state.timelineFilter === id ? "active" : ""}" data-tl-filter="${id}" type="button">${lbl}</button>`
              )
              .join("")}
          </div>
          <div style="display:flex;align-items:center;gap:8px">
            <input type="search" id="tl-search" class="search-input" style="width:210px;padding-left:10px" placeholder="筛本局分析内容..." value="${esc(
              state.timelineSearch
            )}" />
            <button class="btn btn-xs btn-ghost" id="btn-tl-order" type="button">
              ${state.timelineDesc ? "↓ 最新在前" : "↑ 按时间正序"}
            </button>
          </div>
        </div>
      `
      : "";

    if (!filtered.length) {
      return `${controls}<div class="muted" style="padding:18px 0">${
        analyses.length ? "没有符合当前筛选条件的分析记录。" : "本局暂无局中宏观分析记录。"
      }</div>`;
    }

    const cards = filtered
      .map((item) => {
        const dec = item.decision || {};
        const snap = item.snapshot || {};
        const urg = urgencyInfo(dec);
        const isVision = item.kind === "vision";
        const hasErr = Boolean(dec.raw_error);
        const hasShot = Boolean(item.screenshot_exists && item.screenshot_url);

        const badges = [
          `<span class="time-pill">#${item.index} · ${esc(item.game_time || "--:--")}</span>`,
          isVision ? `<span class="tag tag-draft">视野预判</span>` : "",
          `<span class="tag ${urg.badgeCls}">${urg.label}</span>`,
          !hasErr
            ? dec.should_notify
              ? `<span class="tag tag-win">已弹窗</span>`
              : item.stale_reason
              ? `<span class="tag tag-medium">已拦截: ${esc(item.stale_reason)}</span>`
              : `<span class="tag tag-neutral">静默未弹窗</span>`
            : "",
          item.is_manual ? `<span class="tag tag-gold">手动 F8</span>` : "",
          item.is_opening ? `<span class="tag tag-draft">开局初始化</span>` : "",
          dec.next_objective ? `<span class="tag tag-medium">目标: ${esc(dec.next_objective)}</span>` : "",
        ].join("");

        const directionText = isVision && dec.direction ? `1分钟后：${dec.direction}` : dec.direction;
        const directionHtml = hasErr
          ? `<div class="analysis-direction" style="color:#fda4af">${esc(dec.raw_error)}</div>`
          : directionText
          ? `<div class="analysis-direction">${esc(directionText)}</div>`
          : `<div class="analysis-direction silent">本轮局势平稳，未推送新方向</div>`;

        const missingHtml =
          !hasErr && dec.missing_prediction
            ? `<div class="analysis-reason" style="color:#fbbf24;font-weight:600">敌方去向（打野/中路）：${esc(
                dec.missing_prediction
              )}</div>`
            : "";

        const winCondHtml =
          !hasErr && dec.win_condition
            ? `<div class="analysis-reason" style="color:#2dd4bf;font-weight:600">制胜条件：${esc(
                dec.win_condition
              )}</div>`
            : "";

        const reasonHtml = !hasErr && dec.reason
          ? `<div class="analysis-reason">${isVision ? "画面依据" : "依据"}：${esc(dec.reason)}</div>`
          : "";

        const metaParts = [
          `触发：${item.trigger_reason || "-"}`,
          `耗时：${Number(dec.duration_sec || 0).toFixed(2)}s`,
        ];
        if (snap.score) {
          metaParts.push(`战况：${snap.score} (差 ${formatGoldDiff(snap.item_gold_diff)})`);
        }

        const thumbHtml = hasShot
          ? `
            <div class="analysis-thumb-box">
              <button class="thumb-btn" type="button" data-open-shot="${item.index}" title="点击放大查看高清截图">
                <img src="${esc(item.screenshot_url)}" alt="${esc(item.game_time)} 游戏画面" loading="lazy" />
                <div class="thumb-overlay">点击放大 · 滚轮缩放</div>
              </button>
              <div class="muted" style="font-size:11px;font-family:var(--font-mono);text-align:right">${esc(
                item.screenshot_filename
              )}</div>
            </div>
          `
          : "";

        return `
          <article class="analysis-card ${urg.cls} ${hasShot ? "" : "no-thumb"}">
            <div>
              <div class="analysis-head">${badges}</div>
              ${directionHtml}
              ${missingHtml}
              ${winCondHtml}
              ${reasonHtml}
              <div class="analysis-meta">
                ${metaParts.map((p) => `<span>${esc(p)}</span>`).join("")}
              </div>
            </div>
            ${thumbHtml}
          </article>
        `;
      })
      .join("");

    return `${controls}<div class="timeline-list">${cards}</div>`;
  }

  function renderScoreboardHtml(summary, myChampion) {
    const renderTeam = (title, cls, players) => {
      if (!players || !players.length) return "";
      const rows = players
        .map((p) => {
          const isMe = cls === "ally" && myChampion && p.champion === myChampion;
          const items = (p.major_items || []).join("、") || "-";
          const spells = (p.spells || []).join(" / ") || "-";
          return `
            <tr class="${isMe ? "is-me" : ""}">
              <td>${esc(p.position_label || p.position || "?")}</td>
              <td><strong>${esc(p.champion || "?")}</strong>${isMe ? ` <span class="tag tag-gold">我</span>` : ""}</td>
              <td class="mono">${p.level || 1}</td>
              <td class="mono">${p.kills || 0}/${p.deaths || 0}/${p.assists || 0}</td>
              <td class="mono">${p.cs || 0}</td>
              <td class="mono">${p.ward_score || 0}</td>
              <td>${esc(items)}</td>
              <td class="muted">${esc(spells)}</td>
            </tr>
          `;
        })
        .join("");

      return `
        <div class="team-panel">
          <div class="team-panel-head ${cls}">
            <span>${title}</span>
          </div>
          <div style="overflow-x:auto">
            <table class="score-table">
              <thead>
                <tr>
                  <th>位置</th>
                  <th>英雄</th>
                  <th>等级</th>
                  <th>K/D/A</th>
                  <th>CS</th>
                  <th>视野</th>
                  <th>核心成装</th>
                  <th>召唤师技能</th>
                </tr>
              </thead>
              <tbody>${rows}</tbody>
            </table>
          </div>
        </div>
      `;
    };

    return `
      <div class="scoreboard-grid">
        ${renderTeam("己方阵容", "ally", summary.allies)}
        ${renderTeam("敌方阵容", "enemy", summary.enemies)}
      </div>
    `;
  }

  function bindDetailEvents() {
    const tabsEl = $("detail-tabs");
    if (tabsEl) {
      tabsEl.querySelectorAll(".tab-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.activeTab = btn.dataset.tab;
          renderMatchDetail();
        });
      });
    }

    const openDirBtn = $("btn-open-match-dir");
    if (openDirBtn) {
      openDirBtn.addEventListener("click", async () => {
        try {
          await api(`/api/matches/${encodeURIComponent(state.selectedMatchId)}/open-folder`, { method: "POST" });
          showToast("已在资源管理器中打开该对局目录");
        } catch (err) {
          showToast(err.message, "err");
        }
      });
    }

    const delBtn = $("btn-delete-match");
    if (delBtn) {
      delBtn.addEventListener("click", () => {
        state.pendingDeleteId = state.selectedMatchId;
        $("confirm-title").textContent = `确认删除 ${state.selectedMatchId}？`;
        $("confirm-modal").classList.remove("hidden");
      });
    }

    const copyMdBtn = $("btn-copy-md");
    if (copyMdBtn && state.selectedDetail) {
      copyMdBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(state.selectedDetail.report_md || "");
          showToast("已复制 Markdown 报告到剪贴板");
        } catch {
          showToast("复制失败，请手动选中复制", "err");
        }
      });
    }

    const tlFilters = $("tl-filters");
    if (tlFilters) {
      tlFilters.querySelectorAll("[data-tl-filter]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.timelineFilter = btn.dataset.tlFilter;
          renderMatchDetail();
        });
      });
    }

    const tlSearch = $("tl-search");
    if (tlSearch) {
      tlSearch.addEventListener("input", (e) => {
        state.timelineSearch = e.target.value;
        const pos = e.target.selectionStart;
        renderMatchDetail();
        const fresh = $("tl-search");
        if (fresh) {
          fresh.focus();
          fresh.setSelectionRange(pos, pos);
        }
      });
    }

    const orderBtn = $("btn-tl-order");
    if (orderBtn) {
      orderBtn.addEventListener("click", () => {
        state.timelineDesc = !state.timelineDesc;
        renderMatchDetail();
      });
    }

    document.querySelectorAll("[data-open-shot]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.openShot);
        openLightboxForAnalysisIndex(idx);
      });
    });

    document.querySelectorAll("[data-open-url]").forEach((btn) => {
      btn.addEventListener("click", () => {
        openLightboxSingle(
          btn.dataset.openUrl,
          btn.dataset.openTitle || "复盘画面",
          btn.dataset.openCaption || ""
        );
      });
    });

    // Death review form interactions
    const reviewForm = $("death-review-form");
    if (reviewForm) {
      reviewForm.querySelectorAll(".rating-btn").forEach((btn) => {
        btn.addEventListener("click", () => {
          reviewForm.querySelectorAll(".rating-btn").forEach((b) => b.classList.toggle("active", b === btn));
        });
      });

      reviewForm.querySelectorAll(".tag-toggle").forEach((btn) => {
        btn.addEventListener("click", () => {
          btn.classList.toggle("active");
          if (btn.classList.contains("death-tag-btn") && btn.classList.contains("active")) {
            const tag = btn.dataset.tag;
            const primaryBtn = reviewForm.querySelector(`.primary-tag-btn[data-tag="${CSS.escape(tag)}"]`);
            if (primaryBtn) primaryBtn.classList.add("active");
          }
        });
      });

      const submitReview = async (setAsNextGoal) => {
        const activeRating = reviewForm.querySelector(".rating-btn.active");
        const goalRating = activeRating ? activeRating.dataset.rating : "";
        const primaryTags = Array.from(reviewForm.querySelectorAll(".primary-tag-btn.active")).map(
          (b) => b.dataset.tag
        );
        const deathNotes = Array.from(reviewForm.querySelectorAll(".death-item-card")).map((card) => ({
          index: Number(card.dataset.deathIndex || 0),
          game_time: card.dataset.deathTime || "",
          tags: Array.from(card.querySelectorAll(".death-tag-btn.active")).map((b) => b.dataset.tag),
          note: (card.querySelector(".death-note-input")?.value || "").trim(),
        }));
        const takeaway = ($("review-takeaway-input")?.value || "").trim();

        const btn1 = $("btn-save-review");
        const btn2 = $("btn-save-review-as-goal");
        if (btn1) btn1.disabled = true;
        if (btn2) btn2.disabled = true;
        try {
          const res = await api(`/api/matches/${encodeURIComponent(state.selectedMatchId)}/review`, {
            method: "POST",
            body: JSON.stringify({
              goal_rating: goalRating,
              primary_tags: primaryTags,
              death_notes: deathNotes,
              next_game_takeaway: takeaway,
              set_as_next_goal: setAsNextGoal,
            }),
          });
          state.selectedDetail = res.match;
          await refreshMatches({ keepSelection: true, reloadDetail: false });
          renderMatchDetail();
          if (res.goals_updated) {
            showToast("复盘已保存，并已将改进动作设为下局学习目标！");
          } else {
            showToast("死亡复盘已保存到 match.json 与 report.md");
          }
        } catch (err) {
          showToast(err.message, "err");
        } finally {
          if (btn1) btn1.disabled = false;
          if (btn2) btn2.disabled = false;
        }
      };

      $("btn-save-review")?.addEventListener("click", () => submitReview(false));
      $("btn-save-review-as-goal")?.addEventListener("click", () => submitReview(true));
    }
  }

  // ---------------- Interactive Screenshot Lightbox ----------------

  function openLightboxSingle(url, title, caption) {
    if (!url) return;
    state.lightbox.items = [
      {
        index: 0,
        game_time: "",
        screenshot_url: url,
        screenshot_filename: title,
        decision: { direction: caption, reason: "" },
        trigger_reason: "",
      },
    ];
    state.lightbox.index = 0;
    state.lightbox.open = true;
    resetLightboxTransform("fit");
    renderLightbox();
    $("lightbox").classList.remove("hidden");
  }

  function openLightboxForAnalysisIndex(analysisIndex) {
    if (!state.selectedDetail) return;
    const shots = (state.selectedDetail.analyses || []).filter(
      (a) => a.screenshot_exists && a.screenshot_url
    );
    if (!shots.length) return;
    const pos = Math.max(0, shots.findIndex((a) => Number(a.index) === Number(analysisIndex)));
    state.lightbox.items = shots;
    state.lightbox.index = pos;
    state.lightbox.open = true;
    resetLightboxTransform("fit");
    renderLightbox();
    $("lightbox").classList.remove("hidden");
  }

  function closeLightbox() {
    state.lightbox.open = false;
    $("lightbox").classList.add("hidden");
  }

  function resetLightboxTransform(mode = "fit") {
    state.lightbox.mode = mode;
    state.lightbox.scale = 1;
    state.lightbox.tx = 0;
    state.lightbox.ty = 0;
    applyLightboxTransform();
  }

  function applyLightboxTransform() {
    const img = $("lightbox-img");
    const lb = state.lightbox;
    if (lb.mode === "actual") {
      img.style.maxWidth = "none";
      img.style.maxHeight = "none";
      img.style.transform = `translate(${lb.tx}px, ${lb.ty}px) scale(${lb.scale})`;
      $("lb-zoom-val").textContent = `${Math.round(lb.scale * 100)}%`;
    } else if (lb.mode === "fit" && Math.abs(lb.scale - 1) < 0.01 && lb.tx === 0 && lb.ty === 0) {
      img.style.maxWidth = "96%";
      img.style.maxHeight = "94%";
      img.style.transform = "translate(0px, 0px) scale(1)";
      $("lb-zoom-val").textContent = "适应";
    } else {
      img.style.maxWidth = "96%";
      img.style.maxHeight = "94%";
      img.style.transform = `translate(${lb.tx}px, ${lb.ty}px) scale(${lb.scale})`;
      $("lb-zoom-val").textContent = `${Math.round(lb.scale * 100)}%`;
    }
  }

  function zoomLightbox(delta) {
    const lb = state.lightbox;
    lb.scale = Math.min(4.5, Math.max(0.5, Number((lb.scale + delta).toFixed(2))));
    if (lb.mode === "fit") lb.mode = "custom";
    applyLightboxTransform();
  }

  function renderLightbox() {
    const lb = state.lightbox;
    const item = lb.items[lb.index];
    if (!item) return;
    const dec = item.decision || {};
    $("lightbox-img").src = item.screenshot_url;
    $("lightbox-title").textContent = `#${item.index} [${item.game_time || "--:--"}] ${item.screenshot_filename}`;
    $("lb-counter").textContent = `${lb.index + 1} / ${lb.items.length}`;
    $("lb-open-raw").href = item.screenshot_url;
    $("lb-prev").disabled = lb.index <= 0;
    $("lb-next").disabled = lb.index >= lb.items.length - 1;

    $("lightbox-caption").innerHTML = `
      <div>
        <div class="lb-cap-main">[${esc(item.game_time || "--:--")}] ${esc(
          dec.direction || dec.raw_error || "无新方向提示"
        )}</div>
        <div class="lb-cap-sub">${esc(dec.reason || item.trigger_reason || "")}</div>
      </div>
      <div class="muted" style="font-size:12px">滚轮缩放 · 拖拽平移 · ←/→ 切换截图 · Esc 关闭</div>
    `;
    applyLightboxTransform();
  }

  function stepLightbox(dir) {
    const lb = state.lightbox;
    const next = lb.index + dir;
    if (next < 0 || next >= lb.items.length) return;
    lb.index = next;
    resetLightboxTransform("fit");
    renderLightbox();
  }

  // ---------------- Global Event Wiring ----------------

  async function toggleCoach() {
    const btn = $("btn-coach-toggle");
    btn.disabled = true;
    try {
      if (state.coachRunning) {
        await api("/api/coach/stop", { method: "POST" });
        showToast("实时教练已安全停止");
      } else {
        await api("/api/coach/start", { method: "POST" });
        showToast("实时教练已启动，开始监听选人阶段与对局");
      }
      await refreshStatus();
      await refreshMatches({ keepSelection: true, reloadDetail: true });
    } catch (err) {
      showToast(err.message, "err");
    } finally {
      btn.disabled = false;
    }
  }

  function initEvents() {
    $("btn-coach-toggle").addEventListener("click", toggleCoach);
    $("btn-empty-start").addEventListener("click", toggleCoach);

    $("btn-manual-analyze").addEventListener("click", async () => {
      try {
        await api("/api/coach/analyze", { method: "POST" });
        showToast("已触发立即分析 (等同 F8)");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btn-toggle-overlay").addEventListener("click", async () => {
      try {
        await api("/api/coach/toggle-panel", { method: "POST" });
        showToast("已切换游戏内战报浮窗 (等同 F7)");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btn-logs-toggle").addEventListener("click", () => {
      state.logsOpen = !state.logsOpen;
      $("log-drawer").classList.toggle("hidden", !state.logsOpen);
    });
    $("btn-logs-close").addEventListener("click", () => {
      state.logsOpen = false;
      $("log-drawer").classList.add("hidden");
    });

    $("btn-open-root").addEventListener("click", async () => {
      try {
        await api("/api/matches/open-root", { method: "POST" });
        showToast("已打开历史归档根目录");
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    $("btn-refresh").addEventListener("click", async () => {
      await refreshStatus();
      await refreshMatches({ keepSelection: true, reloadDetail: true });
      showToast("已刷新历史分析列表");
    });

    // Settings Modal
    function populateModelSelect(selectEl, models, currentVal, includeFollowOption = false) {
      const options = [];
      if (includeFollowOption) {
        options.push(`<option value="">跟随局中模型 (默认)</option>`);
      }
      for (const m of models || []) {
        const id = esc(m.id);
        const label = esc(m.label && m.label !== m.id ? `${m.label} (${m.id})` : m.id);
        options.push(`<option value="${id}">${label}</option>`);
      }
      selectEl.innerHTML = options.join("");
      selectEl.value = currentVal || "";
    }

    async function openSettingsModal() {
      try {
        const data = await api("/api/config");
        const cfg = data.config || {};
        const models = data.available_models || [];
        populateModelSelect($("cfg-model"), models, cfg.model, false);
        populateModelSelect($("cfg-opening-model"), models, cfg.opening_model, true);
        populateModelSelect($("cfg-vision-model"), models, cfg.vision_model, true);
        $("cfg-http-proxy").value = cfg.http_proxy || "";
        $("cfg-https-proxy").value = cfg.https_proxy || "";
        $("cfg-vision-enabled").checked = cfg.vision_enabled !== false;
        $("cfg-lol-foreground").checked = Boolean(cfg.only_when_lol_foreground);
        $("cfg-archive-enabled").checked = Boolean(cfg.archive_enabled);
        $("cfg-archive-frames").checked = Boolean(cfg.archive_frames);
        $("cfg-pre-death-buffer").checked = cfg.pre_death_buffer_enabled !== false;
        $("settings-config-path").textContent = cfg.config_path || "config/settings.toml";

        const running = Boolean(data.coach_running);
        $("settings-running-notice").classList.toggle("hidden", !running);
        $("btn-settings-save-restart").classList.toggle("hidden", !running);
        $("settings-modal").classList.remove("hidden");
      } catch (err) {
        showToast(err.message, "err");
      }
    }

    function closeSettingsModal() {
      $("settings-modal").classList.add("hidden");
    }

    async function submitSettings(restartCoach = false) {
      const saveBtn = $("btn-settings-save");
      const restartBtn = $("btn-settings-save-restart");
      saveBtn.disabled = true;
      restartBtn.disabled = true;
      try {
        const payload = {
          model: $("cfg-model").value,
          opening_model: $("cfg-opening-model").value,
          vision_model: $("cfg-vision-model").value,
          vision_enabled: $("cfg-vision-enabled").checked,
          http_proxy: $("cfg-http-proxy").value.trim(),
          https_proxy: $("cfg-https-proxy").value.trim(),
          only_when_lol_foreground: $("cfg-lol-foreground").checked,
          archive_enabled: $("cfg-archive-enabled").checked,
          archive_frames: $("cfg-archive-frames").checked,
          pre_death_buffer_enabled: $("cfg-pre-death-buffer").checked,
          restart_coach: restartCoach,
        };
        const res = await api("/api/config", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        await refreshStatus();
        closeSettingsModal();
        if (res.restarted) {
          showToast("设置已保存并已重启实时教练");
        } else if (res.restart_required) {
          showToast("设置已保存，重启实时教练后生效");
        } else {
          showToast("设置已保存到 settings.toml");
        }
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        saveBtn.disabled = false;
        restartBtn.disabled = false;
      }
    }

    $("btn-open-settings").addEventListener("click", openSettingsModal);
    $("btn-settings-close").addEventListener("click", closeSettingsModal);
    $("btn-settings-cancel").addEventListener("click", closeSettingsModal);
    $("settings-form").addEventListener("submit", (e) => {
      e.preventDefault();
      submitSettings(false);
    });
    $("btn-settings-save-restart").addEventListener("click", () => submitSettings(true));
    $("settings-modal").addEventListener("click", (e) => {
      if (e.target === $("settings-modal")) closeSettingsModal();
    });

    // Inline Learning Goals Editor (Sidebar)
    $("btn-goals-edit-toggle").addEventListener("click", () => {
      const editor = $("mindset-goals-editor");
      const opening = editor.classList.contains("hidden");
      if (opening) {
        $("goal-input-1").value = state.learningGoals[0] || "";
        $("goal-input-2").value = state.learningGoals[1] || "";
      }
      editor.classList.toggle("hidden", !opening);
      $("mindset-goals-display").classList.toggle("hidden", opening);
    });
    $("btn-goals-cancel").addEventListener("click", () => {
      $("mindset-goals-editor").classList.add("hidden");
      $("mindset-goals-display").classList.remove("hidden");
    });
    $("btn-goals-save").addEventListener("click", async () => {
      const goals = [$("goal-input-1").value.trim(), $("goal-input-2").value.trim()].filter(Boolean);
      const btn = $("btn-goals-save");
      btn.disabled = true;
      try {
        const res = await api("/api/mindset/goals", {
          method: "POST",
          body: JSON.stringify({ learning_goals: goals }),
        });
        state.learningGoals = res.learning_goals || [];
        renderMindsetStrip();
        $("mindset-goals-editor").classList.add("hidden");
        $("mindset-goals-display").classList.remove("hidden");
        showToast(
          res.hot_reloaded
            ? "学习目标已实时热更新到运行中的教练与游戏内浮窗"
            : res.restart_required
              ? "学习目标已保存，重启实时教练后同步到游戏内浮窗"
              : "学习目标已保存，下局自动注入局前与局中教练"
        );
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    $("btn-create-demo").addEventListener("click", async () => {
      const btn = $("btn-create-demo");
      btn.disabled = true;
      try {
        const res = await api("/api/matches/demo", { method: "POST" });
        showToast("已生成一条演示对局归档，可随时删除");
        state.selectedMatchId = res.match_id;
        await refreshMatches({ keepSelection: true, reloadDetail: true });
      } catch (err) {
        showToast(err.message, "err");
      } finally {
        btn.disabled = false;
      }
    });

    $("match-search").addEventListener("input", (e) => {
      state.listSearch = e.target.value;
      renderMatchList();
    });

    $("match-filters").querySelectorAll(".chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        state.listFilter = chip.dataset.filter;
        $("match-filters").querySelectorAll(".chip").forEach((c) => c.classList.toggle("active", c === chip));
        renderMatchList();
      });
    });

    $("match-list").addEventListener("click", (e) => {
      const btn = e.target.closest(".match-item");
      if (!btn) return;
      const id = btn.dataset.matchId;
      if (id && id !== state.selectedMatchId) {
        loadMatchDetail(id);
      }
    });

    // Delete confirmation modal
    $("confirm-cancel").addEventListener("click", () => {
      state.pendingDeleteId = null;
      $("confirm-modal").classList.add("hidden");
    });
    $("confirm-ok").addEventListener("click", async () => {
      const id = state.pendingDeleteId;
      state.pendingDeleteId = null;
      $("confirm-modal").classList.add("hidden");
      if (!id) return;
      try {
        await api(`/api/matches/${encodeURIComponent(id)}`, { method: "DELETE" });
        showToast("已删除该对局记录");
        await refreshMatches({ keepSelection: false, reloadDetail: true });
      } catch (err) {
        showToast(err.message, "err");
      }
    });

    // Lightbox events
    $("lb-close").addEventListener("click", closeLightbox);
    $("lb-prev").addEventListener("click", () => stepLightbox(-1));
    $("lb-next").addEventListener("click", () => stepLightbox(1));
    $("lb-zoom-in").addEventListener("click", () => zoomLightbox(0.35));
    $("lb-zoom-out").addEventListener("click", () => zoomLightbox(-0.35));
    $("lb-fit").addEventListener("click", () => resetLightboxTransform("fit"));
    $("lb-actual").addEventListener("click", () => resetLightboxTransform("actual"));

    const stage = $("lightbox-stage");
    stage.addEventListener(
      "wheel",
      (e) => {
        if (!state.lightbox.open) return;
        e.preventDefault();
        zoomLightbox(e.deltaY < 0 ? 0.25 : -0.25);
      },
      { passive: false }
    );

    stage.addEventListener("mousedown", (e) => {
      if (e.button !== 0) return;
      state.lightbox.dragging = true;
      state.lightbox.dragStartX = e.clientX - state.lightbox.tx;
      state.lightbox.dragStartY = e.clientY - state.lightbox.ty;
      stage.classList.add("dragging");
    });
    window.addEventListener("mousemove", (e) => {
      if (!state.lightbox.dragging) return;
      state.lightbox.tx = e.clientX - state.lightbox.dragStartX;
      state.lightbox.ty = e.clientY - state.lightbox.dragStartY;
      if (state.lightbox.mode === "fit") state.lightbox.mode = "custom";
      applyLightboxTransform();
    });
    window.addEventListener("mouseup", () => {
      if (!state.lightbox.dragging) return;
      state.lightbox.dragging = false;
      stage.classList.remove("dragging");
    });

    window.addEventListener("keydown", (e) => {
      if (!state.lightbox.open) return;
      if (e.key === "Escape") closeLightbox();
      else if (e.key === "ArrowLeft") stepLightbox(-1);
      else if (e.key === "ArrowRight") stepLightbox(1);
      else if (e.key === "+" || e.key === "=") zoomLightbox(0.3);
      else if (e.key === "-") zoomLightbox(-0.3);
    });
  }

  async function boot() {
    initEvents();
    await refreshStatus();
    await refreshMatches({ keepSelection: false, reloadDetail: true });

    // Background polling: keep live status and ongoing matches fresh
    setInterval(async () => {
      if (document.hidden) return;
      const prevActive = state.activeMatchId;
      await refreshStatus();
      if (state.coachRunning || state.activeMatchId || prevActive) {
        const shouldReloadDetail =
          Boolean(state.selectedMatchId) &&
          (state.selectedMatchId === state.activeMatchId ||
            (state.selectedDetail && ["pregame", "in_game"].includes(state.selectedDetail.status)));
        await refreshMatches({ keepSelection: true, reloadDetail: false });
        if (shouldReloadDetail && !state.lightbox.open) {
          await loadMatchDetail(state.selectedMatchId, { preserveScroll: true });
        }
      }
    }, 3000);
  }

  boot();
})();
