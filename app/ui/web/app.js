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

const MAX_LOG_DOM_NODES = 500;

const VIEW_TITLES = {
  dashboard: "总览看板",
  tasks: "任务明细",
  accounts: "账号管理",
  settings: "定时与设置",
  logs: "实时日志",
};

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
  const snap = state.snapshot;
  const st = state.daily_status || {};
  const acc = state.active_account || {};
  const todayIso = localTodayIso();
  const isRunning = Boolean(state.progress && state.progress.running);

  const sig = JSON.stringify({ snap, st, acc, todayIso, isRunning });
  if (sig === lastDashboardSig) return;
  lastDashboardSig = sig;

  document.getElementById("sidebarAccName").textContent = (snap && snap.account_name) || acc.name || "未命名";
  document.getElementById("sidebarAccEmail").textContent = acc.email || acc.id || "";
  document.getElementById("sidebarAvatar").textContent = ((acc.name || acc.email || "R")[0] || "R").toUpperCase();

  document.getElementById("heroPoints").textContent = snap ? snap.total_points.toLocaleString() : (st.points || "--");
  document.getElementById("heroSnapshotTime").textContent = snap ? `核验于 ${snap.timestamp}` : "尚未实时检测";
  document.getElementById("heroStreak").textContent = `${snap ? snap.streak_days : (st.streak || "--")} 天`;

  const isStatusToday = st.date === todayIso;
  const todayGain = isStatusToday ? (st.gained || 0) : 0;
  document.getElementById("heroTodayGain").textContent = `今日新增: +${todayGain} 积分`;

  const claimable = snap ? snap.claimable_points : 0;
  document.getElementById("heroClaimable").textContent = claimable;
  const qClaimBtn = document.getElementById("btnQuickClaim");
  qClaimBtn.classList.toggle("hidden", claimable <= 0);
  qClaimBtn.disabled = isRunning;

  const isSnapToday = Boolean(snap && typeof snap.timestamp === "string" && snap.timestamp.slice(0, 10) === todayIso);
  const overallEl = document.getElementById("heroOverall");
  const missingEl = document.getElementById("heroMissingSummary");
  if (!snap) {
    overallEl.textContent = "待检测";
    overallEl.style.color = "var(--text-secondary)";
    missingEl.textContent = "点击右上角“实时检测状态”读取真实进度";
  } else if (!isSnapToday) {
    overallEl.textContent = "待今日检测";
    overallEl.style.color = "var(--text-secondary)";
    missingEl.textContent = `上次核验于 ${snap.timestamp}，点击“实时检测状态”刷新`;
  } else if (snap.all_completed) {
    overallEl.textContent = "全部完成";
    overallEl.style.color = "var(--success)";
    missingEl.textContent = "今日所有可用任务已核验达标";
  } else {
    overallEl.textContent = `待完成 ${snap.missing_tasks.length} 项`;
    overallEl.style.color = "var(--warn)";
    missingEl.textContent = snap.missing_tasks.join(" · ");
  }

  // 5 Core Module Cards (Visual Search intentionally removed)
  const dsCur = snap ? snap.daily_set_current : 0;
  const dsTgt = snap ? (snap.daily_set_target || 3) : 3;
  const edCur = snap ? snap.earn_daily_points_current : 0;
  const edMax = snap ? snap.earn_daily_points_max : 0;
  const sr = snap ? snap.search : {};
  const mob = snap ? snap.mobile_checkin : {};
  const edge = snap ? snap.edge_browse : {};

  const srMax = sr.max_points || 0;
  const srCur = sr.current || 0;
  const srPct = srMax > 0 ? (srCur / srMax) * 100 : 0;
  const srDone = srMax > 0 && srCur >= srMax;

  const cards = [
    {
      key: "daily_set",
      title: "每日活动 (Daily Set)",
      sub: snap ? `进度: ${dsCur}/${dsTgt} 项` : "等待实时检测",
      pct: dsTgt > 0 ? (dsCur / dsTgt) * 100 : 0,
      done: snap && dsCur >= dsTgt,
      avail: true,
    },
    {
      key: "earn_tasks",
      title: "日常任务 (/earn)",
      sub: snap ? (edMax > 0 ? `积分: ${edCur}/${edMax} 分` : "已核验无待办积分任务") : "等待实时检测",
      pct: edMax > 0 ? (edCur / edMax) * 100 : (snap ? 100 : 0),
      done: snap && (edMax === 0 || edCur >= edMax),
      avail: true,
    },
    {
      key: "bing_search",
      title: "必应桌面搜索",
      sub: snap
        ? (srMax > 0 ? `实时额度: ${srCur}/${srMax} 分` : "未读取到积分明细额度")
        : "自动适配 15/60 分上限",
      pct: srPct,
      done: srDone,
      avail: true,
    },
    {
      key: "mobile_checkin",
      title: "移动应用每日签到",
      sub: snap
        ? (mob.available ? `签到: ${mob.current}/${mob.target} (${mob.oauth_ready ? "OAuth就绪" : "首次自动授权"})` : "当前账号无移动签到卡")
        : "DAPI 免手机自动签到",
      pct: mob.available ? (mob.current / Math.max(1, mob.target)) * 100 : (snap ? 100 : 0),
      done: Boolean(mob.completed),
      avail: !snap || mob.available,
    },
    {
      key: "edge_browse",
      title: "Edge 30 分钟浏览",
      sub: snap
        ? (edge.available ? `浏览时长: ${edge.current_min}/${edge.target_min} 分钟` : "当前账号无 Edge 浏览卡")
        : "后台低优先窗口真实计时",
      pct: edge.available ? (edge.current_min / Math.max(1, edge.target_min)) * 100 : (snap ? 100 : 0),
      done: Boolean(edge.completed),
      avail: !snap || edge.available,
    },
  ];

  const grid = document.getElementById("modulesGrid");
  grid.innerHTML = cards
    .map((c) => {
      const badgeCls = !c.avail ? "badge-off" : c.done ? "badge-done" : "badge-pending";
      const badgeTxt = !c.avail ? "账号无此项" : c.done ? "已完成" : snap ? "待完成" : "未检测";
      const ringColor = !c.avail ? "var(--text-secondary)" : c.done ? "var(--success)" : "var(--accent)";
      const disabledAttr = isRunning ? "disabled" : "";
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
  const snap = state.snapshot;
  const sig = JSON.stringify(
    snap
      ? {
          ds: snap.daily_set_cards,
          ed: snap.earn_daily_cards,
          pc: snap.punch_cards,
        }
      : null
  );
  if (sig === lastTasksSig) return;
  lastTasksSig = sig;
  const renderList = (elId, items, emptyText) => {
    const el = document.getElementById(elId);
    if (!snap) {
      el.innerHTML = `<div class="task-row"><div class="task-row-meta">请先点击右上角“实时检测状态”</div></div>`;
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
          item.points > 0 ? `+${item.points} 分` : "",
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

  renderList("dailySetList", snap ? snap.daily_set_cards : [], "暂无每日活动卡片");
  renderList("earnDailyList", snap ? snap.earn_daily_cards : [], "暂无日常任务卡片");
  renderList("punchCardList", snap ? snap.punch_cards : [], "暂无周期任务");
}

function renderAccounts(state) {
  const accounts = state.accounts || [];
  const activeId = state.config.active_account_id;
  const todayIso = localTodayIso();
  const sig = JSON.stringify({ accounts, activeId, todayIso });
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
      const st = a.daily_status || {};
      const isAct = a.id === activeId;
      const isTodayDone = st.date === todayIso && Boolean(st.completed);
      const doneBadge = isTodayDone
        ? `<span class="badge badge-done">今日已完成</span>`
        : `<span class="badge badge-pending">今日待完成</span>`;
      const oauthBadge = a.oauth_ready
        ? `<span class="badge badge-done">移动OAuth已授权</span>`
        : `<span class="badge badge-off">首次待授权</span>`;
      const loginBadge = a.logging_in
        ? `<span class="badge badge-pending">正在 Edge 中登录（切换完成后请手动关闭浏览器）</span>`
        : "";
      const detectedText = a.detected_name ? ` · 真实登录名: ${escapeHtml(a.detected_name)}` : "";
      const safeId = escapeHtml(a.id);
      return `
        <div class="account-card ${isAct ? "active" : ""}">
          <div class="account-card-top">
            <div class="account-identity">
              <div class="account-name-row">
                <span class="task-row-title">${escapeHtml(a.name)}</span>
                <span class="account-email-text">${escapeHtml(a.email || "未填邮箱")}</span>
              </div>
              <div class="task-row-meta">
                积分: ${st.points || 0} · 连胜: ${st.streak || 0} 天${detectedText} · 配置目录: ${escapeHtml(a.profile_dir)}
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
          <div class="account-badges">${doneBadge}${oauthBadge}${loginBadge}</div>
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
  document.getElementById("winTaskDesc").textContent = sysInfo.win_task_installed
    ? `已安装计划任务 [MicrosoftRewards_DesktopAuto]，每日 ${s.time || "08:30"} (+0~${s.random_jitter_min ?? 30}m 抖动) 自动检查`
    : "尚未安装系统计划任务，开启后即使关闭软件也能到点后台静默执行";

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
  document.getElementById("cfgApiFirstInspect").checked = b.api_first_inspect !== false;
  document.getElementById("cfgEdgeMode").value = b.edge_browse_mode || "background_window";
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

function renderProgress(prog, state) {
  const running = Boolean(prog && prog.running);
  if (!running) {
    isStopping = false;
  }
  const accLabel = running ? resolveRunningAccountLabel(prog, state) : "";
  const rawDetail = (prog && prog.detail) || "执行中...";
  const detailText = isStopping && running ? "正在停止任务并关闭浏览器..." : rawDetail;
  const fullDetail = accLabel ? `[${accLabel}] ${detailText}` : detailText;

  const chip = document.getElementById("globalStatusChip");
  chip.textContent = running ? fullDetail : "就绪";
  chip.title = running ? fullDetail : "就绪";
  chip.classList.toggle("running", running);

  document.getElementById("btnRunAll").classList.toggle("hidden", running);
  document.getElementById("btnInspect").disabled = running;
  const stopBtn = document.getElementById("btnStop");
  stopBtn.classList.toggle("hidden", !running);
  stopBtn.disabled = false;
  stopBtn.textContent = isStopping && running ? "正在停止..." : "停止任务";

  const qClaimBtn = document.getElementById("btnQuickClaim");
  if (qClaimBtn) qClaimBtn.disabled = running;
  document.querySelectorAll(".js-run-module").forEach((btn) => {
    btn.disabled = running;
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
  try {
    const state = await bridge.get_state(lastLogSeq);
    if (!state) return;
    currentState = state;
    const theme = (state.config && state.config.ui && state.config.ui.theme) || "light";
    document.body.setAttribute("data-theme", theme);
    document.getElementById("themeToggleText").textContent = theme === "dark" ? "浅色模式" : "深色模式";
    document.getElementById("themeToggleIcon").textContent = theme === "dark" ? "☀" : "☾";

    renderProgress(state.progress, state);
    renderDashboard(state);
    renderTaskDetails(state);
    renderAccounts(state);
    renderSettings(state);
    appendLogs(state.logs);
  } catch (e) {
    console.error(e);
  }
}

async function runSingleModule(mod) {
  const bridge = requireApi();
  if (!bridge || !mod) return;
  const res = await bridge.run_module(mod, null);
  if (!res || !res.ok) showToast((res && res.message) || "无法启动模块");
  else showToast("已开始执行所选模块");
}

async function switchAccount(id) {
  const bridge = requireApi();
  if (!bridge || !id) return;
  const res = await bridge.switch_account(id);
  if (res && res.ok === false) {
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
  const res = await bridge.login_account(id);
  if (!res || !res.ok) showToast((res && res.message) || "无法打开登录窗口");
  else showToast(res.message || "Edge 登录窗口已打开，切换完成后请手动关闭");
  lastAccountsSig = "";
  await pollState();
}

async function toggleAccountEnabled(id, enabled) {
  const bridge = requireApi();
  if (!bridge || !id) return;
  const res = await bridge.toggle_account_enabled(id, Boolean(enabled));
  if (res && res.ok === false) {
    showToast(res.message || "更新账号状态失败");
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
  const res = await bridge.delete_account(id);
  if (!res || !res.ok) showToast((res && res.message) || "删除失败");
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
  const res = await bridge.update_account(editingAccountId, name, email);
  if (!res || !res.ok) {
    showToast((res && res.message) || "保存失败");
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
    const res = alsoLogin
      ? await bridge.add_and_login_account(name || email, email)
      : await bridge.add_account(name || email, email);
    if (!res || !res.ok) {
      showToast((res && res.message) || "新增账号失败");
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
    if (accId) toggleAccountEnabled(accId, chk.checked);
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
    if (!bridge) return;
    const res = await bridge.refresh_status(null);
    if (!res || !res.ok) showToast((res && res.message) || "无法启动状态检测");
    else showToast("正在检测账号最新状态...");
  });

  document.getElementById("btnRunAll").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const res = await bridge.run_all(null);
    if (!res || !res.ok) showToast((res && res.message) || "无法启动自动化任务");
    else showToast("已启动全套自动化任务");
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
    const stopBtn = document.getElementById("btnStop");
    if (stopBtn) {
      stopBtn.disabled = false;
      stopBtn.textContent = "正在停止...";
    }
    const chip = document.getElementById("globalStatusChip");
    if (chip) chip.textContent = "正在停止任务并关闭浏览器...";
    const detailEl = document.getElementById("progressDetail");
    if (detailEl) detailEl.textContent = "正在停止任务并关闭浏览器...";

    try {
      const res = await bridge.stop_run();
      showToast((res && res.message) || "已发送停止指令，正在中断任务...");
    } catch (e) {
      showToast("停止指令发送异常，请稍候重试");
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
    el.addEventListener("change", () => { settingsDirty = true; });
    if (el.tagName === "INPUT" && el.type !== "checkbox") {
      el.addEventListener("input", () => { settingsDirty = true; });
    }
  });

  document.getElementById("cfgMinToTray").addEventListener("change", async (e) => {
    const bridge = requireApi();
    const checked = e.target.checked;
    if (!bridge) {
      e.target.checked = !checked;
      return;
    }
    const res = await bridge.save_settings({ ui: { minimize_to_tray: checked } });
    if (res && res.ok) {
      showToast(checked ? "已开启：关闭窗口时最小化到托盘" : "已关闭：点击 × 将直接退出程序");
      await pollState();
    } else {
      e.target.checked = !checked;
      showToast((res && res.message) || "保存托盘设置失败");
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
    const edgeMode = document.getElementById("cfgEdgeMode").value || "background_window";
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
        api_first_inspect: document.getElementById("cfgApiFirstInspect").checked,
        headless_for_tasks: edgeMode === "headless",
        edge_browse_mode: edgeMode,
        min_search_delay: minDelay,
        max_search_delay: maxDelay,
      },
      ui: {
        minimize_to_tray: document.getElementById("cfgMinToTray").checked,
      },
    };
    const res = await bridge.save_settings(partial);
    if (!res || !res.ok) {
      showToast((res && res.message) || "保存设置失败");
      return;
    }
    settingsDirty = false;
    showToast("计划与防风控参数已保存");
    await pollState();
  });

  document.getElementById("btnInstallWinTask").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const t = (document.getElementById("cfgSchedTime").value || "").trim() || "08:30";
    const res = await bridge.install_win_task(t);
    if (res && res.ok) {
      showToast(res.message || "Windows 定时任务安装成功");
    } else {
      showToast((res && res.message) || "安装失败，请查看日志");
    }
    await pollState();
  });

  document.getElementById("btnUninstallWinTask").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const res = await bridge.uninstall_win_task();
    if (res && res.ok) {
      showToast(res.message || "已卸载 Windows 定时任务");
    } else {
      showToast((res && res.message) || "卸载失败，请查看日志");
    }
    await pollState();
  });

  document.getElementById("cfgStartup").addEventListener("change", async (e) => {
    const bridge = requireApi();
    const enabled = e.target.checked;
    if (!bridge) {
      e.target.checked = !enabled;
      return;
    }
    const res = await bridge.toggle_startup(enabled);
    if (!res || !res.ok) {
      e.target.checked = !enabled;
      showToast((res && res.message) || "设置开机自启失败");
      return;
    }
    showToast(res.message || (enabled ? "已开启开机自启" : "已关闭开机自启"));
    await pollState();
  });

  document.getElementById("btnCleanCache").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const res = await bridge.clean_cache();
    if (!res || !res.ok) {
      showToast((res && res.message) || "清理缓存失败");
    } else if (res.started) {
      showToast(res.message || "已在后台开始清理浏览器缓存");
    } else {
      showToast(`已清理 ${res.profiles || 0} 个配置目录，释放 ${res.freed_mb || 0} MB`);
    }
    await pollState();
  });

  document.getElementById("btnOpenLogsDir").addEventListener("click", () => {
    const bridge = requireApi();
    if (bridge) bridge.open_logs_folder();
  });
  document.getElementById("btnOpenLogsDir2").addEventListener("click", () => {
    const bridge = requireApi();
    if (bridge) bridge.open_logs_folder();
  });
  document.getElementById("btnClearLogs").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    await bridge.clear_logs();
    document.getElementById("logConsole").innerHTML = "";
  });

  document.getElementById("themeToggleBtn").addEventListener("click", async () => {
    const bridge = requireApi();
    if (!bridge) return;
    const cur = document.body.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    await bridge.save_settings({ ui: { theme: next } });
    await pollState();
  });
}

function scheduleNextPoll() {
  if (pollTimerId) {
    clearTimeout(pollTimerId);
    pollTimerId = null;
  }
  if (document.hidden) return;
  const running = Boolean(currentState && currentState.progress && currentState.progress.running);
  pollTimerId = setTimeout(async () => {
    if (!document.hidden && !isPolling) {
      isPolling = true;
      try {
        await pollState();
      } finally {
        isPolling = false;
      }
    }
    scheduleNextPoll();
  }, running ? 1200 : 4000);
}

function startApiPolling() {
  if (pollingStarted || !api()) return;
  pollingStarted = true;
  if (!document.hidden) {
    pollState().finally(() => {
      scheduleNextPoll();
    });
  }
}

document.addEventListener("visibilitychange", () => {
  if (!pollingStarted) return;
  if (document.hidden) {
    if (pollTimerId) {
      clearTimeout(pollTimerId);
      pollTimerId = null;
    }
  } else if (!isPolling) {
    isPolling = true;
    pollState()
      .finally(() => {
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
