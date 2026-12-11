/* 配色：跟随系统 / 浅色 / 深色 三态，第一步在 head 里就跑。
 *
 * 为什么单独一个文件、还要放 head：
 *  - body 末尾的脚本要等 DOM 解析完才跑，手动选了浅色的人会先看到一帧深色（白闪）；
 *  - 登录页没有顶栏、也不加载 common.js，配色照样得跟上。
 *
 * 选的是"跟随系统"时**不写 data-theme**，让 app.css 里的 prefers-color-scheme 自己决定——
 * 这样 JS 挂了或者被拦了，配色依然跟着系统走。
 */
(() => {
  const KEY = "pandl.theme";
  const MODES = ["system", "light", "dark"];
  // 页面上那两条 <meta name="theme-color"> 的底：手机地址栏用
  const BG = { dark: "#14171c", light: "#f1f4f9" };
  const metas = Array.from(document.querySelectorAll('meta[name="theme-color"]')).map((el) => ({
    el,
    media: el.getAttribute("media"),
    content: el.getAttribute("content"),
  }));

  // 没选过（或存的不是这三档之一）就当"跟随系统"；隐私模式下 localStorage 会抛，也得兜住
  const mode = () => {
    let v = "system";
    try { v = localStorage.getItem(KEY) || "system"; } catch (err) { v = "system"; }
    return MODES.includes(v) ? v : "system";
  };

  /* 手机地址栏：跟随系统时交给 HTML 里那两条带 media 的 meta；
     手动选了就改成无条件的，跟着页面底色走（否则系统暗、页面亮，地址栏还是黑的） */
  const paintMeta = (m) => {
    for (const { el, media, content } of metas) {
      if (m === "system") {
        if (media) el.setAttribute("media", media); else el.removeAttribute("media");
        if (content) el.setAttribute("content", content);
      } else {
        el.removeAttribute("media");
        el.setAttribute("content", m === "light" ? BG.light : BG.dark);
      }
    }
  };

  const apply = () => {
    const m = mode();
    if (m === "system") delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = m;
    paintMeta(m);
    // 顶栏那个开关靠这个事件回填选中态（这里只通知，不碰 DOM 里那个控件）
    document.dispatchEvent(new CustomEvent("pandl:theme", { detail: { mode: m } }));
    return m;
  };

  apply();

  // 别的标签页改了选择：同一份 localStorage，这边跟着换
  window.addEventListener("storage", (e) => { if (e.key === KEY) apply(); });

  // 顶栏那个开关（common.js）通过这个走：写进 localStorage 再重跑一遍，颜色立刻换
  window.pandlTheme = {
    mode,
    set(next) {
      const m = MODES.includes(next) ? next : "system";
      try { localStorage.setItem(KEY, m); } catch (err) { /* 存不了就只影响这次会话 */ }
      apply();
      return m;
    },
  };
})();
