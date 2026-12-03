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

function showToast(msg) {
  const box = document.getElementById("toastContainer");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 3200);
}

function escapeHtml(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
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

  const sig = JSON.stringify({ snap, st, acc });
  if (sig === lastDashboardSig) return;
  lastDashboardSig = sig;

  document.getElementById("sidebarAccName").textContent = (snap && snap.account_name) || acc.name || "未命名";
  document.getElementById("sidebarAccEmail").textContent = acc.email || acc.id || "";
  document.getElementById("sidebarAvatar").textContent = ((acc.name || acc.email || "R")[0] || "R").toUpperCase();

  document.getElementById("heroPoints").textContent = snap ? snap.total_points.toLocaleString() : (st.points || "--");
  document.getElementById("heroSnapshotTime").textContent = snap ? `核验于 ${snap.timestamp}` : "尚未实时检测";
  document.getElementById("heroStreak").textContent = `${snap ? snap.streak_days : (st.streak || "--")} 天`;
  document.getElementById("heroTodayGain").textContent = `本次新增: +${st.gained || 0} 积分`;

  const claimable = snap ? snap.claimable_points : 0;
  document.getElementById("heroClaimable").textContent = claimable;
  const qClaimBtn = document.getElementById("btnQuickClaim");
  qClaimBtn.classList.toggle("hidden", claimable <= 0);

  const overallEl = document.getElementById("heroOverall");
  const missingEl = document.getElementById("heroMissingSummary");
  if (!snap) {
    overallEl.textContent = "待检测";
    overallEl.style.color = "var(--text-secondary)";
    missingEl.textContent = "点击右上角“实时检测状态”读取真实进度";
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
      return `
        <div class="module-card">
          <div class="module-top">
            <div>
              <div class="module-title">${escapeHtml(c.title)}</div>
              <div class="module-sub">${escapeHtml(c.sub)}</div>
            </div>
            ${ringSvg(c.pct, ringColor)}
          </div>
          <div class="module-bottom">
            <span class="badge ${badgeCls}">${badgeTxt}</span>
            <button class="btn btn-sm btn-secondary" onclick="runSingleModule('${c.key}')">单独执行</button>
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
      el.innerHTML = `<div class="task-row"><div class="task-row-meta">${emptyText}</div></div>`;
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
            <div>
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
  const sig = JSON.stringify({ accounts, activeId });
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
      const doneBadge = st.completed
        ? `<span class="badge badge-done">今日已完成</span>`
        : `<span class="badge badge-pending">今日待完成</span>`;
      const oauthBadge = a.oauth_ready
        ? `<span class="badge badge-done">移动OAuth已授权</span>`
        : `<span class="badge badge-off">首次待授权</span>`;
      const loginBadge = a.logging_in
        ? `<span class="badge badge-pending">正在 Edge 中登录（切换完成后请手动关闭浏览器）</span>`
        : "";
      const detectedText = a.detected_name ? ` · 真实登录名: ${escapeHtml(a.detected_name)}` : "";
      return `
        <div class="account-card ${isAct ? "active" : ""}">
          <div>
            <div class="task-row-title">${escapeHtml(a.name)} · ${escapeHtml(a.email || "未填邮箱")}</div>
            <div class="task-row-meta">
              积分: ${st.points || 0} · 连胜: ${st.streak || 0} 天${detectedText} · 配置目录: ${escapeHtml(a.profile_dir)}
            </div>
            <div class="btn-group" style="margin-top:6px;">${doneBadge}${oauthBadge}${loginBadge}</div>
          </div>
          <div class="btn-group">
            <label class="check-item" title="参与每日定时自动执行">
              <input type="checkbox" ${a.enabled !== false ? "checked" : ""} onchange="toggleAccountEnabled('${escapeHtml(a.id)}', this.checked)" />
              <span>定时启用</span>
            </label>
            <button class="btn btn-sm btn-secondary" onclick="switchAccount('${escapeHtml(a.id)}')">${isAct ? "当前视图" : "切换"}</button>
            <button class="btn btn-sm btn-secondary" onclick="openEditAccountModal('${escapeHtml(a.id)}')">编辑</button>
            <button class="btn btn-sm btn-primary" onclick="loginAccount('${escapeHtml(a.id)}')">打开Edge登录</button>
            <button class="btn btn-sm btn-ghost" onclick="deleteAccount('${escapeHtml(a.id)}')">移除</button>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderSettings(state) {
  const cfg = state.config;
  const s = cfg.schedule || {};
  const t = cfg.tasks || {};
  const b = cfg.browser || {};
  const u = cfg.ui || {};
  const sysInfo = state.system || {};

  // Always keep instant-save switches synced
  document.getElementById("cfgStartup").checked = Boolean(sysInfo.startup_autostart);
  document.getElementById("cfgMinToTray").checked = Boolean(u.minimize_to_tray);
  document.getElementById("winTaskDesc").textContent = sysInfo.win_task_installed
    ? `已安装计划任务 [MicrosoftRewards_DesktopAuto]，每日 ${s.time || "08:30"} 自动检查`
    : "尚未安装系统计划任务，开启后即使关闭软件也能到点后台静默执行";

  if (settingsDirty) return;

  document.getElementById("cfgSchedEnabled").checked = Boolean(s.enabled);
  document.getElementById("cfgSchedTime").value = s.time || "08:30";
  document.getElementById("cfgRetryMin").value = s.retry_interval_min || 60;
  document.getElementById("cfgEdgeMode").value = b.edge_browse_mode || "headless";
  document.getElementById("cfgMinDelay").value = b.min_search_delay || 8;
  document.getElementById("cfgMaxDelay").value = b.max_search_delay || 13;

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
    row.className = `log-line log-${entry.level}`;
    row.innerHTML = `<span class="log-ts">[${escapeHtml(entry.ts)}][${escapeHtml(entry.stage)}]</span>${escapeHtml(entry.message)}`;
    box.appendChild(row);
  }
  if (nearBottom) {
    box.scrollTop = box.scrollHeight;
  }
}

function renderProgress(prog) {
  const running = Boolean(prog && prog.running);
  const chip = document.getElementById("globalStatusChip");
  chip.textContent = running ? prog.detail || "执行中" : "就绪";
  chip.classList.toggle("running", running);

  document.getElementById("btnRunAll").classList.toggle("hidden", running);
  document.getElementById("btnInspect").disabled = running;
  document.getElementById("btnStop").classList.toggle("hidden", !running);

  const banner = document.getElementById("progressBanner");
  banner.classList.toggle("hidden", !running);
  if (running) {
    document.getElementById("progressDetail").textContent = prog.detail || "执行中...";
    document.getElementById("progressPercent").textContent = `${prog.percent || 0}%`;
    document.getElementById("progressFill").style.width = `${prog.percent || 0}%`;
  }
}

async function pollState() {
  const bridge = api();
  if (!bridge) return;
  try {
    const state = await bridge.get_state(lastLogSeq);
    currentState = state;
    const theme = (state.config && state.config.ui && state.config.ui.theme) || "light";
    document.body.setAttribute("data-theme", theme);
    document.getElementById("themeToggleText").textContent = theme === "dark" ? "浅色模式" : "深色模式";
    document.getElementById("themeToggleIcon").textContent = theme === "dark" ? "☀" : "☾";

    renderProgress(state.progress);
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
  const bridge = api();
  if (!bridge) return;
  const res = await bridge.run_module(mod, null);
  if (!res.ok) showToast(res.message || "无法启动模块");
  else showToast("已开始执行所选模块");
}

async function switchAccount(id) {
  const bridge = api();
  if (!bridge) return;
  await bridge.switch_account(id);
  lastAccountsSig = "";
  lastDashboardSig = "";
  lastTasksSig = "";
  await pollState();
}

async function loginAccount(id) {
  const bridge = api();
  if (!bridge) return;
  const res = await bridge.login_account(id);
  if (!res.ok) showToast(res.message || "无法打开登录窗口");
  else showToast(res.message || "Edge 登录窗口已打开，切换完成后请手动关闭");
  lastAccountsSig = "";
  await pollState();
}

async function toggleAccountEnabled(id, enabled) {
  const bridge = api();
  if (bridge) {
    await bridge.toggle_account_enabled(id, enabled);
    lastAccountsSig = "";
  }
}

async function deleteAccount(id) {
  const bridge = api();
  if (!bridge) return;
  const acc = (currentState && currentState.accounts || []).find((a) => a.id === id);
  const label = acc ? `${acc.name} (${acc.email || acc.id})` : id;
  if (!window.confirm(`确定要从列表中移除账号【${label}】吗？（本地浏览器缓存目录不会被误删）`)) {
    return;
  }
  const res = await bridge.delete_account(id);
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
  const bridge = api();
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
  const bridge = api();
  if (!bridge) {
    showToast("正在连接桌面引擎，请稍后重试");
    return false;
  }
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
    const bridge = api();
    if (!bridge) return;
    const res = await bridge.refresh_status(null);
    if (!res.ok) showToast(res.message);
    else showToast("正在启动浏览器实时检测最新状态...");
  });

  document.getElementById("btnRunAll").addEventListener("click", async () => {
    const bridge = api();
    if (!bridge) return;
    const res = await bridge.run_all(null);
    if (!res.ok) showToast(res.message);
    else showToast("已启动全套自动化任务");
  });

  document.getElementById("btnQuickClaim").addEventListener("click", () => runSingleModule("auto_claim"));

  document.getElementById("btnStop").addEventListener("click", async () => {
    const bridge = api();
    if (bridge) await bridge.stop_run();
    showToast("正在请求停止当前任务...");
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
  });

  document.getElementById("cfgMinToTray").addEventListener("change", async (e) => {
    const checked = e.target.checked;
    const res = await api().save_settings({ ui: { minimize_to_tray: checked } });
    if (res && res.ok) {
      showToast(checked ? "已开启：关闭窗口时最小化到托盘" : "已关闭：点击 × 将直接退出程序");
      await pollState();
    }
  });

  document.getElementById("btnSaveSettings").addEventListener("click", async () => {
    const partial = {
      schedule: {
        enabled: document.getElementById("cfgSchedEnabled").checked,
        time: document.getElementById("cfgSchedTime").value || "08:30",
        retry_interval_min: parseInt(document.getElementById("cfgRetryMin").value || "60", 10),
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
        headless_for_tasks: document.getElementById("cfgEdgeMode").value === "headless",
        edge_browse_mode: document.getElementById("cfgEdgeMode").value,
        min_search_delay: parseFloat(document.getElementById("cfgMinDelay").value || "8"),
        max_search_delay: parseFloat(document.getElementById("cfgMaxDelay").value || "13"),
      },
      ui: {
        minimize_to_tray: document.getElementById("cfgMinToTray").checked,
      },
    };
    await api().save_settings(partial);
    settingsDirty = false;
    showToast("计划与任务参数已保存");
    await pollState();
  });

  document.getElementById("btnInstallWinTask").addEventListener("click", async () => {
    const t = document.getElementById("cfgSchedTime").value || "08:30";
    const res = await api().install_win_task(t);
    showToast(res.ok ? "Windows 定时任务安装成功" : "安装失败，请查看日志");
    settingsDirty = false;
    await pollState();
  });

  document.getElementById("btnUninstallWinTask").addEventListener("click", async () => {
    await api().uninstall_win_task();
    showToast("已卸载 Windows 定时任务");
    settingsDirty = false;
    await pollState();
  });

  document.getElementById("cfgStartup").addEventListener("change", async (e) => {
    await api().toggle_startup(e.target.checked);
    settingsDirty = false;
    showToast(e.target.checked ? "已开启开机自启" : "已关闭开机自启");
  });

  document.getElementById("btnCleanCache").addEventListener("click", async () => {
    const res = await api().clean_cache();
    if (!res.ok) showToast(res.message);
    else showToast(`已清理 ${res.profiles} 个配置目录，释放 ${res.freed_mb} MB`);
  });

  document.getElementById("btnOpenLogsDir").addEventListener("click", () => api().open_logs_folder());
  document.getElementById("btnOpenLogsDir2").addEventListener("click", () => api().open_logs_folder());
  document.getElementById("btnClearLogs").addEventListener("click", async () => {
    await api().clear_logs();
    document.getElementById("logConsole").innerHTML = "";
  });

  document.getElementById("themeToggleBtn").addEventListener("click", async () => {
    const cur = document.body.getAttribute("data-theme") || "light";
    const next = cur === "dark" ? "light" : "dark";
    await api().save_settings({ ui: { theme: next } });
    await pollState();
  });
}

let pollingStarted = false;
function scheduleNextPoll() {
  if (pollTimerId) clearTimeout(pollTimerId);
  const running = Boolean(currentState && currentState.progress && currentState.progress.running);
  pollTimerId = setTimeout(async () => {
    if (!isPolling) {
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
  pollState().finally(() => {
    scheduleNextPoll();
  });
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  startApiPolling();
});

window.addEventListener("pywebviewready", startApiPolling);
