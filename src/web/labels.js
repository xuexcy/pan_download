/* 界面文案集中处：改名只改这里，别再逐个 HTML/JS 里翻。
 * 前端这一份和后端 pandl.infra.text 各管各的运行时，互不 import。
 * 用法：
 *   - JS 里直接引 window.LABELS.xxx
 *   - 静态 HTML 上写 <span data-label="mountDir">…</span> 或
 *     <a data-label-title="navDrivesTitle" title="…">…</a>，本文件在 DOMContentLoaded 时覆盖。
 * HTML 里保留的旧文字只是 labels.js 没加载时的兜底，不是权威值。
 */
(function () {
  const LABELS = {
    /* 四个页面都能看到的导航提示（原来 4 份） */
    navDrivesTitle: "OpenList 挂载 + 各家账号",

    /* 裸「挂载」统一加产品名，避免和"网盘账号"混淆 */
    mountDir: "OpenList 挂载目录",
    openlist: "OpenList",
    addMount: "+",
    pickMount: "先选一个 OpenList 挂载",
    mountRoot: "（OpenList 挂载根）",

    /* 连通灯的中文状态词，common.js 顶栏和 index.html 详情徽标原来各写一份 */
    level: { green: "已连通", yellow: "参数有误", red: "不通" },

    /* 两个页面建任务时的批量上限提示前缀 */
    singleTaskMax: "单个任务最多",

    /* 分享来源标签，与后端 providers.py 的 label 对应 */
    shareLabel: { quark: "夸克", aliyun: "阿里" },

    /* 网盘类型的中文名（与后端 providers.py 的 label 对应）：只在没有现成行可借时兜底 */
    provider: {
      quark: "夸克网盘",
      aliyun: "阿里云盘",
      tianyi: "天翼云盘",
      mobile: "移动云盘",
      p115: "115 网盘",
      baidu: "百度网盘",
      p123: "123 云盘",
    },
  };

  window.LABELS = LABELS;

  const put = () => {
    document.querySelectorAll("[data-label]").forEach((node) => {
      const key = node.getAttribute("data-label");
      if (Object.prototype.hasOwnProperty.call(LABELS, key)) node.textContent = LABELS[key];
    });
    document.querySelectorAll("[data-label-title]").forEach((node) => {
      const key = node.getAttribute("data-label-title");
      if (Object.prototype.hasOwnProperty.call(LABELS, key)) node.setAttribute("title", LABELS[key]);
    });
  };
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", put);
  } else {
    put();
  }
})();
