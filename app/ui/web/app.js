let lastLogSeq = 0;
let currentState = null;
let settingsDirty = false;
let lastDashboardSig = "";
let lastTasksSig = "";
let lastAccountsSig = "";
let isCreatingAccount = false;
let editingAccountId = null;
let pollTimerId = null;
let isPolling = false;
let pollingStarted = false;
let isStopping = false;
let uiVisible = typeof document !== "undefined" ? !document.hidden : true;
let pollSeqCounter = 0;
let latestAppliedPollSeq = 0;
let isStartingAction = false;
let isWinTaskBusy = false;
let lastTaskSyncError = "";

const MAX_LOG_DOM_NODES = 500;
const VALID_EDGE_MODES = new Set(["headless", "background_window", "visible"]);

const VIEW_TITLES = {
  dashboard: "总览看板",
  tasks: "任务明细",
  accounts: "账号管理",
  settings: "定时与设置",
  logs: "实时日志",
};

function normalizeEdgeMode(mode) {
  const val = String(mode || "").trim().toLowerCase();
  return VALID_EDGE_MODES.has(val) ? val : "headless";
}

function api() {
  return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
}

function requireApi() {
  const bridge = api();
  if (!bridge) {
    showToast("正在连接桌面引擎，请稍后重试");
    return null;
  }
  return bridge;
}

async function callBridge(fn, fallbackMsg = "操作失败，请稍后重试") {
  try {
    return await fn();
  } catch (e) {
    console.error("Bridge call failed:", e);
    if (fallbackMsg) showToast(fallbackMsg);
    return null;
  }
}

function setSettingsDirty(dirty) {
  settingsDirty = Boolean(dirty);
  const bar = document.getElementById("settingsSaveBar");
  const badge = document.getElementById("settingsDirtyBadge");
  const resetBtn = document.getElementById("btnResetSettings");
  if (bar) bar.classList.toggle("dirty", settingsDirty);
  if (badge) badge.classList.toggle("hidden", !settingsDirty);
  if (resetBtn) resetBtn.classList.toggle("hidden", !settingsDirty);
}

function showToast(msg) {
  const box = document.getElementById("toastContainer");
  if (!box) return;
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = String(msg || "");
  box.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;")
    .replace(/\\/g, "&#92;");
}

function localTodayIso() {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return `${y}-${m}-${d}`;
}

function ringSvg(pct, color) {
  const r = 20;
  const c = 2 * Math.PI * r;
  const clamped = Math.max(0, Math.min(100, pct));
  const offset = c * (1 - clamped / 100);
  return `
    <div class="ring-wrap">
      <svg width="50" height="50" viewBox="0 0 50 50">
        <circle cx="25" cy="25" r="${r}" stroke="var(--border)" stroke-width="5" fill="none" />
        <circle cx="25" cy="25" r="${r}" stroke="${color}" stroke-width="5" fill="none"
          stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${offset.toFixed(1)}" stroke-linecap="round" />
      </svg>
      <div class="ring-text">${Math.round(clamped)}%</div>
    </div>
  `;
}

function renderDashboard(state) {
  const snap = state.snapshot && typeof state.snapshot === "object" ? state.snapshot : null;
  const st = state.daily_status && typeof state.daily_status === "object" ? state.daily_status : {};
  const acc = state.active_account && typeof state.active_account === "object" ? state.active_account : {};
  const schedCfg = (state.config && state.config.schedule) || {};
  const maxAttempts = Math.max(1, Number(schedCfg.max_daily_attempts) || 2);
  const todayIso = localTodayIso();
  const isRunning = Boolean(state.progress && state.progress.running);

  const sig = JSON.stringify({ snap, st, acc, maxAttempts, todayIso, isRunning });
  if (sig === lastDashboardSig) return;
  lastDashboardSig = sig;

  document.getElementById("sidebarAccName").textContent = (snap && snap.account_name) || acc.name || "未命名";
  document.getElementById("sidebarAccEmail").textContent = acc.email || acc.id || "";
  document.getElementById("sidebarAvatar").textContent = ((acc.name || acc.email || "R")[0] || "R").toUpperCase();

  const totalPointsNum = snap && snap.total_points != null ? Number(snap.total_points) : null;
  const fallbackPoints = st.points != null && st.points !== "" ? Number(st.points) : null;
  document.getElementById("heroPoints").textContent =
    totalPointsNum != null && Number.isFinite(totalPointsNum)
      ? totalPointsNum.toLocaleString()
      : fallbackPoints != null && Number.isFinite(fallbackPoints) && fallbackPoints > 0
      ? fallbackPoints.toLocaleString()
      : "--";
  document.getElementById("heroSnapshotTime").textContent = snap && snap.timestamp ? `核验于 ${snap.timestamp}` : "尚未实时检测";
  const streakVal = snap && snap.streak_days != null ? snap.streak_days : (st.streak != null ? st.streak : "--");
  document.getElementById("heroStreak").textContent = `${streakVal} 天`;

  const isStatusToday = st.date === todayIso;
  const todayGain = isStatusToday ? (Number(st.gained) || 0) : 0;
  document.getElementById("heroTodayGain").textContent = `今日新增: +${todayGain} 积分`;

  const isSnapToday = Boolean(snap && typeof snap.timestamp === "string" && snap.timestamp.slice(0, 10) === todayIso);
  const todaySnap = isSnapToday ? snap : null;

  const claimable = todaySnap ? (Number(todaySnap.claimable_points) || 0) : 0;
  document.getElementById("heroClaimable").textContent = claimable;
  const qClaimBtn = document.getElementById("btnQuickClaim");
  qClaimBtn.classList.toggle("hidden", claimable <= 0);
  qClaimBtn.disabled = isRunning || isStartingAction;

  const attemptsToday = isStatusToday ? (Number(st.daily_attempts) || 0) : 0;
  const limitReachedToday =
    isStatusToday &&
    !st.completed &&
    (Boolean(st.daily_limit_reached) || attemptsToday >= maxAttempts);
  const lastErrorToday = isStatusToday && st.last_error ? String(st.last_error) : "";
  const missingTasks = todaySnap && Array.isArray(todaySnap.missing_tasks) ? todaySnap.missing_tasks : [];

  const mob = (todaySnap && todaySnap.mobile_checkin && typeof todaySnap.mobile_checkin === "object") ? todaySnap.mobile_checkin : {};
  const mobCur = Number(mob.current) || 0;
  const mobTgt = Number(mob.target) || 1;
  const mobRegionMismatch = Boolean(mob.region_mismatch);
  const mobDapiDone = Boolean(mob.dapi_completed);
  const mobDapiCountry = String(mob.dapi_country || "").trim().toLowerCase();
  const mobWebCountry = String(mob.web_country || "").trim().toLowerCase();
  const mobUnsynced = Boolean(todaySnap && mob.available && !mob.completed && (mobRegionMismatch || mobDapiDone));

  const displayMissingTasks = missingTasks.map((t) => {
    const txt = String(t || "");
    if (mobUnsynced && txt.startsWith("移动应用签到") && !txt.includes("跨区未同步") && !txt.includes("未同步")) {
      if (mobRegionMismatch && mobDapiDone) {
        return `${txt} (DAPI ${mobDapiCountry || "?"} 已签，跨区未同步)`;
      }
      if (mobRegionMismatch) {
        return `${txt} (跨区未同步)`;
      }
      return `${txt} (DAPI ${mobDapiCountry ? `${mobDapiCountry} ` : ""}已签，官网待同步)`;
    }
    return txt;
  });

  const overallEl = document.getElementById("heroOverall");
  const missingEl = document.getElementById("heroMissingSummary");
  if (limitReachedToday) {
    overallEl.textContent = "今日已达上限";
    overallEl.style.color = "var(--danger)";
    if (lastErrorToday) {
      missingEl.textContent = `今日已执行 ${attemptsToday}/${maxAttempts} 次，自动重试已停：${lastErrorToday}`;
    } else if (displayMissingTasks.length > 0) {
      missingEl.textContent = `今日已执行 ${attemptsToday}/${maxAttempts} 次，自动重试已停 · 未达标: ${displayMissingTasks.join(" · ")}`;
    } else {
      missingEl.textContent = `今日已执行 ${attemptsToday}/${maxAttempts} 次仍未全部完成，当天不再自动补跑`;
    }
  } else if (!snap) {
    overallEl.textContent = "待检测";
    overallEl.style.color = "var(--text-secondary)";
    missingEl.textContent = lastErrorToday
      ? `上次执行异常：${lastErrorToday}`
      : "点击右上角“实时检测状态”读取真实进度";
  } else if (!isSnapToday) {
    overallEl.textContent = "待今日检测";
    overallEl.style.color = "var(--text-secondary)";
    missingEl.textContent = lastErrorToday
      ? `上次执行异常：${lastErrorToday}`
      : `上次核验于 ${snap.timestamp || "昨日"}，点击“实时检测状态”刷新`;
  } else if (todaySnap.all_completed) {
    overallEl.textContent = "全部完成";
    overallEl.style.color = "var(--success)";
    missingEl.textContent = "今日所有可用任务已核验达标";
  } else {
    overallEl.textContent = `待完成 ${displayMissingTasks.length} 项`;
    overallEl.style.color = "var(--warn)";
    const retryNote = attemptsToday > 0 ? `（已执行 ${attemptsToday}/${maxAttempts} 次）` : "";
    const detail = displayMissingTasks.length > 0 ? displayMissingTasks.join(" · ") : (lastErrorToday || "点击开始全套任务补全");
    missingEl.textContent = `${detail}${retryNote}`;
  }

  // 5 Core Module Cards (Visual Search intentionally removed; stale yesterday snapshots treated as unverified)
  const isStaleYesterday = Boolean(snap && !isSnapToday);
  const dsCur = todaySnap ? (Number(todaySnap.daily_set_current) || 0) : 0;
  const dsTgt = todaySnap ? (Number(todaySnap.daily_set_target) || 3) : 3;
  const edCur = todaySnap ? (Number(todaySnap.earn_daily_points_current) || 0) : 0;
  const edMax = todaySnap ? (Number(todaySnap.earn_daily_points_max) || 0) : 0;
  const sr = (todaySnap && todaySnap.search && typeof todaySnap.search === "object") ? todaySnap.search : {};
  const edge = (todaySnap && todaySnap.edge_browse && typeof todaySnap.edge_browse === "object") ? todaySnap.edge_browse : {};

  const srMax = Number(sr.max_points) || 0;
  const srCur = Number(sr.current) || 0;
  const srPct = srMax > 0 ? (srCur / srMax) * 100 : 0;
  const srDone = srMax > 0 && srCur >= srMax;
  const edgeCur = Number(edge.current_min) || 0;
  const edgeTgt = Number(edge.target_min) || 30;
  const staleHint = "昨日快照 · 待今日实时检测";

  let mobSub = isStaleYesterday ? staleHint : "DAPI 免手机自动签到";
  let mobBadgeText = null;
  let mobRingColor = null;
  if (todaySnap) {
    if (!mob.available) {
      mobSub = "当前账号无移动签到卡";
    } else if (mobUnsynced) {
      if (mobRegionMismatch && mobDapiDone) {
        mobSub = `官网: ${mobCur}/${mobTgt} (DAPI ${mobDapiCountry || "?"} 已签，跨区未同步)`;
        mobBadgeText = "待完成 · 跨区未同步";
      } else if (mobRegionMismatch) {
        mobSub = `官网: ${mobCur}/${mobTgt} (官网 ${mobWebCountry || "?"} / DAPI ${mobDapiCountry || "?"} 跨区)`;
        mobBadgeText = "待完成 · 跨区未同步";
      } else {
        mobSub = `官网: ${mobCur}/${mobTgt} (DAPI ${mobDapiCountry ? `${mobDapiCountry} ` : ""}已签，官网待同步)`;
        mobBadgeText = "待完成 · 官网未同步";
      }
      mobRingColor = "var(--warn)";
    } else {
      mobSub = `签到: ${mobCur}/${mobTgt} (${mob.oauth_ready ? "OAuth就绪" : "首次自动授权"})`;
    }
  }

  const cards = [
    {
      key: "daily_set",
      title: "每日活动 (Daily Set)",
      sub: todaySnap ? `进度: ${dsCur}/${dsTgt} 项` : (isStaleYesterday ? staleHint : "等待实时检测"),
      pct: todaySnap && dsTgt > 0 ? (dsCur / dsTgt) * 100 : 0,
      done: Boolean(todaySnap && dsCur >= dsTgt),
      avail: true,
    },
    {
      key: "earn_tasks",
      title: "日常任务 (/earn)",
      sub: todaySnap
        ? (edMax > 0 ? `积分: ${edCur}/${edMax} 分` : "已核验无待办积分任务")
        : (isStaleYesterday ? staleHint : "等待实时检测"),
      pct: todaySnap ? (edMax > 0 ? (edCur / edMax) * 100 : 100) : 0,
      done: Boolean(todaySnap && (edMax === 0 || edCur >= edMax)),
      avail: true,
    },
    {
      key: "bing_search",
      title: "必应桌面搜索",
      sub: todaySnap
        ? (srMax > 0 ? `实时额度: ${srCur}/${srMax} 分` : "未读取到积分明细额度")
        : (isStaleYesterday ? staleHint : "自动适配 15/60 分上限"),
      pct: todaySnap ? srPct : 0,
      done: Boolean(todaySnap && srDone),
      avail: true,
    },
    {
      key: "mobile_checkin",
      title: "移动应用每日签到",
      sub: mobSub,
      pct: todaySnap ? (mob.available ? (mobCur / Math.max(1, mobTgt)) * 100 : 100) : 0,
      done: Boolean(todaySnap && mob.completed),
      avail: !todaySnap || Boolean(mob.available),
      badgeText: mobBadgeText,
      ringColor: mobRingColor,
    },
    {
      key: "edge_browse",
      title: "Edge 30 分钟浏览",
      sub: todaySnap
        ? (edge.available ? `浏览时长: ${edgeCur}/${edgeTgt} 分钟` : "当前账号无 Edge 浏览卡")
        : (isStaleYesterday ? staleHint : "支持静默/后台模式自动累计浏览时长"),
      pct: todaySnap ? (edge.available ? (edgeCur / Math.max(1, edgeTgt)) * 100 : 100) : 0,
      done: Boolean(todaySnap && edge.completed),
      avail: !todaySnap || Boolean(edge.available),
    },
  ];

  const grid = document.getElementById("modulesGrid");
  grid.innerHTML = cards
    .map((c) => {
      const badgeCls = !c.avail ? "badge-off" : c.done ? "badge-done" : "badge-pending";
      const badgeTxt = !c.avail
        ? "账号无此项"
        : c.done
        ? "已完成"
        : c.badgeText
        ? c.badgeText
        : todaySnap
        ? "待完成"
        : isStaleYesterday
        ? "待今日检测"
        : "未检测";
      const ringColor = c.ringColor || (!c.avail ? "var(--text-secondary)" : c.done ? "var(--success)" : "var(--accent)");
      const disabledAttr = isRunning || isStartingAction ? "disabled" : "";
      return `
        <div class="module-card">
          <div class="module-top">
            <div class="module-info">
              <div class="module-title">${escapeHtml(c.title)}</div>
              <div class="module-sub">${escapeHtml(c.sub)}</div>
            </div>
            ${ringSvg(c.pct, ringColor)}
          </div>
          <div class="module-bottom">
            <span class="badge ${badgeCls}">${badgeTxt}</span>
            <button class="btn btn-sm btn-secondary js-run-module" data-module="${escapeHtml(c.key)}" ${disabledAttr}>单独执行</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderTaskDetails(state) {
  const snap = state.snapshot && typeof state.snapshot === "object" ? state.snapshot : null;
  const todayIso = localTodayIso();
  const isSnapToday = Boolean(snap && typeof snap.timestamp === "string" && snap.timestamp.slice(0, 10) === todayIso);
  const sig = JSON.stringify({
    todayIso,
    isSnapToday,
    snap: isSnapToday
      ? {
          ds: snap.daily_set_cards,
          ed: snap.earn_daily_cards,
          pc: snap.punch_cards,
        }
      : snap
      ? { stale: snap.timestamp || "old" }
      : null,
  });
  if (sig === lastTasksSig) return;
  lastTasksSig = sig;
  const renderList = (elId, items, emptyText) => {
    const el = document.getElementById(elId);
    if (!snap) {
      el.innerHTML = `<div class="task-row"><div class="task-row-meta">请先点击右上角“实时检测状态”</div></div>`;
      return;
    }
    if (!isSnapToday) {
      el.innerHTML = `<div class="task-row"><div class="task-row-meta">昨日快照已过期，请点击右上角“实时检测状态”刷新今日任务</div></div>`;
      return;
    }
    if (!items || items.length === 0) {
      el.innerHTML = `<div class="task-row"><div class="task-row-meta">${escapeHtml(emptyText)}</div></div>`;
      return;
    }
    el.innerHTML = items
      .map((item) => {
        const badge = item.locked
          ? `<span class="badge badge-off">未解锁</span>`
          : item.completed
          ? `<span class="badge badge-done">已完成</span>`
          : `<span class="badge badge-pending">待完成</span>`;
        const meta = [
          Number(item.points) > 0 ? `+${Number(item.points)} 分` : "",
          item.progress_text || "",
        ]
          .filter(Boolean)
          .join(" · ");
        return `
          <div class="task-row">
            <div class="task-row-info">
              <div class="task-row-title">${escapeHtml(item.title)}</div>
              <div class="task-row-meta">${escapeHtml(meta || "活动卡片")}</div>
            </div>
            ${badge}
          </div>
        `;
      })
      .join("");
  };

  renderList("dailySetList", isSnapToday ? snap.daily_set_cards : [], "暂无每日活动卡片");
  renderList("earnDailyList", isSnapToday ? snap.earn_daily_cards : [], "暂无日常任务卡片");
  renderList("punchCardList", isSnapToday ? snap.punch_cards : [], "暂无周期任务");
}

function renderAccounts(state) {
  const accounts = Array.isArray(state.accounts) ? state.accounts : [];
  const cfg = state.config || {};
  const activeId = cfg.active_account_id;
  const maxAttempts = Math.max(1, Number((cfg.schedule || {}).max_daily_attempts) || 2);
  const todayIso = localTodayIso();
  const sig = JSON.stringify({ accounts, activeId, maxAttempts, todayIso });
  if (sig === lastAccountsSig) return;
  lastAccountsSig = sig;

  const sel = document.getElementById("topbarAccountSelect");
  if (document.activeElement !== sel) {
    const prevVal = sel.value;
    sel.innerHTML = accounts
      .map((a) => `<option value="${escapeHtml(a.id)}">${escapeHtml(a.name)} (${escapeHtml(a.email || a.id)})</option>`)
      .join("");
    sel.value = activeId || prevVal;
  } else {
    lastAccountsSig = "";
  }

  const list = document.getElementById("accountsList");
  list.innerHTML = accounts
    .map((a) => {
      const st = a.daily_status && typeof a.daily_status === "object" ? a.daily_status : {};
      const isAct = a.id === activeId;
      const isTodayStatus = st.date === todayIso;
      const isTodayDone = isTodayStatus && Boolean(st.completed);
      const attemptsToday = isTodayStatus ? (Number(st.daily_attempts) || 0) : 0;
      const isLimitReached =
        isTodayStatus &&
        !isTodayDone &&
        (Boolean(st.daily_limit_reached) || attemptsToday >= maxAttempts);
      const doneBadge = isTodayDone
        ? `<span class="badge badge-done">今日已完成</span>`
        : isLimitReached
        ? `<span class="badge badge-danger">今日已达上限 (${attemptsToday}/${maxAttempts})</span>`
        : attemptsToday > 0
        ? `<span class="badge badge-pending">今日待补跑 (${attemptsToday}/${maxAttempts})</span>`
        : `<span class="badge badge-pending">今日待完成</span>`;
      const errText = isTodayStatus && st.last_error ? String(st.last_error) : "";
      const errBadge = errText
        ? `<span class="badge badge-danger" title="${escapeHtml(errText)}">异常: ${escapeHtml(errText.length > 28 ? `${errText.slice(0, 28)}…` : errText)}</span>`
        : "";
      const oauthBadge = a.oauth_ready
        ? `<span class="badge badge-done">移动OAuth已授权</span>`
        : `<span class="badge badge-off">首次待授权</span>`;
      const loginBadge = a.logging_in
        ? `<span class="badge badge-pending">正在 Edge 中登录（切换完成后请手动关闭浏览器）</span>`
        : "";
      const detectedText = a.detected_name ? ` · 真实登录名: ${escapeHtml(a.detected_name)}` : "";
      const safeId = escapeHtml(a.id);
      const safePoints = Number(st.points) || 0;
      const safeStreak = Number(st.streak) || 0;
      return `
        <div class="account-card ${isAct ? "active" : ""}">
          <div class="account-card-top">
            <div class="account-identity">
              <div class="account-name-row">
                <span class="task-row-title">${escapeHtml(a.name)}</span>
                <span class="account-email-text">${escapeHtml(a.email || "未填邮箱")}</span>
              </div>
              <div class="task-row-meta">
                积分: ${safePoints} · 连胜: ${safeStreak} 天${detectedText} · 配置目录: ${escapeHtml(a.profile_dir)}
              </div>
            </div>
            <div class="account-actions">
              <label class="check-item" title="参与每日定时自动执行">
                <input type="checkbox" data-action="toggle-enabled" data-account-id="${safeId}" ${a.enabled !== false ? "checked" : ""} />
                <span>定时启用</span>
              </label>
              <button class="btn btn-sm btn-secondary" data-action="switch" data-account-id="${safeId}">${isAct ? "当前视图" : "切换"}</button>
              <button class="btn btn-sm btn-secondary" data-action="edit" data-account-id="${safeId}">编辑</button>
              <button class="btn btn-sm btn-primary" data-action="login" data-account-id="${safeId}">打开Edge登录</button>
              <button class="btn btn-sm btn-ghost" data-action="delete" data-account-id="${safeId}">移除</button>
            </div>
          </div>
          <div class="account-badges">${doneBadge}${errBadge}${oauthBadge}${loginBadge}</div>
        </div>
      `;
    })
    .join("");
}

function renderSettings(state) {
  const cfg = state.config || {};
  const s = cfg.schedule || {};
  const t = cfg.tasks || {};
  const b = cfg.browser || {};
  const u = cfg.ui || {};
  const sysInfo = state.system || {};

  // Always keep instant-save switches & system status synced
  document.getElementById("cfgStartup").checked = Boolean(sysInfo.startup_autostart);
  document.getElementById("cfgMinToTray").checked = Boolean(u.minimize_to_tray);
  const taskDescEl = document.getElementById("winTaskDesc");
  if (sysInfo.task_syncing) {
    taskDescEl.textContent = "正在后台同步 Windows 计划任务，请稍候...";
  } else if (sysInfo.task_sync_error) {
    taskDescEl.textContent = `计划任务同步失败：${sysInfo.task_sync_error}`;
  } else if (sysInfo.win_task_installed) {
    taskDescEl.textContent = `已安装计划任务 [MicrosoftRewards_DesktopAuto]，每日 ${s.time || "08:30"} (+0~${s.random_jitter_min ?? 30}m 抖动) 自动检查`;
  } else {
    taskDescEl.textContent = "尚未安装系统计划任务，开启后即使关闭软件也能到点后台静默执行";
  }

  const installBtn = document.getElementById("btnInstallWinTask");
  const uninstallBtn = document.getElementById("btnUninstallWinTask");
  const taskBusy = isWinTaskBusy || Boolean(sysInfo.task_syncing);
  if (installBtn) installBtn.disabled = taskBusy;
  if (uninstallBtn) uninstallBtn.disabled = taskBusy;

  const cleanBtn = document.getElementById("btnCleanCache");
  if (cleanBtn) {
    const running = Boolean(state.progress && state.progress.running);
    cleanBtn.disabled = running || Boolean(sysInfo.cache_cleaning);
  }

  if (settingsDirty) return;

  document.getElementById("cfgSchedEnabled").checked = Boolean(s.enabled);
  const autoLaunchEl = document.getElementById("cfgAutoRunOnLaunch");
  if (autoLaunchEl) autoLaunchEl.checked = Boolean(s.auto_run_on_launch);
  document.getElementById("cfgSchedTime").value = s.time || "08:30";
  document.getElementById("cfgRandomJitter").value = s.random_jitter_min ?? 30;
  document.getElementById("cfgAccountGapMin").value = s.account_gap_min ?? 8;
  document.getElementById("cfgAccountGapMax").value = s.account_gap_max ?? 20;
  document.getElementById("cfgRetryMin").value = s.retry_interval_min ?? 60;
  document.getElementById("cfgEdgeMode").value = normalizeEdgeMode(b.edge_browse_mode);
  document.getElementById("cfgMinDelay").value = b.min_search_delay ?? 20;
  document.getElementById("cfgMaxDelay").value = b.max_search_delay ?? 45;

  document.getElementById("tskDailySet").checked = Boolean(t.daily_set);
  document.getElementById("tskEarn").checked = Boolean(t.earn_tasks);
  document.getElementById("tskMobile").checked = Boolean(t.mobile_checkin);
  document.getElementById("tskEdge").checked = Boolean(t.edge_browse);
  document.getElementById("tskSearch").checked = Boolean(t.bing_search);
  document.getElementById("tskClaim").checked = Boolean(t.auto_claim);
}

function appendLogs(logs) {
  if (!logs || logs.length === 0) return;
  const box = document.getElementById("logConsole");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  for (const entry of logs) {
    if (entry.seq <= lastLogSeq) continue;
    lastLogSeq = entry.seq;
    const row = document.createElement("div");
    row.className = `log-line log-${escapeHtml(entry.level)}`;
    row.innerHTML = `<span class="log-ts">[${escapeHtml(entry.ts)}][${escapeHtml(entry.stage)}]</span>${escapeHtml(entry.message)}`;
    box.appendChild(row);
  }
  while (box.childNodes.length > MAX_LOG_DOM_NODES) {
    box.removeChild(box.firstChild);
  }
  if (nearBottom) {
    box.scrollTop = box.scrollHeight;
  }
}

function resolveRunningAccountLabel(prog, state) {
  const runId = (prog && prog.account_id) || (state && state.running_account_id) || "";
  if (!runId) return "";
  const accounts = (state && state.accounts) || [];
  const acc = accounts.find((a) => a.id === runId);
  if (acc) {
    return acc.name && acc.name !== runId ? `${acc.name} (${runId})` : runId;
  }
  return runId;
}

function setActionButtonsDisabled(disabled) {
  const inspectBtn = document.getElementById("btnInspect");
  const runAllBtn = document.getElementById("btnRunAll");
  const qClaimBtn = document.getElementById("btnQuickClaim");
  if (inspectBtn) inspectBtn.disabled = disabled;
  if (runAllBtn) runAllBtn.disabled = disabled;
  if (qClaimBtn) qClaimBtn.disabled = disabled;
  document.querySelectorAll(".js-run-module").forEach((btn) => {
    btn.disabled = disabled;
  });
}

function renderProgress(prog, state) {
  const running = Boolean(prog && prog.running);
  if (!running) {
    isStopping = false;
  } else {
    isStartingAction = false;
  }
  const accLabel = running ? resolveRunningAccountLabel(prog, state) : "";
  const rawDetail = (prog && prog.detail) || "执行中...";
  const detailText = isStopping && running ? "正在停止任务并关闭浏览器..." : rawDetail;
  const fullDetail = accLabel ? `[${accLabel}] ${detailText}` : detailText;

  const chip = document.getElementById("globalStatusChip");
  chip.textContent = running ? fullDetail : "就绪";
  chip.title = running ? fullDetail : "就绪";
  chip.classList.toggle("running", running);

  const runAllBtn = document.getElementById("btnRunAll");
  runAllBtn.classList.toggle("hidden", running);
  runAllBtn.disabled = running || isStartingAction;
  document.getElementById("btnInspect").disabled = running || isStartingAction;
  const stopBtn = document.getElementById("btnStop");
  stopBtn.classList.toggle("hidden", !running);
  stopBtn.disabled = false;
  stopBtn.textContent = isStopping && running ? "正在停止..." : "停止任务";

  const qClaimBtn = document.getElementById("btnQuickClaim");
  if (qClaimBtn) qClaimBtn.disabled = running || isStartingAction;
  document.querySelectorAll(".js-run-module").forEach((btn) => {
    btn.disabled = running || isStartingAction;
  });

  const banner = document.getElementById("progressBanner");
  banner.classList.toggle("hidden", !running);
  if (running) {
    const detailEl = document.getElementById("progressDetail");
    detailEl.textContent = fullDetail;
    detailEl.title = fullDetail;
    document.getElementById("progressPercent").textContent = `${prog.percent || 0}%`;
    document.getElementById("progressFill").style.width = `${prog.percent || 0}%`;
  }
}

async function pollState() {
  const bridge = api();
  if (!bridge) return;
  const reqSeq = ++pollSeqCounter;
  try {
    const state = await bridge.get_state(lastLogSeq);
    if (!state) return;

    try {
      appendLogs(state.logs);
    } catch (e) {
      console.error("appendLogs failed:", e);
    }

    if (reqSeq < latestAppliedPollSeq) return;
    latestAppliedPollSeq = reqSeq;
    currentState = state;

    const syncErr = (state.system && state.system.task_sync_error) ? String(state.system.task_sync_error) : "";
    if (syncErr && syncErr !== lastTaskSyncError) {
      lastTaskSyncError = syncErr;
      showToast(`Windows 计划任务同步失败：${syncErr}`);
    } else if (!syncErr) {
      lastTaskSyncError = "";
    }

    try {
      const theme = (state.config && state.config.ui && state.config.ui.theme) || "light";
      if (document.body.getAttribute("data-theme") !== theme) {
        document.body.setAttribute("data-theme", theme);
        document.getElementById("themeToggleText").textContent = theme === "dark" ? "浅色模式" : "深色模式";
        document.getElementById("themeToggleIcon").textContent = theme === "dark" ? "☀" : "☾";
      }
    } catch (e) {
      console.error("theme sync failed:", e);
    }

    const sections = [
      ["renderProgress", () => renderProgress(state.progress, state)],
      ["renderDashboard", () => renderDashboard(state)],
      ["renderTaskDetails", () => renderTaskDetails(state)],
      ["renderAccounts", () => renderAccounts(state)],
      ["renderSettings", () => renderSettings(state)],
    ];
    for (const [name, fn] of sections) {
      try {
        fn();
      } catch (e) {
        console.error(`${name} failed:`, e);
      }
    }
  } catch (e) {
    console.error(e);
  }
}

function wakePollingFast(delayMs = 200) {
  if (!pollingStarted || !uiVisible || document.hidden) return;
  if (pollTimerId) {
    clearTimeout(pollTimerId);
    pollTimerId = null;
  }
  pollTimerId = setTimeout(async () => {
    if (uiVisible && !document.hidden) {
      isPolling = true;
      try {
        await pollState();
      } finally {
        isPolling = false;
      }
    }
    scheduleNextPoll();
  }, delayMs);
}

async function runSingleModule(mod) {
  const bridge = requireApi();
  if (!bridge || !mod || isStartingAction) return;
  isStartingAction = true;
  setActionButtonsDisabled(true);
  try {
    const res = await callBridge(() => bridge.run_module(mod, null), "启动模块异常，请稍后重试");
    if (!res || !res.ok) {
      isStartingAction = false;
      setActionButtonsDisabled(Boolean(currentState && currentState.progress && currentState.progress.running));
      if (res) showToast(res.message || "无法启动模块");
      return;
    }
    showToast("已开始执行所选模块");
    wakePollingFast(180);
  } finally {
    setTimeout(() => {
      if (isStartingAction && !(currentState && currentState.progress && currentState.progress.running)) {
        isStartingAction = false;
        pollState();
      }
    }, 1500);
  }
}

async function switchAccount(id) {
  const bridge = requireApi();
  if (!bridge || !id) return;
  const res = await callBridge(() => bridge.switch_account(id), "切换账号异常，请稍后重试");
  if (!res) return;
  if (res.ok === false) {
    showToast(res.message || "切换账号失败");
    return;
  }
  lastAccountsSig = "";
  lastDashboardSig = "";
  lastTasksSig = "";
  await pollState();
}

async function loginAccount(id) {
  const bridge = requireApi();
  if (!bridge) return;
  const res = await callBridge(() => bridge.login_account(id), "无法打开登录窗口，请稍后重试");
  if (!res) return;
  if (!res.ok) showToast(res.message || "无法打开登录窗口");
  else showToast(res.message || "Edge 登录窗口已打开，切换完成后请手动关闭");
  lastAccountsSig = "";
  await pollState();
}

async function toggleAccountEnabled(id, enabled, checkboxEl = null) {
  const bridge = requireApi();
  if (!bridge || !id) {
    if (checkboxEl) checkboxEl.checked = !enabled;
    return;
  }
  const res = await callBridge(
    () => bridge.toggle_account_enabled(id, Boolean(enabled)),
    "更新账号状态异常，请稍后重试"
  );
  if (!res || res.ok === false) {
    if (checkboxEl) checkboxEl.checked = !enabled;
    if (res) showToast(res.message || "更新账号状态失败");
  }
  lastAccountsSig = "";
  await pollState();
}

async function deleteAccount(id) {
  const bridge = requireApi();
  if (!bridge || !id) return;
  const acc = ((currentState && currentState.accounts) || []).find((a) => a.id === id);
  const label = acc ? `${acc.name} (${acc.email || acc.id})` : id;
  if (!window.confirm(`确定要从列表中移除账号【${label}】吗？（本地浏览器配置目录不会被误删）`)) {
    return;
  }
  const res = await callBridge(() => bridge.delete_account(id), "移除账号异常，请稍后重试");
  if (!res) return;
  if (!res.ok) showToast(res.message || "删除失败");
  else {
    showToast("已移除账号");
    lastAccountsSig = "";
    lastDashboardSig = "";
    lastTasksSig = "";
    await pollState();
  }
}

function switchView(view) {
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.getAttribute("data-view") === view);
  });
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  const targetView = document.getElementById(`view-${view}`);
  if (targetView) targetView.classList.add("active");
  document.getElementById("pageTitle").textContent = VIEW_TITLES[view] || "总览看板";
  if (view === "settings") {
    const bridge = api();
    if (bridge) {
      callBridge(() => bridge.refresh_system_status(), null).then(() => pollState());
    }
  }
}

function openAddAccountModal() {
  document.getElementById("modalAccName").value = "";
  document.getElementById("modalAccEmail").value = "";
  document.getElementById("addAccountModal").classList.remove("hidden");
}

function closeAddAccountModal() {
  document.getElementById("addAccountModal").classList.add("hidden");
}

function openEditAccountModal(id) {
  const acc = ((currentState && currentState.accounts) || []).find((a) => a.id === id);
  if (!acc) return;
  editingAccountId = id;
  document.getElementById("editAccName").value = acc.name || "";
  document.getElementById("editAccEmail").value = acc.email || "";
  document.getElementById("editAccountModal").classList.remove("hidden");
}

function closeEditAccountModal() {
  editingAccountId = null;
  document.getElementById("editAccountModal").classList.add("hidden");
}

async function saveEditedAccount() {
  const bridge = requireApi();
  if (!bridge || !editingAccountId) return;
  const name = document.getElementById("editAccName").value.trim();
  const email = document.getElementById("editAccEmail").value.trim();
  const res = await callBridge(
    () => bridge.update_account(editingAccountId, name, email),
    "保存账号信息异常，请稍后重试"
  );
  if (!res) return;
  if (!res.ok) {
    showToast(res.message || "保存失败");
    return;
  }
  showToast("账号信息已更新");
  lastAccountsSig = "";
  lastDashboardSig = "";
  closeEditAccountModal();
  await pollState();
}

async function handleCreateAccount(name, email, alsoLogin) {
  const bridge = requireApi();
  if (!bridge) return false;
  if (isCreatingAccount) return false;
  if (!email && !name) {
    showToast("请填写账号备注或邮箱");
    return false;
  }
  isCreatingAccount = true;
  try {
    const res = await callBridge(
      () =>
        alsoLogin
          ? bridge.add_and_login_account(name || email, email)
          : bridge.add_account(name || email, email),
      "新增账号异常，请稍后重试"
    );
    if (!res) return false;
    if (!res.ok) {
      showToast(res.message || "新增账号失败");
      return false;
    }
    showToast(
      alsoLogin
        ? "已创建账号并打开独立 Edge 窗口（窗口不会自动关闭，请登录后手动关闭）"
        : "账号已添加，可随时点击「登录账号」"
    );
    lastAccountsSig = "";
    lastDashboardSig = "";
    lastTasksSig = "";
    await pollState();
    return true;
  } finally {
    isCreatingAccount = false;
  }
}

function parseNumericField(id, label, { integer = false, min = 0, max = 1000 }) {
  const el = document.getElementById(id);
  const raw = el ? String(el.value || "").trim() : "";
  if (raw === "") {
    showToast(`${label} 不能为空`);
    return null;
  }
  const num = Number(raw);
  if (!Number.isFinite(num)) {
    showToast(`${label} 必须是有效数字`);
    return null;
  }
  if (integer && !Number.isInteger(num)) {
    showToast(`${label} 必须是整数`);
    return null;
  }
  if (num < min || num > max) {
    showToast(`${label} 须在 ${min} ~ ${max} 之间`);
    return null;
  }
  return num;
}

function bindEvents() {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchView(btn.getAttribute("data-view"));
    });
  });

  document.getElementById("sidebarAccountPill").addEventListener("click", () => {
    switchView("accounts");
  });

  document.getElementById("topbarAccountSelect").addEventListener("change", (e) => {
    switchAccount(e.target.value);
  });

  // Delegated single-module execution buttons (Dashboard + Tasks view)
  const handleRunModuleClick = (e) => {
    const btn = e.target.closest(".js-run-module");
    if (!btn || btn.disabled) return;
    const mod = btn.getAttribute("data-module");
    if (mod) runSingleModule(mod);
  };
  document.getElementById("modulesGrid").addEventListener("click", handleRunModuleClick);
  document.getElementById("view-tasks").addEventListener("click", handleRunModuleClick);

  // Delegated account actions (switch / edit / login / delete / toggle-enabled)
  const accountsList = document.getElementById("accountsList");
  accountsList.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-action]");
    if (!btn) return;
    const action = btn.getAttribute("data-action");
    const accId = btn.getAttribute("data-account-id");
    if (!accId) return;
    if (action === "switch") switchAccount(accId);
    else if (action === "edit") openEditAccountModal(accId);
    else if (action === "login") loginAccount(accId);
    else if (action === "delete") deleteAccount(accId);
  });
  accountsList.addEventListener("change", (e) => {
    const chk = e.target.closest('input[data-action="toggle-enabled"]');
    if (!chk) return;
    const accId = chk.getAttribute("data-account-id");
    if (accId) toggleAccountEnabled(accId, chk.checked, chk);
  });

  document.getElementById("btnTopAddAccount").addEventListener("click", openAddAccountModal);
  document.getElementById("btnCloseAccModal").addEventListener("click", closeAddAccountModal);
  document.getElementById("btnCancelAccModal").addEventListener("click", closeAddAccountModal);
  document.getElementById("addAccountModal").addEventListener("click", (e) => {
    if (e.target.id === "addAccountModal") closeAddAccountModal();
  });

  document.getElementById("btnModalOnlyAdd").addEventListener("click", async () => {
    const ok = await handleCreateAccount(
      document.getElementById("modalAccName").value.trim(),
      document.getElementById("modalAccEmail").value.trim(),
      false
    );
    if (ok) closeAddAccountModal();
  });

  document.getElementById("btnModalAddAndLogin").addEventListener("click", async () => {
    const ok = await handleCreateAccount(
      document.getElementById("modalAccName").value.trim(),
      document.getElementById("modalAccEmail").value.trim(),
      true
    );
    if (ok) closeAddAccountModal();
  });

  document.getElementById("btnTopLogin").addEventListener("click", async () => {
    const sel = document.getElementById("topbarAccountSelect");
    await loginAccount(sel ? sel.value : null);
  });

  document.getElementById("btnInspect").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge || isStartingAction) return;
    isStartingAction = true;
    setActionButtonsDisabled(true);
    try {
      const res = await callBridge(() => bridge.refresh_status(null), "启动状态检测异常，请稍后重试");
      if (!res || !res.ok) {
        isStartingAction = false;
        setActionButtonsDisabled(Boolean(currentState && currentState.progress && currentState.progress.running));
        if (res) showToast(res.message || "无法启动状态检测");
        return;
      }
      showToast("正在检测账号最新状态...");
      wakePollingFast(180);
    } finally {
      setTimeout(() => {
        if (isStartingAction && !(currentState && currentState.progress && currentState.progress.running)) {
          isStartingAction = false;
          pollState();
        }
      }, 1500);
    }
  });

  document.getElementById("btnRunAll").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge || isStartingAction) return;
    isStartingAction = true;
    setActionButtonsDisabled(true);
    try {
      const res = await callBridge(() => bridge.run_all(null), "启动自动化任务异常，请稍后重试");
      if (!res || !res.ok) {
        isStartingAction = false;
        setActionButtonsDisabled(Boolean(currentState && currentState.progress && currentState.progress.running));
        if (res) showToast(res.message || "无法启动自动化任务");
        return;
      }
      showToast("已启动全套自动化任务");
      wakePollingFast(180);
    } finally {
      setTimeout(() => {
        if (isStartingAction && !(currentState && currentState.progress && currentState.progress.running)) {
          isStartingAction = false;
          pollState();
        }
      }, 1500);
    }
  });

  document.getElementById("btnQuickClaim").addEventListener("click", () => {
    const btn = document.getElementById("btnQuickClaim");
    if (btn && btn.disabled) return;
    runSingleModule("auto_claim");
  });

  document.getElementById("btnStop").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    isStopping = true;
    isStartingAction = false;
    const stopBtn = document.getElementById("btnStop");
    if (stopBtn) {
      stopBtn.disabled = false;
      stopBtn.textContent = "正在停止...";
    }
    const chip = document.getElementById("globalStatusChip");
    if (chip) chip.textContent = "正在停止任务并关闭浏览器...";
    const detailEl = document.getElementById("progressDetail");
    if (detailEl) detailEl.textContent = "正在停止任务并关闭浏览器...";

    const res = await callBridge(() => bridge.stop_run(), "停止指令发送异常，请稍候重试");
    if (res) {
      showToast(res.message || "已发送停止指令，正在中断任务...");
    }
    await pollState();
  });

  document.getElementById("btnAddAccount").addEventListener("click", async () => {
    const ok = await handleCreateAccount(
      document.getElementById("newAccName").value.trim(),
      document.getElementById("newAccEmail").value.trim(),
      false
    );
    if (ok) {
      document.getElementById("newAccName").value = "";
      document.getElementById("newAccEmail").value = "";
    }
  });

  document.getElementById("btnAddAndLogin").addEventListener("click", async () => {
    const ok = await handleCreateAccount(
      document.getElementById("newAccName").value.trim(),
      document.getElementById("newAccEmail").value.trim(),
      true
    );
    if (ok) {
      document.getElementById("newAccName").value = "";
      document.getElementById("newAccEmail").value = "";
    }
  });

  document.getElementById("btnCloseEditModal").addEventListener("click", closeEditAccountModal);
  document.getElementById("btnCancelEditModal").addEventListener("click", closeEditAccountModal);
  document.getElementById("btnSaveEditModal").addEventListener("click", saveEditedAccount);
  document.getElementById("editAccountModal").addEventListener("click", (e) => {
    if (e.target.id === "editAccountModal") closeEditAccountModal();
  });

  document.querySelectorAll("#view-settings input, #view-settings select").forEach((el) => {
    if (el.id === "cfgStartup" || el.id === "cfgMinToTray") return;
    el.addEventListener("change", () => { setSettingsDirty(true); });
    if (el.tagName === "INPUT" && el.type !== "checkbox") {
      el.addEventListener("input", () => { setSettingsDirty(true); });
    }
  });

  document.getElementById("btnResetSettings").addEventListener("click", () => {
    setSettingsDirty(false);
    if (currentState) {
      renderSettings(currentState);
    }
    showToast("已撤销未保存修改");
  });

  document.getElementById("cfgMinToTray").addEventListener("change", async (e) => {
    const bridge = requireApi();
    const checked = e.target.checked;
    if (!bridge) {
      e.target.checked = !checked;
      return;
    }
    const res = await callBridge(
      () => bridge.save_settings({ ui: { minimize_to_tray: checked } }),
      "保存托盘设置失败"
    );
    if (res && res.ok) {
      showToast(checked ? "已开启：关闭窗口时最小化到托盘" : "已关闭：点击 × 将直接退出程序");
      await pollState();
    } else {
      e.target.checked = !checked;
      if (res) showToast(res.message || "保存托盘设置失败");
    }
  });

  document.getElementById("btnSaveSettings").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;

    const retryMin = parseNumericField("cfgRetryMin", "失败/冷却重试间隔", { integer: true, min: 15, max: 240 });
    if (retryMin === null) return;
    const jitterMin = parseNumericField("cfgRandomJitter", "每日随机启动抖动", { integer: true, min: 0, max: 180 });
    if (jitterMin === null) return;
    const gapMin = parseNumericField("cfgAccountGapMin", "多账号最小冷却间隔", { integer: true, min: 0, max: 120 });
    if (gapMin === null) return;
    const gapMax = parseNumericField("cfgAccountGapMax", "多账号最大冷却间隔", { integer: true, min: 0, max: 180 });
    if (gapMax === null) return;
    if (gapMin > gapMax) {
      showToast("多账号冷却间隔最小值不能大于最大值");
      return;
    }
    const minDelay = parseNumericField("cfgMinDelay", "搜索最小间隔", { integer: false, min: 5, max: 120 });
    if (minDelay === null) return;
    const maxDelay = parseNumericField("cfgMaxDelay", "搜索最大间隔", { integer: false, min: 5, max: 120 });
    if (maxDelay === null) return;
    if (minDelay > maxDelay) {
      showToast("搜索防风控最小间隔不能大于最大间隔");
      return;
    }

    const schedTime = (document.getElementById("cfgSchedTime").value || "").trim() || "08:30";
    const edgeMode = normalizeEdgeMode(document.getElementById("cfgEdgeMode").value);
    const autoLaunchEl = document.getElementById("cfgAutoRunOnLaunch");
    const partial = {
      schedule: {
        enabled: document.getElementById("cfgSchedEnabled").checked,
        auto_run_on_launch: autoLaunchEl ? autoLaunchEl.checked : false,
        time: schedTime,
        retry_interval_min: retryMin,
        random_jitter_min: jitterMin,
        account_gap_min: gapMin,
        account_gap_max: gapMax,
      },
      tasks: {
        daily_set: document.getElementById("tskDailySet").checked,
        earn_tasks: document.getElementById("tskEarn").checked,
        mobile_checkin: document.getElementById("tskMobile").checked,
        edge_browse: document.getElementById("tskEdge").checked,
        bing_search: document.getElementById("tskSearch").checked,
        auto_claim: document.getElementById("tskClaim").checked,
      },
      browser: {
        headless_for_tasks: true,
        edge_browse_mode: edgeMode,
        min_search_delay: minDelay,
        max_search_delay: maxDelay,
      },
      ui: {
        minimize_to_tray: document.getElementById("cfgMinToTray").checked,
      },
    };
    const res = await callBridge(() => bridge.save_settings(partial), "保存设置异常，请稍后重试");
    if (!res) return;
    if (!res.ok) {
      showToast(res.message || "保存设置失败");
      return;
    }
    setSettingsDirty(false);
    showToast(
      res.task_syncing
        ? "计划与防风控参数已保存，正在后台同步 Windows 计划任务"
        : "计划与防风控参数已保存"
    );
    await pollState();
    if (res.task_syncing) {
      wakePollingFast(1500);
    }
  });

  document.getElementById("btnInstallWinTask").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge || isWinTaskBusy) return;
    isWinTaskBusy = true;
    const installBtn = document.getElementById("btnInstallWinTask");
    const uninstallBtn = document.getElementById("btnUninstallWinTask");
    if (installBtn) installBtn.disabled = true;
    if (uninstallBtn) uninstallBtn.disabled = true;
    try {
      const t = (document.getElementById("cfgSchedTime").value || "").trim() || "08:30";
      const res = await callBridge(() => bridge.install_win_task(t), "安装定时任务异常，请稍后重试");
      if (res && res.ok) {
        showToast(res.message || "Windows 定时任务安装成功");
      } else if (res) {
        showToast(res.message || "安装失败，请查看日志");
      }
      await pollState();
    } finally {
      isWinTaskBusy = false;
      if (currentState) renderSettings(currentState);
    }
  });

  document.getElementById("btnUninstallWinTask").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge || isWinTaskBusy) return;
    isWinTaskBusy = true;
    const installBtn = document.getElementById("btnInstallWinTask");
    const uninstallBtn = document.getElementById("btnUninstallWinTask");
    if (installBtn) installBtn.disabled = true;
    if (uninstallBtn) uninstallBtn.disabled = true;
    try {
      const res = await callBridge(() => bridge.uninstall_win_task(), "卸载定时任务异常，请稍后重试");
      if (res && res.ok) {
        showToast(res.message || "已卸载 Windows 定时任务");
      } else if (res) {
        showToast(res.message || "卸载失败，请查看日志");
      }
      await pollState();
    } finally {
      isWinTaskBusy = false;
      if (currentState) renderSettings(currentState);
    }
  });

  document.getElementById("cfgStartup").addEventListener("change", async (e) => {
    const bridge = requireApi();
    const enabled = e.target.checked;
    if (!bridge) {
      e.target.checked = !enabled;
      return;
    }
    const res = await callBridge(() => bridge.toggle_startup(enabled), "设置开机自启失败");
    if (!res || !res.ok) {
      e.target.checked = !enabled;
      if (res) showToast(res.message || "设置开机自启失败");
      return;
    }
    showToast(res.message || (enabled ? "已开启开机自启" : "已关闭开机自启"));
    await pollState();
  });

  document.getElementById("btnCleanCache").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const res = await callBridge(() => bridge.clean_cache(), "清理缓存异常，请稍后重试");
    if (!res) return;
    if (!res.ok) {
      showToast(res.message || "清理缓存失败");
    } else if (res.started) {
      showToast(res.message || "已在后台开始清理浏览器缓存");
    } else {
      showToast(`已清理 ${res.profiles || 0} 个配置目录，释放 ${res.freed_mb || 0} MB`);
    }
    await pollState();
  });

  document.getElementById("btnOpenLogsDir").addEventListener("click", () => {
    const bridge = requireApi();
    if (bridge) callBridge(() => bridge.open_logs_folder(), "无法打开日志目录");
  });
  document.getElementById("btnOpenLogsDir2").addEventListener("click", () => {
    const bridge = requireApi();
    if (bridge) callBridge(() => bridge.open_logs_folder(), "无法打开日志目录");
  });
  document.getElementById("btnClearLogs").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const ok = await callBridge(() => bridge.clear_logs(), "清空日志失败");
    if (ok !== null) {
      document.getElementById("logConsole").innerHTML = "";
    }
  });

  document.getElementById("themeToggleBtn").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const cur = document.body.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    const res = await callBridge(() => bridge.save_settings({ ui: { theme: next } }), "切换主题失败");
    if (res && res.ok) {
      await pollState();
    }
  });
}

function scheduleNextPoll() {
  if (pollTimerId) {
    clearTimeout(pollTimerId);
    pollTimerId = null;
  }
  if (!uiVisible || document.hidden) return;
  const running = Boolean(currentState && currentState.progress && currentState.progress.running);
  const syncing = Boolean(currentState && currentState.system && currentState.system.task_syncing);
  pollTimerId = setTimeout(async () => {
    if (uiVisible && !document.hidden && !isPolling) {
      isPolling = true;
      try {
        await pollState();
      } finally {
        isPolling = false;
      }
    }
    scheduleNextPoll();
  }, running || syncing ? 1200 : 4000);
}

function startApiPolling() {
  if (pollingStarted || !api()) return;
  pollingStarted = true;
  if (uiVisible && !document.hidden) {
    isPolling = true;
    pollState().finally(() => {
      isPolling = false;
      scheduleNextPoll();
    });
  }
}

window.__setUiVisible = function (visible) {
  uiVisible = Boolean(visible);
  if (!uiVisible) {
    if (pollTimerId) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
    return;
  }
  if (!pollingStarted) {
    startApiPolling();
    return;
  }
  if (!document.hidden && !isPolling) {
    isPolling = true;
    pollState().finally(() => {
      isPolling = false;
      scheduleNextPoll();
    });
  } else {
    scheduleNextPoll();
  }
};

document.addEventListener("visibilitychange", () => {
  if (!pollingStarted) return;
  if (document.hidden || !uiVisible) {
    if (pollTimerId) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
  } else if (!isPolling) {
    isPolling = true;
    pollState().finally(() => {
      isPolling = false;
      scheduleNextPoll();
    });
  }
});

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  startApiPolling();
});

window.addEventListener("pywebviewready", startApiPolling);
