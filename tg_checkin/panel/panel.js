"use strict";

const byId = (id) => document.getElementById(id);

const STORAGE_THEME = "tg_checkin_theme";
const STORAGE_TOKEN = "tg_checkin_token";

const stateLabels = {
  queued: "排队中",
  running: "执行中",
  success: "成功",
  failed: "失败",
  uncertain: "待确认",
  unmatched: "已回复",
  skipped: "已跳过",
};

const retryableTimeouts = new Set([
  "命令可能已发送，等待 Telegram 回复超时",
  "答题结果待确认，请在 Telegram 中核对",
]);

let session = null;
let challenge = null;
let authorized = false;
let editingBot = null;
let deleteArmed = false;
let refreshTimer;
let codeRetryAt = 0;
let codeWaitTimer;

let botsCache = [];
let jobsCache = [];
let botFilter = "all";
let botQuery = "";
let jobFilter = "all";
let jobBotFilter = "all";

/* Theme */
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
}

function initTheme() {
  let saved = null;
  try {
    saved = localStorage.getItem(STORAGE_THEME);
  } catch (_) {
    saved = null;
  }
  const preferred = saved || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  applyTheme(preferred);
}

byId("theme-toggle").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  try {
    localStorage.setItem(STORAGE_THEME, next);
  } catch (_) {}
});

initTheme();

/* Token Persistence */
function readSavedToken() {
  try {
    const persistent = localStorage.getItem(STORAGE_TOKEN);
    if (persistent) return { token: persistent, remember: true };
  } catch (_) {}
  try {
    const temporary = sessionStorage.getItem(STORAGE_TOKEN);
    if (temporary) return { token: temporary, remember: false };
  } catch (_) {}
  return null;
}

function saveToken(token, remember) {
  try {
    sessionStorage.setItem(STORAGE_TOKEN, token);
  } catch (_) {}
  try {
    if (remember) localStorage.setItem(STORAGE_TOKEN, token);
    else localStorage.removeItem(STORAGE_TOKEN);
  } catch (_) {}
}

function clearSavedToken() {
  try {
    sessionStorage.removeItem(STORAGE_TOKEN);
    localStorage.removeItem(STORAGE_TOKEN);
  } catch (_) {}
}

/* Utilities */
function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  if (text !== "") node.textContent = text;
  if (className) node.className = className;
  return node;
}

function showToast(text, tone = "info") {
  if (!text) return;
  const container = byId("toast-container");
  const toast = element("div", text, "toast");
  toast.dataset.tone = tone;
  container.append(toast);
  const timeout = tone === "error" ? 5500 : 3600;
  const remove = () => {
    if (!toast.isConnected) return;
    toast.classList.add("closing");
    setTimeout(() => toast.remove(), 220);
  };
  toast.addEventListener("click", remove);
  setTimeout(remove, timeout);
}

function message(id, text = "", error = false, toast = false) {
  const target = byId(id);
  if (target) {
    target.textContent = text;
    target.classList.toggle("error", error);
  }
  if (toast && text) showToast(text, error ? "error" : "success");
}

function localDayString() {
  const now = new Date();
  const year = now.getFullYear();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function formatWeekdays(days) {
  const unique = [...new Set(days || [])].sort((a, b) => a - b);
  if (unique.length === 7) return "每天";
  if (unique.join(",") === "1,2,3,4,5") return "工作日";
  if (unique.join(",") === "6,7") return "周末";
  const names = { 1: "一", 2: "二", 3: "三", 4: "四", 5: "五", 6: "六", 7: "日" };
  return "周" + unique.map((day) => names[day]).filter(Boolean).join("、");
}

function formatRelativeTime(iso) {
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "";
  const diffSec = Math.round((Date.now() - ts) / 1000);
  if (diffSec < 45) return "刚刚";
  if (diffSec < 3600) return Math.floor(diffSec / 60) + " 分钟前";
  if (diffSec < 86400) return Math.floor(diffSec / 3600) + " 小时前";
  return new Date(ts).toLocaleDateString("zh-CN", { month: "2-digit", day: "2-digit" })
    + " " + new Date(ts).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

function formatDuration(startedAt, finishedAt) {
  const start = Date.parse(startedAt);
  const end = Date.parse(finishedAt);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "";
  const ms = end - start;
  if (ms < 1000) return ms + "ms";
  return (ms / 1000).toFixed(ms < 10000 ? 1 : 0) + "s";
}

function splitKeywords(text) {
  return text.split(/[\r\n,，]+/).map((item) => item.trim()).filter(Boolean);
}

function requiresTelegram(button) {
  return button.dataset.telegram === "true" || button.id === "run-all" || button.id === "discover-bots";
}

function codeWaitSeconds() {
  return Math.max(0, Math.ceil((codeRetryAt - Date.now()) / 1000));
}

function showCodeWait(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return;
  codeRetryAt = Math.max(codeRetryAt, Date.now() + seconds * 1000);
  clearTimeout(codeWaitTimer);
  function tick() {
    const remaining = codeWaitSeconds();
    const button = byId("send-code");
    button.disabled = remaining > 0;
    button.textContent = remaining ? remaining + " 秒后可重新发送" : "发送验证码";
    if (remaining) codeWaitTimer = setTimeout(tick, 1000);
  }
  tick();
}

/* Network */
async function request(path, data, method = data ? "POST" : "GET") {
  const current = session;
  const headers = {};
  if (current) headers.Authorization = "Bearer " + current.token;
  if (data) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method,
    headers,
    body: data ? JSON.stringify(data) : undefined,
    signal: current?.abort.signal,
    cache: "no-store",
  });
  const result = await response.json().catch(() => ({}));
  if (current?.abort.signal.aborted) throw new DOMException("", "AbortError");
  if (!response.ok) {
    const detail = response.status === 401 ? "访问令牌无效，请检查后重新连接。" : result.detail;
    const error = new Error(typeof detail === "string" ? detail : "服务请求失败（" + response.status + "）。");
    error.status = response.status;
    if (response.status === 429) error.retryAfter = Number(result.retry_after || response.headers.get("Retry-After"));
    throw error;
  }
  return result;
}

async function action(button, feedback, work) {
  if (!button || button.disabled) return;
  button.disabled = true;
  if (feedback) message(feedback);
  try {
    await work();
  } catch (error) {
    if (button.id === "send-code") showCodeWait(error.retryAfter);
    if (error.name !== "AbortError") {
      const text = error.message || "连接失败，请重试。";
      if (feedback) message(feedback, text, true);
      showToast(text, "error");
    }
  } finally {
    button.disabled = (requiresTelegram(button) && !authorized)
      || (button.id === "send-code" && codeWaitSeconds() > 0)
      || button.dataset.botDisabled === "true";
  }
}

function handleForm(id, feedback, work) {
  const form = byId(id);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const submitter = event.submitter || form.querySelector('button[type="submit"], button:not([type])');
    action(submitter, feedback, work);
  });
}

/* Session & Avatars */
function clearSession() {
  if (!session) return;
  session.abort.abort();
  for (const url of session.avatarURLs) URL.revokeObjectURL(url);
  session = null;
}

function avatarURL(current, path, key) {
  if (current.avatarRequests.has(key)) return current.avatarRequests.get(key);
  const pending = (async () => {
    const response = await fetch(path, {
      headers: { Authorization: "Bearer " + current.token, Accept: "image/jpeg" },
      signal: current.abort.signal,
      mode: "same-origin",
      redirect: "error",
      cache: "no-store",
    });
    if (response.status === 404) return null;
    if (!response.ok) throw new Error("读取 Bot 头像失败");
    const photo = await response.blob();
    if (current.abort.signal.aborted || photo.type !== "image/jpeg" || !photo.size || photo.size > 1048576) return null;
    const url = URL.createObjectURL(photo);
    current.avatarURLs.add(url);
    return url;
  })().catch(() => {
    current.avatarRequests.delete(key);
    return null;
  });
  current.avatarRequests.set(key, pending);
  return pending;
}

const visibleAvatars = new WeakMap();
const avatarObserver = new IntersectionObserver((entries) => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    const load = visibleAvatars.get(entry.target);
    avatarObserver.unobserve(entry.target);
    visibleAvatars.delete(entry.target);
    if (entry.target.isConnected) load?.();
  }
}, { rootMargin: "120px" });

function botAvatar(path, key = path, small = false) {
  const avatar = element("span", "", small ? "bot-avatar small" : "bot-avatar");
  avatar.setAttribute("aria-hidden", "true");
  const current = session;
  if (path && current && authorized) {
    visibleAvatars.set(avatar, async () => {
      const url = await avatarURL(current, path, key);
      if (!url || current !== session || !avatar.isConnected) return;
      const image = document.createElement("img");
      image.alt = "";
      image.decoding = "async";
      image.addEventListener("error", () => image.remove(), { once: true });
      image.src = url;
      avatar.append(image);
    });
    avatarObserver.observe(avatar);
  }
  return avatar;
}

function replaceAvatarList(list, rows) {
  for (const avatar of list.querySelectorAll(".bot-avatar")) {
    avatarObserver.unobserve(avatar);
    visibleAvatars.delete(avatar);
  }
  list.replaceChildren(...rows);
}

/* Telegram Auth State */
function updateLoginSteps(step) {
  const container = byId("login-steps");
  const show = !authorized && step !== "checking";
  container.hidden = !show;
  if (!show) return;
  const order = { "": 0, phone: 0, code_required: 1, password_required: 2 };
  const current = order[step] ?? 0;
  const keys = ["phone", "code", "password"];
  container.querySelectorAll(".step-pill").forEach((pill, index) => {
    pill.classList.toggle("done", index < current);
    pill.classList.toggle("active", index === current);
    pill.dataset.step = keys[index];
  });
}

function setLoginState(step, account = null) {
  authorized = step === "authorized";
  byId("phone-form").hidden = authorized || step === "checking";
  byId("code-form").hidden = step !== "code_required";
  byId("password-form").hidden = step !== "password_required";
  updateLoginSteps(step);

  const name = account?.username ? "@" + account.username : account?.first_name || "";
  const statusText = authorized ? "已连接账号 " + name
    : step === "checking" ? "正在查询 Telegram 授权状态…" : "尚未授权 Telegram 账号，请按步骤登录";
  byId("telegram-status").textContent = statusText;

  const badge = byId("telegram-badge");
  badge.textContent = authorized ? "已连接" : step === "checking" ? "检测中" : "待授权";
  badge.dataset.state = authorized ? "success" : step === "checking" ? "queued" : "uncertain";

  const pill = byId("header-tg-pill");
  pill.dataset.state = authorized ? "online" : step === "checking" ? "checking" : "offline";
  byId("header-tg-text").textContent = authorized ? (name || "Telegram 已连接")
    : step === "checking" ? "检测中…" : "Telegram 待授权";

  byId("run-all").disabled = !authorized;
  byId("discover-bots").disabled = !authorized;
}

function finishLogin(result) {
  challenge = result.challenge ?? null;
  setLoginState(result.state, result.account);
  if (result.state === "authorized") {
    byId("phone-form").reset();
    byId("code-form").reset();
    byId("password-form").reset();
    message("telegram-message", "Telegram 登录成功。", false, true);
  } else if (result.state === "code_required") {
    showCodeWait(result.retry_after);
    message("telegram-message", result.code_hint || "请在 Telegram 官方客户端查看登录验证码。");
    byId("code").focus();
  } else if (result.state === "password_required") {
    message("telegram-message", "此账号开启了两步验证，请输入密码。");
    byId("password").focus();
  }
}

/* Connect / Disconnect */
async function connectWithToken(token, remember, silent = false) {
  clearSession();
  session = {
    token,
    abort: new AbortController(),
    avatarRequests: new Map(),
    avatarURLs: new Set(),
  };
  const bots = await request("/api/v1/bots");
  saveToken(token, remember);
  botsCache = bots;
  byId("access-form").reset();
  byId("access").hidden = true;
  byId("workspace").hidden = false;
  byId("header-tg-pill").hidden = false;
  byId("disconnect").hidden = false;

  setLoginState("checking");
  syncJobBotOptions();
  renderAll();

  refreshJobs().catch(reportJobError);
  loadWecomChannel().catch((error) => {
    if (error.name !== "AbortError") message("wecom-message", error.message, true);
  });

  try {
    const result = await request("/api/v1/telegram/status");
    setLoginState(result.authorized ? "authorized" : "", result.account);
    renderAll();
  } catch (error) {
    if (error.name !== "AbortError") {
      setLoginState("");
      byId("header-tg-pill").dataset.state = "error";
      message("telegram-message", error.message, true);
    }
  }
  if (!silent) showToast("已连接到 Harvest TG 签到服务", "success");
}

byId("toggle-token").addEventListener("click", () => {
  const input = byId("token");
  input.type = input.type === "password" ? "text" : "password";
});

handleForm("access-form", "access-message", async () => {
  const token = byId("token").value.trim();
  const remember = byId("remember-token").checked;
  await connectWithToken(token, remember, false);
});

byId("header-tg-pill").addEventListener("click", () => {
  byId("account-card").scrollIntoView({ behavior: "smooth", block: "center" });
});

byId("disconnect").addEventListener("click", () => {
  clearSession();
  clearSavedToken();
  challenge = null;
  botsCache = [];
  jobsCache = [];
  clearTimeout(refreshTimer);
  setLoginState("");
  byId("workspace").hidden = true;
  byId("access").hidden = false;
  byId("header-tg-pill").hidden = true;
  byId("disconnect").hidden = true;
  replaceAvatarList(byId("bots"), []);
  replaceAvatarList(byId("jobs"), []);
  closeEditor();
  closeDiscovery();
  for (const id of ["phone-form", "code-form", "password-form"]) byId(id).reset();
  for (const id of ["access-message", "telegram-message", "bot-message", "job-message", "wecom-message"]) message(id);
  byId("wecom-channel").textContent = "正在读取通知渠道…";
  byId("token").focus();
  showToast("已退出控制台并清除本地会话", "info");
});

handleForm("phone-form", "telegram-message", async () => {
  finishLogin(await request("/api/v1/telegram/login/start", { phone: byId("phone").value.trim() }));
  if (authorized) await refreshBots();
});
handleForm("code-form", "telegram-message", async () => {
  const code = byId("code").value.trim();
  byId("code-form").reset();
  finishLogin(await request("/api/v1/telegram/login/code", { challenge, code }));
  if (authorized) await refreshBots();
});
handleForm("password-form", "telegram-message", async () => {
  const password = byId("password").value;
  byId("password-form").reset();
  finishLogin(await request("/api/v1/telegram/login/password", { challenge, password }));
  if (authorized) await refreshBots();
});

/* Rendering Helpers */
function botIdentity(bot, tag = "div") {
  const info = element(tag, "", "bot-identity");
  const username = "@" + bot.username;
  const title = element("strong", bot.name || username);
  title.title = bot.name || username;
  info.append(title);
  if (bot.name) {
    const sub = element("span", username, "meta");
    sub.title = username;
    info.append(sub);
  }
  return info;
}

function stateBadge(label, state) {
  const badge = element("span", label, "state-badge");
  badge.dataset.state = state;
  return badge;
}

function latestTodayJobMap() {
  const today = localDayString();
  const map = new Map();
  for (const job of jobsCache) {
    if (!job.bot_id) continue;
    const jobDay = job.outcome_day || job.day;
    if (jobDay !== today) continue;
    if (!map.has(job.bot_id)) map.set(job.bot_id, job);
  }
  return map;
}

function botByIdMap() {
  const map = new Map();
  for (const bot of botsCache) map.set(bot.id, bot);
  return map;
}

/* KPI Dashboard */
function renderKPIs() {
  const totalBots = botsCache.length;
  const enabledBots = botsCache.filter((bot) => bot.enabled);
  const scheduledBots = enabledBots.filter((bot) => Boolean(bot.schedule));
  const todayMap = latestTodayJobMap();

  let todaySuccess = 0;
  let todayAttention = 0;
  for (const bot of enabledBots) {
    const job = todayMap.get(bot.id);
    if (!job) continue;
    if (job.state === "success") todaySuccess += 1;
    else if (job.state === "uncertain" || job.state === "failed") todayAttention += 1;
  }
  const activeJobs = jobsCache.filter((job) => job.state === "queued" || job.state === "running").length;

  byId("kpi-bots").textContent = `${enabledBots.length} / ${totalBots}`;
  byId("kpi-bots-sub").textContent = totalBots === enabledBots.length
    ? "全部 Bot 已启用" : `${totalBots - enabledBots.length} 个已停用`;

  byId("kpi-today").textContent = `${todaySuccess} / ${enabledBots.length}`;
  const pct = enabledBots.length ? Math.round((todaySuccess / enabledBots.length) * 100) : 0;
  byId("kpi-today-bar").style.width = `${pct}%`;

  byId("kpi-attention").textContent = String(todayAttention);
  byId("kpi-attention-sub").textContent = todayAttention > 0 ? "点击快速定位异常记录 ›" : "今日执行全部正常";
  byId("kpi-attention-card").classList.toggle("has-alert", todayAttention > 0);

  byId("kpi-schedule").textContent = activeJobs > 0 ? `${activeJobs} 运行中` : `${scheduledBots.length} 个定时`;
  byId("kpi-schedule-sub").textContent = activeJobs > 0
    ? `定时计划 ${scheduledBots.length} 个 · 自动轮询中` : "每日自动触发一次";
}

function jumpToAttention() {
  const hasUncertain = jobsCache.some((job) => job.state === "uncertain");
  setJobFilter(hasUncertain ? "uncertain" : "failed");
  byId("history-card").scrollIntoView({ behavior: "smooth", block: "start" });
}
byId("kpi-attention-card").addEventListener("click", jumpToAttention);
byId("kpi-attention-card").addEventListener("keydown", (event) => {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    jumpToAttention();
  }
});

/* Bots Rendering & Filtering */
function syncJobBotOptions() {
  const select = byId("job-bot-filter");
  const current = select.value || "all";
  const options = [element("option", "全部 Bot")];
  options[0].value = "all";
  for (const bot of botsCache) {
    const opt = element("option", bot.name ? `${bot.name} (@${bot.username})` : "@" + bot.username);
    opt.value = String(bot.id);
    options.push(opt);
  }
  select.replaceChildren(...options);
  select.value = options.some((opt) => opt.value === current) ? current : "all";
  jobBotFilter = select.value;
}

function renderBots() {
  const todayMap = latestTodayJobMap();
  const query = botQuery.trim().toLowerCase();
  const filtered = botsCache.filter((bot) => {
    const todayJob = todayMap.get(bot.id);
    if (botFilter === "enabled" && !bot.enabled) return false;
    if (botFilter === "disabled" && bot.enabled) return false;
    if (botFilter === "pending" && (!bot.enabled || todayJob?.state === "success")) return false;
    if (!query) return true;
    return bot.username.toLowerCase().includes(query)
      || (bot.name || "").toLowerCase().includes(query)
      || (bot.commands || []).some((cmd) => cmd.toLowerCase().includes(query));
  });

  byId("bot-count").textContent = filtered.length === botsCache.length
    ? String(botsCache.length) : `${filtered.length} / ${botsCache.length}`;

  const rows = filtered.map((bot) => {
    const row = element("li", "", bot.enabled ? "bot-card" : "bot-card is-disabled");
    const top = element("div", "", "bot-card-header");
    const avatarPath = "/api/v1/bots/" + bot.id + "/avatar";
    top.append(
      botAvatar(avatarPath, avatarPath + ":" + bot.username),
      botIdentity(bot),
      stateBadge(bot.enabled ? "已启用" : "已停用", bot.enabled ? "success" : "skipped"),
    );

    const metaBox = element("div", "", "bot-meta-box");

    const row1 = element("div", "", "bot-meta-row");
    const scheduleLabel = bot.schedule
      ? `${formatWeekdays(bot.weekdays)} ${bot.schedule}`
      : "仅手动签到";
    row1.append(element("span", scheduleLabel));

    const todayJob = todayMap.get(bot.id);
    const todayNode = element("span", "", "bot-today");
    if (todayJob) {
      const label = stateLabels[todayJob.state] || todayJob.state;
      todayNode.dataset.state = todayJob.state;
      todayNode.textContent = todayJob.state === "success" ? "今日已签" : `今日${label}`;
    } else {
      todayNode.textContent = bot.enabled ? "今日未签" : "暂未启用";
    }
    row1.append(todayNode);
    metaBox.append(row1);

    const chips = element("div", "", "bot-chips");
    const cmds = bot.commands || [];
    for (const cmd of cmds.slice(0, 2)) chips.append(element("span", cmd, "cmd-chip"));
    if (cmds.length > 2) chips.append(element("span", `+${cmds.length - 2}`, "cmd-chip"));
    if (bot.press_panel) chips.append(element("span", "自动点签/答题", "cmd-chip quiz-chip"));
    metaBox.append(chips);

    const buttons = element("div", "", "bot-actions");
    const edit = element("button", "编辑", "secondary");
    edit.type = "button";
    edit.addEventListener("click", () => openEditor(bot));

    const run = element("button", "立即签到", "primary");
    run.type = "button";
    run.dataset.telegram = "true";
    run.dataset.botDisabled = bot.enabled ? "false" : "true";
    run.disabled = !authorized || !bot.enabled;
    run.addEventListener("click", () => action(run, "bot-message", async () => {
      const result = await request("/api/v1/bots/" + bot.id + "/run", {});
      message("bot-message", `已提交 @${bot.username} 签到任务 #${result.job_id}。`, false, true);
      await refreshJobs();
    }));

    buttons.append(edit, run);
    row.append(top, metaBox, buttons);
    return row;
  });

  const emptyText = botsCache.length
    ? "没有匹配当前筛选条件的 Bot。"
    : "暂无 Bot，可点击上方「自动识别 Bot」或「添加 Bot」。";
  replaceAvatarList(byId("bots"), rows.length ? rows : [element("li", emptyText, "empty-card")]);
}

function renderAll() {
  renderKPIs();
  renderBots();
  renderJobs();
}

async function refreshBots() {
  botsCache = await request("/api/v1/bots");
  syncJobBotOptions();
  renderAll();
}

byId("bot-search").addEventListener("input", (event) => {
  botQuery = event.target.value;
  renderBots();
});

byId("bot-filters").addEventListener("click", (event) => {
  const chip = event.target.closest(".filter-chip");
  if (!chip) return;
  botFilter = chip.dataset.filter;
  byId("bot-filters").querySelectorAll(".filter-chip").forEach((node) => {
    const active = node === chip;
    node.classList.toggle("active", active);
    node.setAttribute("aria-selected", String(active));
  });
  renderBots();
});

/* Modal Helpers */
function syncModalBodyLock() {
  const open = !byId("bot-modal").hidden || !byId("discover-modal").hidden;
  document.body.classList.toggle("modal-open", open);
}

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!byId("bot-modal").hidden) closeEditor();
  if (!byId("discover-modal").hidden) closeDiscovery();
});

byId("bot-modal").addEventListener("click", (event) => {
  if (event.target === byId("bot-modal")) closeEditor();
});
byId("discover-modal").addEventListener("click", (event) => {
  if (event.target === byId("discover-modal")) closeDiscovery();
});

/* Bot Editor Modal */
function resetDeleteState() {
  deleteArmed = false;
  const btn = byId("delete-bot");
  btn.textContent = "删除 Bot";
  btn.className = "danger-ghost";
}

function syncWeekdayPresetHighlight() {
  const checked = Array.from(byId("weekdays").querySelectorAll("input:checked"), (input) => Number(input.value))
    .sort((a, b) => a - b)
    .join(",");
  const active = checked === "1,2,3,4,5,6,7" ? "all"
    : checked === "1,2,3,4,5" ? "workdays"
    : checked === "6,7" ? "weekend" : "";
  for (const btn of byId("weekdays").querySelectorAll("[data-preset]")) {
    btn.classList.toggle("active", btn.dataset.preset === active);
  }
}

function openEditor(bot = null) {
  closeDiscovery();
  editingBot = bot;
  resetDeleteState();
  byId("bot-form").reset();
  byId("editor-title").textContent = bot ? "编辑 Bot 配置" : "添加签到 Bot";
  byId("delete-bot").hidden = !bot;
  byId("advanced-options").open = false;

  if (bot) {
    byId("username").value = bot.username;
    byId("bot-name").value = bot.name || "";
    byId("commands").value = (bot.commands || ["/checkin"]).join("\n");
    byId("schedule").value = bot.schedule || "";
    byId("enabled").checked = Boolean(bot.enabled);
    for (const day of byId("weekdays").querySelectorAll("input")) {
      day.checked = (bot.weekdays || []).includes(Number(day.value));
    }
    byId("press-panel").checked = bot.press_panel !== false;
    byId("panel-keywords").value = (bot.panel_keywords || ["签到"]).join(", ");
    byId("success-keywords").value = (bot.success_keywords || []).join(", ");
    byId("failure-keywords").value = (bot.failure_keywords || []).join(", ");
    byId("timeout-seconds").value = bot.timeout_seconds ?? 30;
    byId("retry-count").value = bot.retry_count ?? 1;
  } else {
    byId("commands").value = "/checkin";
    byId("enabled").checked = true;
    byId("press-panel").checked = true;
    byId("panel-keywords").value = "签到";
    byId("timeout-seconds").value = 30;
    byId("retry-count").value = 1;
    for (const day of byId("weekdays").querySelectorAll("input")) day.checked = true;
  }

  syncWeekdayPresetHighlight();
  byId("bot-modal").hidden = false;
  syncModalBodyLock();
  byId("username").focus();
}

function closeEditor() {
  byId("bot-modal").hidden = true;
  byId("bot-form").reset();
  editingBot = null;
  resetDeleteState();
  syncModalBodyLock();
}

byId("add-bot").addEventListener("click", () => openEditor());
byId("cancel-edit").addEventListener("click", closeEditor);
byId("close-bot-modal").addEventListener("click", closeEditor);

byId("weekdays").addEventListener("click", (event) => {
  const preset = event.target.closest("[data-preset]");
  if (!preset) return;
  const mode = preset.dataset.preset;
  const targets = mode === "all" ? [1, 2, 3, 4, 5, 6, 7]
    : mode === "workdays" ? [1, 2, 3, 4, 5] : [6, 7];
  for (const input of byId("weekdays").querySelectorAll("input")) {
    input.checked = targets.includes(Number(input.value));
  }
  syncWeekdayPresetHighlight();
});
byId("weekdays").addEventListener("change", syncWeekdayPresetHighlight);

byId("delete-bot").addEventListener("click", () => {
  if (!editingBot) return;
  const btn = byId("delete-bot");
  if (!deleteArmed) {
    deleteArmed = true;
    btn.textContent = "确认删除？";
    btn.className = "danger-confirm";
    return;
  }
  const target = editingBot;
  action(btn, "bot-message", async () => {
    await request("/api/v1/bots/" + target.id, undefined, "DELETE");
    closeEditor();
    message("bot-message", `已删除 Bot @${target.username}。`, false, true);
    await refreshBots();
  });
});

handleForm("bot-form", "bot-message", async () => {
  const { id, ...previous } = editingBot || {};
  const panelKeywords = splitKeywords(byId("panel-keywords").value);
  const timeout = Number(byId("timeout-seconds").value || 30);
  const retry = Number(byId("retry-count").value || 1);

  const payload = {
    ...previous,
    username: byId("username").value,
    name: byId("bot-name").value.trim(),
    commands: byId("commands").value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean),
    enabled: byId("enabled").checked,
    schedule: byId("schedule").value || null,
    weekdays: Array.from(byId("weekdays").querySelectorAll("input:checked"), (day) => Number(day.value)),
    press_panel: byId("press-panel").checked,
    panel_keywords: panelKeywords.length ? panelKeywords : ["签到"],
    success_keywords: splitKeywords(byId("success-keywords").value),
    failure_keywords: splitKeywords(byId("failure-keywords").value),
    timeout_seconds: Math.min(120, Math.max(5, Number.isFinite(timeout) ? timeout : 30)),
    retry_count: Math.min(3, Math.max(0, Number.isFinite(retry) ? retry : 1)),
  };

  if (!payload.commands.length) throw new Error("至少输入一条签到命令。");
  if (!payload.weekdays.length) {
    if (payload.schedule) throw new Error("请选择至少一个定时星期。");
    payload.weekdays = [1, 2, 3, 4, 5, 6, 7];
  }
  await request(id ? "/api/v1/bots/" + id : "/api/v1/bots", payload, id ? "PUT" : "POST");
  closeEditor();
  message("bot-message", id ? "Bot 配置已更新。" : "新 Bot 已添加。", false, true);
  await refreshBots();
});

/* Discovery Modal */
function updateDiscoveryCount() {
  const inputs = Array.from(byId("discovered-bots").querySelectorAll('input[type="checkbox"]'));
  const checked = inputs.filter((item) => item.checked).length;
  byId("discover-selected-count").textContent = `已选 ${checked} / ${inputs.length} 个`;
  byId("import-bots").textContent = checked ? `添加所选 (${checked})` : "添加所选";
  const visible = inputs.filter((item) => !item.closest(".discovery-option").hidden);
  const allVisibleChecked = visible.length > 0 && visible.every((item) => item.checked);
  byId("discover-select-all").textContent = allVisibleChecked ? "取消全选" : "全选";
}

function closeDiscovery() {
  byId("discover-modal").hidden = true;
  byId("discover-search").value = "";
  replaceAvatarList(byId("discovered-bots"), [element("legend", "Telegram 会话（含归档）", "sr-only")]);
  updateDiscoveryCount();
  syncModalBodyLock();
}

byId("close-discovery").addEventListener("click", closeDiscovery);
byId("close-discover-modal").addEventListener("click", closeDiscovery);

byId("discover-search").addEventListener("input", (event) => {
  const query = event.target.value.trim().toLowerCase();
  for (const label of byId("discovered-bots").querySelectorAll(".discovery-option")) {
    const text = (label.dataset.search || "").toLowerCase();
    label.hidden = Boolean(query) && !text.includes(query);
  }
  updateDiscoveryCount();
});

byId("discover-select-all").addEventListener("click", () => {
  const visibleInputs = Array.from(byId("discovered-bots").querySelectorAll(".discovery-option"))
    .filter((label) => !label.hidden)
    .map((label) => label.querySelector('input[type="checkbox"]'));
  const shouldCheck = !visibleInputs.every((input) => input.checked);
  for (const input of visibleInputs) input.checked = shouldCheck;
  updateDiscoveryCount();
});

byId("discovered-bots").addEventListener("change", updateDiscoveryCount);

byId("discover-bots").addEventListener("click", () => action(byId("discover-bots"), "bot-message", async () => {
  closeEditor();
  closeDiscovery();
  message("bot-message", "正在读取 Telegram 会话及归档…");
  const [discovered, configured] = await Promise.all([
    request("/api/v1/telegram/bots"),
    request("/api/v1/bots"),
  ]);
  botsCache = configured;
  const excluded = new Set(configured.map((bot) => bot.username.toLowerCase()));
  const options = [];
  for (const bot of discovered) {
    const username = bot.username.toLowerCase();
    if (excluded.has(username)) continue;
    excluded.add(username);
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = username;
    checkbox.dataset.name = [...(bot.name || "")].slice(0, 100).join("");
    const option = element("label", "", "discovery-option");
    option.dataset.search = `${bot.name || ""} ${username}`;
    const avatarPath = /^\/api\/v1\/telegram\/bots\/[0-9]+\/avatar\/-?[0-9]+$/.test(bot.avatar_path)
      ? bot.avatar_path : null;
    option.append(checkbox, botAvatar(avatarPath), botIdentity({ ...bot, username }, "span"));
    options.push(option);
  }
  if (options.length) {
    replaceAvatarList(byId("discovered-bots"), [element("legend", "Telegram 会话（含归档）", "sr-only"), ...options]);
    byId("discover-subtitle").textContent = `已识别 ${options.length} 个尚未添加的 Bot`;
    byId("discover-modal").hidden = false;
    syncModalBodyLock();
    updateDiscoveryCount();
    message("bot-message");
  } else {
    message("bot-message", "当前会话中没有可新增的 Bot，可先在 Telegram 打开目标 Bot 会话。", false, true);
  }
}));

handleForm("discover-form", "bot-message", async () => {
  const selected = Array.from(byId("discovered-bots").querySelectorAll("input:checked"), (item) => ({
    username: item.value,
    name: item.dataset.name,
  }));
  if (!selected.length) throw new Error("请选择至少一个 Bot。");
  const result = await request("/api/v1/bots/import", selected);
  closeDiscovery();
  const summary = "已添加 " + result.imported + " 个 Bot"
    + (result.skipped ? "，跳过 " + result.skipped + " 个已存在 Bot。" : "。");
  message("bot-message", summary, false, true);
  await refreshBots();
});

/* Run All */
byId("run-all").addEventListener("click", () => action(byId("run-all"), "bot-message", async () => {
  const result = await request("/api/v1/bots/run-all", {});
  const pending = result.pending_confirmation.length;
  const text = "已提交 " + result.jobs.length + " 项签到" + (pending ? "，" + pending + " 项需手动确认。" : "。");
  message("bot-message", text, false, true);
  await refreshJobs();
}));

/* Job History Rendering & Filtering */
function setJobFilter(next) {
  jobFilter = next;
  byId("job-filters").querySelectorAll(".filter-chip").forEach((node) => {
    const active = node.dataset.filter === next;
    node.classList.toggle("active", active);
    node.setAttribute("aria-selected", String(active));
  });
  renderJobs();
}

byId("job-filters").addEventListener("click", (event) => {
  const chip = event.target.closest(".filter-chip");
  if (!chip) return;
  setJobFilter(chip.dataset.filter);
});

byId("job-bot-filter").addEventListener("change", (event) => {
  jobBotFilter = event.target.value;
  renderJobs();
});

function reportJobError(error) {
  if (error.name !== "AbortError") message("job-message", error.message, true);
}

function renderJobs() {
  const botMap = botByIdMap();
  const filtered = jobsCache.filter((job) => {
    if (jobBotFilter !== "all" && String(job.bot_id) !== jobBotFilter) return false;
    if (jobFilter === "all") return true;
    if (jobFilter === "active") return job.state === "queued" || job.state === "running";
    return job.state === jobFilter;
  });

  const rows = filtered.map((job) => {
    const row = element("li", "", "job-card");
    row.dataset.state = job.state;

    const bot = job.bot_id ? botMap.get(job.bot_id) : null;
    const head = element("div", "", "job-head");
    const left = element("div", "", "job-bot");
    const avatarPath = bot ? `/api/v1/bots/${bot.id}/avatar` : null;
    left.append(botAvatar(avatarPath, avatarPath ? `${avatarPath}:${bot.username}` : null, true));

    const titleWrap = element("div", "", "job-title-wrap");
    titleWrap.append(
      element("strong", bot?.name || "@" + job.username),
      element("span", `#${job.id} · @${job.username}`, "job-id-meta"),
    );
    left.append(titleWrap);
    head.append(left, stateBadge(stateLabels[job.state] || job.state, job.state));
    row.append(head);

    const tags = element("div", "", "job-tags");
    const fullTime = new Date(job.created_at).toLocaleString("zh-CN");
    const timePill = element("span", formatRelativeTime(job.created_at) || fullTime, "meta-pill");
    timePill.title = fullTime;
    tags.append(timePill, element("span", job.trigger === "manual" ? "手动" : "定时", "meta-pill"));

    const duration = formatDuration(job.started_at, job.finished_at);
    if (duration) tags.append(element("span", "耗时 " + duration, "meta-pill"));

    const notificationLabels = {
      pending: "企微发送中",
      sent: "企微已转发",
      failed: "企微转发失败",
      not_configured: "企微未配置",
    };
    const notifStatus = job.result?.notification_status || job.result?.notification;
    if (notificationLabels[notifStatus]) {
      const detail = job.result.notification_detail;
      const notifPill = element(
        "span",
        [notificationLabels[notifStatus], detail].filter(Boolean).join(" · "),
        "meta-pill",
      );
      notifPill.dataset.tone = notifStatus;
      tags.append(notifPill);
    }
    row.append(tags);

    if (job.result?.message) {
      row.append(element("p", job.result.message, "job-notice"));
    }

    const replies = job.result?.replies || [];
    if (replies.length) {
      const details = element("details", "", "reply-thread");
      details.append(element("summary", `查看 Bot 回复 (${replies.length})`));
      const steps = element("div", "", "reply-steps");
      for (const reply of replies) {
        const step = element("div", "", "reply-step");
        const cmdRow = element("div", "", "reply-cmd-row");
        const cmdWrap = element("div", "", "reply-cmd-wrap");
        cmdWrap.append(
          element("span", "命令", "reply-cmd-tag"),
          element("span", reply.command || "", "reply-cmd"),
        );
        cmdRow.append(cmdWrap);
        if (reply.state) {
          cmdRow.append(stateBadge(stateLabels[reply.state] || reply.state, reply.state));
        }
        step.append(cmdRow, element("pre", reply.response || "（无文本回复）", "reply-bubble"));
        steps.append(step);
      }
      details.append(steps);
      row.append(details);
    }

    if ((job.state === "uncertain" || job.state === "failed") && bot && bot.enabled) {
      const needsForce = job.state === "uncertain" && !retryableTimeouts.has(job.result?.message);
      const retryRow = element("div", "", "job-retry-row");
      const retry = element("button", needsForce ? "强制重签" : "重新签到", "secondary compact");
      retry.type = "button";
      retry.dataset.telegram = "true";
      retry.disabled = !authorized;
      retry.addEventListener("click", () => action(retry, "job-message", async () => {
        const path = `/api/v1/bots/${bot.id}/run` + (needsForce ? "?allow_uncertain=true" : "");
        const res = await request(path, {});
        message("job-message", `已重新提交 @${bot.username} 签到 #${res.job_id}。`, false, true);
        await refreshJobs();
      }));
      retryRow.append(retry);
      row.append(retryRow);
    }
    return row;
  });

  const emptyText = jobsCache.length ? "当前筛选条件下暂无执行记录。" : "暂无执行记录。";
  replaceAvatarList(byId("jobs"), rows.length ? rows : [element("li", emptyText, "empty-card")]);
}

async function refreshJobs() {
  clearTimeout(refreshTimer);
  jobsCache = await request("/api/v1/jobs?limit=50");
  renderAll();
  const hasLive = jobsCache.some((job) => job.state === "queued" || job.state === "running"
    || (job.result?.notification_status === "pending" && Date.now() - Date.parse(job.finished_at) < 60000));
  byId("jobs-live").hidden = !hasLive;
  if (hasLive) {
    refreshTimer = setTimeout(() => refreshJobs().catch(reportJobError), 3500);
  }
}

/* WeCom */
async function loadWecomChannel() {
  const result = await request("/api/v1/notifications/wecom");
  const labels = {
    harvest: "已接入 Harvest 企业微信转发通道",
    webhook: "已接入企业微信群机器人 Webhook",
  };
  byId("wecom-channel").textContent = labels[result.channel] || "未配置企业微信通知渠道，请在部署 .env 中设置";
  const badge = byId("wecom-badge");
  badge.textContent = result.channel ? "已就绪" : "未配置";
  badge.dataset.state = result.channel ? "success" : "skipped";
  byId("wecom-test").disabled = !result.channel;
}

byId("wecom-test").addEventListener("click", () => action(byId("wecom-test"), "wecom-message", async () => {
  await request("/api/v1/notifications/wecom/test", {});
  message("wecom-message", "企业微信测试通知已发送。", false, true);
}));

byId("reload").addEventListener("click", () => action(byId("reload"), "job-message", async () => {
  await refreshJobs();
  showToast("执行记录已刷新", "info");
}));

/* Version & Auto-Restore */
request("/version").then((info) => {
  byId("version").textContent = "v" + info.version + " · " + (info.revision?.slice(0, 8) || "local");
}).catch(() => {
  byId("version").textContent = "版本读取失败";
});

const savedAuth = readSavedToken();
if (savedAuth) {
  byId("remember-token").checked = savedAuth.remember;
  connectWithToken(savedAuth.token, savedAuth.remember, true).catch((error) => {
    clearSession();
    if (error.status === 401) {
      clearSavedToken();
      message("access-message", "本地保存的访问令牌已失效，请重新输入。", true);
    }
  });
}
