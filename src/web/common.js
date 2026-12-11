/* 各页共用的小工具：请求、格式化、状态灯、提示。没有框架，直接改 DOM。 */

const api = async (path, { method = "GET", body } = {}) => {
  const res = await fetch(path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  // 会话过期/没登过：接口只回 401 JSON，页面得自己把人送到登录页，并记住回来时要落到哪
  if (res.status === 401 && location.pathname !== "/login") {
    location.replace(`/login?next=${encodeURIComponent(location.pathname + location.search)}`);
  }
  if (!res.ok) {
    const detail = (data && data.detail) || (typeof data === "string" ? data : "") || `HTTP ${res.status}`;
    const error = new Error(detail);
    error.status = res.status;     // 页面要按状态码分流：409 = 云端没清干净，可以选「强制删除」
    throw error;
  }
  return data;
};

const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));

const fmtBytes = (bytes, digits = null) => {
  const n = Number(bytes) || 0;
  if (n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  let value = n;
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i += 1; }
  // 要精确的地方（逐文件那行）自己给位数：否则 99.7% 会配着「7.5 GB / 7.5 GB」一起印出来，看着像到齐了
  if (digits !== null && i > 0) return `${value.toFixed(digits)} ${units[i]}`;
  return `${value >= 100 || i === 0 ? value.toFixed(0) : value.toFixed(1)} ${units[i]}`;
};

const fmtSpeed = (bytes) => {
  const n = Number(bytes) || 0;
  return n > 0 ? `${fmtBytes(n)}/s` : "—";
};

const pct = (done, total) => (total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0);

/** 画条用的百分比：不四舍五入，99.7% 的条不该看着已经满了。 */
const pctOf = (done, total) => (total > 0 ? Math.min(100, (Number(done) / Number(total)) * 100) : 0);

/**
 * 写给人看的百分比：没到 100% 就绝不写 100%。
 * 以前四舍五入 + 封顶，99.5% 会印成「100%」，人在页面上看到 100% 还在下，会以为卡住了。
 * 数按两位小数印（99.69%），和 AriaNg 显示的那一位不差——它也是 completedLength / totalLength。
 */
const fmtPct = (done, total) => {
  const size = Number(total) || 0;
  const got = Number(done) || 0;
  if (size <= 0) return "—";
  if (got >= size) return "100%";
  const value = (got / size) * 100;
  if (value < 0.01) return got > 0 ? "<0.01%" : "0%";
  // 两位小数，跟 AriaNg 显示的那个数一致（它也是 completedLength / totalLength）
  const shown = Math.min(99.99, Math.round(value * 100) / 100);   // 差一个字节也不写 100.00%
  return `${shown.toFixed(2)}%`;
};

const since = (epochSeconds) => {
  if (!epochSeconds) return "—";
  const diff = Math.max(0, Date.now() / 1000 - Number(epochSeconds));
  if (diff < 60) return `${Math.round(diff)} 秒前`;
  if (diff < 3600) return `${Math.round(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.round(diff / 3600)} 小时前`;
  return `${Math.round(diff / 86400)} 天前`;
};

// 文件级状态的字，必须和任务详情里那排分组按钮（index.html 的 ENTRY_GROUPS）用同一个词：
// 按钮叫「待提交」，行里就不能写「待下载」。重试是「待提交」的一个子状态，写成「待提交·重试」。
const STATUS_TEXT = {
  pending: ["待提交", "b"],
  linking: ["待提交", "b"],   // 取直链/交给 aria2 属于"提交前的准备"，不单列一个状态（细节看悬停）
  queued: ["排队中", "b"],
  downloading: ["下载中", "g"],
  verified: ["已完成", "g"],
  cleaned: ["已完成", "g"],
  retry: ["待提交·重试", "y"],
  failed: ["失败", "r"],
  cancelled: ["已取消", ""],
  paused: ["已暂停", "y"],
  removed: ["aria2 里没了", ""],
  deleted: ["已删", ""],
};

/** 合并了的状态，悬停才说明白它卡在哪个子步骤：字是同一个词，细节不丢。 */
const STATUS_HINT = {
  linking: "正在取直链、交给 aria2（还没进队列）",
  retry: "上一次没成功，等退避到点再重新提交",
  verified: "已经下完并校验过，正在删云端那份副本",
};

const statusPill = (status) => {
  const [text, tone] = STATUS_TEXT[status] || [status || "未知", ""];
  const hint = STATUS_HINT[status];
  return `<span class="pill ${tone}"${hint ? ` title="${esc(hint)}"` : ""}>${esc(text)}</span>`;
};

/** 任务级状态（pipeline._refresh_job 汇总出来的），别和文件级 STATUS_TEXT 混用。 */
const JOB_STATUS_TEXT = {
  pick: ["待选文件", "y"],        // 建好了、还没勾要下什么（job.await_pick）
  pending: ["待调度", "b"],
  queued: ["排队中", "b"],
  linking: ["取链接中", "b"],
  running: ["进行中", "g"],
  failed: ["有失败", "r"],
  paused: ["已暂停", "y"],
  completed: ["已完成", "g"],
  cancelled: ["已取消", ""],
  waiting: ["等待中", "y"],   // 整条任务都在等云盘腾地方：由后端的 waiting.only 决定，见 jobState
};

/** 一个任务只显示一个状态。优先级：已取消/已完成 > 已暂停 > 有失败 > 进行中/待调度。
 *  暂停排在有失败前面，是因为「为什么一点没动」比「有失败条目」更该先说清楚；
 *  失败本身还有两处不会丢：进度条变红、按钮上写着「重试失败 (N)」。 */
const JOB_STOPPED = ["cancelled", "completed"];
/* 「待选文件」单列一个状态：它内部就是 paused=1（调度器靠这个不动手），但对人来说
   「我还没挑文件」和「我按了暂停」是两件事，混成一个「已暂停」会让人找不到下一步。 */
const jobState = (job) => {
  if (job.await_pick && !JOB_STOPPED.includes(job.status)) return "pick";
  if (job.paused && !JOB_STOPPED.includes(job.status)) return "paused";
  // 「等待中」只顶替"本来在跑但一步都动不了"的那几种状态：还有文件在取链/排队/下载时
  // 后端给 waiting.only=false，这里就照原样显示"进行中"。一条任务永远只有一个状态值。
  if (job.waiting?.only && !JOB_STOPPED.includes(job.status) && job.status !== "failed") return "waiting";
  return job.status;
};

const jobStatusPill = (state) => {
  const [text, tone] = JOB_STATUS_TEXT[state] || [state || "未知", ""];
  return `<span class="pill ${tone}">${esc(text)}</span>`;
};

/** 把一次健康检查结果画到 .health 容器上：绿/黄/红 + 文案。 */
const LEVEL_CLASS = { green: "g", yellow: "y", red: "r" };

const paintHealth = (root, result) => {
  if (!root) return;
  const dot = root.querySelector(".dot");
  const msg = root.querySelector(".msg");
  const level = result?.level || "red";
  const tone = LEVEL_CLASS[level] || level;  // 后端给的是 green/yellow/red，样式用的是 .g/.y/.r
  if (dot) dot.className = `dot ${tone}`;
  if (msg) msg.textContent = result?.message || "未测试";
  // 时刻：优先用后端给的（浏览器时钟可能不准），后端没给才用本地时间。
  // 只给绿黄红等于没给状态——用户没法判断这个灯是三分钟前测的、还是昨天测完一直摆着。
  const stamp = root.querySelector(".stamp");
  if (stamp) {
    const at = result?.checked_at || (result?.level ? healthStamp() : "");
    stamp.innerHTML = at ? `测试时间：${clockHtml(at)}` : "";
    stamp.title = at ? `测试时间：${at}` : "";
  }
  root.dataset.level = level;
};

/** 「测试」按下去到结果回来之间的样子：灯先黄、文案写"测试中…"、时刻先清空（免得看着像刚测完）。 */
const healthTesting = (root) => {
  if (!root) return;
  const dot = root.querySelector(".dot");
  const msg = root.querySelector(".msg");
  const stamp = root.querySelector(".stamp");
  if (dot) dot.className = "dot y";
  if (msg) msg.textContent = "测试中…";
  if (stamp) { stamp.textContent = ""; stamp.title = ""; }
};

const toast = (() => {
  let node = null;
  let timer = 0;
  return (message, kind = "") => {
    if (!node) {
      node = document.createElement("div");
      node.className = "toast";
      document.body.appendChild(node);
    }
    node.textContent = message;
    node.className = `toast show ${kind}`;
    clearTimeout(timer);
    timer = setTimeout(() => { node.className = "toast"; }, 3600);
  };
})();

/**
 * 弹一个只有「知道了」的框。
 *
 * 用来讲清楚一件不能装作没发生的事——比如选中的文件超过单任务上限，只排了前 5000 个。
 * 这种情况用 toast 一闪而过是不负责任的：人会以为全下上了。
 * lines 里允许写已经拼好的 HTML（<b> 之类），页面自己负责转义用户数据。
 */
const notify = ({ title = "提示", lines = [], hint = "", ok = "知道了" } = {}) =>
  new Promise((resolve) => {
    let box = document.getElementById("notify-dialog");
    if (!box) {
      box = document.createElement("dialog");
      box.id = "notify-dialog";
      box.className = "confirm-dialog";
      box.innerHTML =
        '<form method="dialog" class="dlg-body">' +
        '<div class="dlg-head"><div><h2 id="notify-title"></h2></div></div>' +
        '<ul class="confirm-list" id="notify-lines"></ul>' +
        '<p class="hint" id="notify-hint"></p>' +
        '<div class="dlg-actions"><button class="btn btn-primary" value="ok" id="notify-ok"></button></div>' +
        "</form>";
      document.body.appendChild(box);
    }
    box.querySelector("#notify-title").textContent = title;
    const list = box.querySelector("#notify-lines");
    list.innerHTML = "";
    lines.forEach((line) => {
      const li = document.createElement("li");
      li.innerHTML = line;
      list.appendChild(li);
    });
    list.hidden = !lines.length;
    const hintNode = box.querySelector("#notify-hint");
    hintNode.textContent = hint;
    hintNode.hidden = !hint;
    box.querySelector("#notify-ok").textContent = ok;
    const done = () => {
      box.removeEventListener("close", done);
      resolve();
    };
    box.addEventListener("close", done);
    if (!box.open) box.showModal();
  });

/** 侧栏高亮：只按路径匹配，避免每页写一遍。 */
const markNav = () => {
  const here = location.pathname.replace(/\/+$/, "") || "/";
  document.querySelectorAll(".nav a").forEach((link) => {
    const target = link.getAttribute("href").replace(/\/+$/, "") || "/";
    link.classList.toggle("on", target === here);
  });
};

/* ---------- 顶栏连通状态 ----------
 * 顶栏只放 OpenList 一个灯，后面跟本次测试的时刻。
 * aria2 的连通性不在这里——它跟着任务走：同一个页面上的任务可能交给不同套件的
 * 不同机器，顶栏一个灯说不清是谁的状态，所以放到任务详情里（index.html 的 aria2Badge）。
 */
const healthStamp = () => {
  const now = new Date();
  const pad = (n) => String(n).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} `
    + `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
};

/** 只留钟点：后端给的是「2026-11-25 23:20:43」，界面上不需要日期，占地方又看不见重点。 */
const healthClock = (at) => String(at || "").replace(/^\d{4}-\d{2}-\d{2}[ T]/, "");

/** 钟点单独套一层等宽字体：正文那套 PingFang 的数字是比例宽度（11:11:11 比 88:88:88 窄 20px），
 *  同一盏灯换个时刻整块宽度就变，看着像顶栏那排按钮在动。数字宽度一致，这块才站得住。 */
const clockHtml = (at) => `<span class="clock">${esc(healthClock(at))}</span>`;

/* 灯旁边要写出人话的状态，不能只靠颜色。用词和设置页的测试按钮一套：
   绿=成功、黄=能通但参数不对、红=不通 */
const LEVEL_WORD = window.LABELS.level;
const healthWord = (level) => LEVEL_WORD[level] || "状态未知";

/* label 是对象名（OpenList），state 是状态词（已连通）。两者拆成两个 span：
   手机上顶栏那一行放不下「OpenList 已连通」，用 CSS 把 label 藏掉，只留状态词 */
const healthPill = (label, level, title, id = "", state = "") => {
  const tone = LEVEL_CLASS[level] || "r";
  const body = state
    ? `<span class="ol-label">${esc(label)} </span>${esc(state)}`
    : esc(label);
  return `<span class="health-mini ${tone}"${id ? ` id="${id}"` : ""} title="${esc(title)}">`
    + `<span class="dot ${tone}"></span><span class="msg">${body}</span></span>`;
};

/* 灯的结果跨页面复用：导航换页是整页跳转，顶栏脚本每个页面都会重跑一遍，
   但「点导航换个页」不该顺手再敲一次 OpenList。把上一次的结果放进 sessionStorage，
   换页时先照上次那盏灯画（时刻也还是那次测试的时刻），过期了才真的再测；
   想手动重测就点灯本身。 */
const HEALTH_CACHE = "pandl.openlist.health";
const HEALTH_TTL = 10 * 60 * 1000;   // 10 分钟内换页不重测

/* 光看「有没有缓存」分不出「点顶栏换了个页」和「按了 F5」——两种情况浏览器里都是
   一次全新的整页加载。所以在点顶栏链接时往 sessionStorage 记一笔，落地那页读掉：
   有这笔 = 换页（用上次的结果），没这笔 = 刷新/直接打开（真去测一次）。 */
const NAV_FLAG = "pandl.nav.click";
document.addEventListener("click", (ev) => {
  const link = ev.target.closest && ev.target.closest(".ol-topbar a");
  if (!link) return;
  try { sessionStorage.setItem(NAV_FLAG, "1"); } catch { /* 隐私模式：退化成每次重测 */ }
}, true);

const takeNavFlag = () => {
  try {
    const hit = sessionStorage.getItem(NAV_FLAG) === "1";
    sessionStorage.removeItem(NAV_FLAG);
    return hit;
  } catch {
    return false;
  }
};

const cachedHealth = () => {
  try {
    const it = JSON.parse(sessionStorage.getItem(HEALTH_CACHE) || "null");
    if (!it || !it.level || !it.at) return null;
    return Date.now() - it.at > HEALTH_TTL ? null : it;
  } catch {
    return null;   // 存坏了就当没有，重测一次而已
  }
};

const rememberHealth = (result) => {
  try {
    sessionStorage.setItem(HEALTH_CACHE, JSON.stringify({
      level: result.level || "red",
      message: result.message || "",
      checked_at: result.checked_at || healthStamp(),
      at: Date.now(),
    }));
  } catch {
    /* 隐私模式写不进去就退化成每次重测，别为这个挡住页面 */
  }
};

const ensureTopbarHealth = () => {
  const bar = document.querySelector(".ol-topbar");
  if (!bar) return null;
  let box = document.getElementById("tb-health");
  if (!box) {
    box = document.createElement("div");
    box.id = "tb-health";
    box.className = "tb-health";
    bar.appendChild(box);
  }
  // 位置由页面 HTML 先占好（首帧就有这一格，不会先没后有一闪），事件在这里绑一次
  if (!box.dataset.wired) {
    box.dataset.wired = "1";
    box.title = "OpenList 连通状态：绿=通、黄=通但参数不对、红=不通；点一下重测";
    box.addEventListener("click", () => { paintTopbarHealth({ force: true }); });
  }
  return box;
};

const paintTopbarPill = (box, level, message, checkedAt) => {
  box.innerHTML = healthPill("OpenList", level, `OpenList：${message || "未知状态"}`, "tb-openlist", healthWord(level))
    + `<span class="tb-at" title="测试时间：${esc(checkedAt || healthStamp())}">测试时间：${clockHtml(checkedAt || healthStamp())}</span>`;
};

const paintTopbarHealth = async ({ quiet = false, force = false } = {}) => {
  const box = ensureTopbarHealth();
  if (!box) return;
  const fromNav = takeNavFlag();     // 读完就抹掉，F5 之后不会再被这笔标志糊住
  const cached = cachedHealth();
  // 顶栏点一下就换个页（fromNav）、或者从别的标签页切回来（quiet）：照上次那盏灯画，不敲 OpenList。
  // 刷新页面 / 直接打开进来（都不是这两种）就真去测一次——用户要的是「这一下换来的是新状态」。
  if (!force && cached && (fromNav || quiet)) {
    paintTopbarPill(box, cached.level, cached.message, cached.checked_at);
    return;
  }
  // 没东西可画又非要测，就先占住这一格的样子，别让它空着再跳出来
  if (!quiet && !cached) box.innerHTML = healthPill("OpenList", "yellow", "正在测试 OpenList", "", "测试中…");
  const ol = await api("/api/health/openlist", { method: "POST", body: {} })
    .catch((err) => ({ level: "red", message: err.message }));
  // 时间戳跟着测试结果走：一测完就换成这次的时刻
  const level = ol.level || "red";
  paintTopbarPill(box, level, ol.message, ol.checked_at);
  rememberHealth({ level, message: ol.message, checked_at: ol.checked_at });
};

/* ---------- 配色三态开关 ----------
 * 三档：跟随系统 / 浅色 / 深色，按钮排在顶栏最右端（测试时刻后面）。
 * 把选择落到 <html data-theme> 上、连同手机地址栏的 theme-color 一起换，是 head 里那个
 * /static/theme.js 的事（它得在首帧之前跑）；这里只管这个开关和回填选中态。
 */
const THEME_OPTS = [
  ["system", "跟随系统（和系统外观一致）",
    '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.9"><circle cx="12" cy="12" r="8.2"/><path d="M12 3.8a8.2 8.2 0 0 1 0 16.4z" fill="currentColor" stroke="none"/></svg>'],
  ["light", "浅色",
    '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><circle cx="12" cy="12" r="4.3"/><path d="M12 2.4v2.4M12 19.2v2.4M2.4 12h2.4M19.2 12h2.4M5.1 5.1l1.7 1.7M17.2 17.2l1.7 1.7M18.9 5.1l-1.7 1.7M6.8 17.2l-1.7 1.7"/></svg>'],
  ["dark", "深色",
    '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M20.2 14.6A8.6 8.6 0 0 1 9.4 3.8a8.6 8.6 0 1 0 10.8 10.8z"/></svg>'],
];

/* 当前选的是哪一档：以 theme.js 为准（它读 localStorage），拿不到就当跟随系统 */
const themeMode = () => (window.pandlTheme ? window.pandlTheme.mode() : "system");

const paintThemeSwitch = (box) => {
  const now = themeMode();
  box.querySelectorAll(".seg").forEach((btn) => {
    btn.setAttribute("aria-checked", btn.dataset.themeMode === now ? "true" : "false");
  });
};

const ensureThemeSwitch = () => {
  const bar = document.querySelector(".ol-topbar");
  if (!bar) return null;   // 登录页没有顶栏，配色照旧跟着 localStorage/系统走
  let box = document.getElementById("tb-theme");
  if (!box) {
    box = document.createElement("div");
    box.id = "tb-theme";
    box.className = "tb-theme";
    box.setAttribute("role", "radiogroup");
    box.setAttribute("aria-label", "配色");
    box.innerHTML = THEME_OPTS.map(([mode, word, icon]) => (
      `<button type="button" class="seg" data-theme-mode="${mode}" role="radio"`
      + ` aria-checked="false" title="${word}" aria-label="${word}">${icon}</button>`
    )).join("");
    bar.appendChild(box);
    box.addEventListener("click", (ev) => {
      const btn = ev.target.closest(".seg");
      if (!btn || !window.pandlTheme) return;
      // set() 内部会重跑一遍并派发 pandl:theme，选中态由下面那个监听回填，这里不重复画
      window.pandlTheme.set(btn.dataset.themeMode);
    });
  }
  paintThemeSwitch(box);
  return box;
};

// 换了选择（含别的标签页换的）：回填选中态
document.addEventListener("pandl:theme", () => {
  const box = document.getElementById("tb-theme");
  if (box) paintThemeSwitch(box);
});

document.addEventListener("DOMContentLoaded", () => {
  paintTopbarHealth();
  // 排在灯后面：paintTopbarHealth 会先建出 #tb-health，attach 顺序决定左右
  ensureThemeSwitch();
  // 从别的标签页切回来时静默补测一次，别让灯和时刻停在很久以前
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) paintTopbarHealth({ quiet: true });
  });
});

/** 轮询：页面藏着的时候不请求，切回来立刻补一次。 */
const poll = (fn, ms, onError) => {
  let busy = false;
  const tick = async () => {
    if (busy || document.hidden) return;
    busy = true;
    try { await fn(); } catch (err) { console.warn(err); if (onError) onError(err); } finally { busy = false; }
  };
  tick();
  setInterval(tick, ms);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
};

document.addEventListener("DOMContentLoaded", markNav);
