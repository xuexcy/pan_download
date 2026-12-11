"""详情区增量渲染（S5）：骨架只搭一次，行和格子按指纹复用。

这些是静态断言——`src/web/index.html` 里的内联脚本是纯文本，不需要起服务。
真正"轮询时 DOM 一动不动"的行为由 `.agent/check_s5_rows.py` 在浏览器里量，这里只守结构，
防止有人哪天顺手把整块 `innerHTML` 拼回来：

1. 详情区只有两处 `panel.innerHTML`：`mountDetail` 搭骨架、空态写一句话，别的路都得走 paint*；
2. 行缓存 `rowCache` 按 `entry.id` 认人，换任务和空态都要清（不清会把上一个任务的行搬过来）；
3. `rowSig` 的字段要覆盖逐格渲染用到的所有字段——少一个，就会出现"数据变了但格子没变"；
4. 逐文件那一块照 AriaNg 排：名字/状态/速度/按钮 → 进度条 → 数字与标签，顺序写死；
5. 任务名只读：`paintName` 只写一个 h2，没有改名输入框、没有点击入口，
   `refresh` 无条件调 `renderDetail`（不用再给输入框让路）。
"""

from __future__ import annotations

import re
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1] / "src" / "server"
WEB = Path(__file__).resolve().parents[1] / "src" / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
# 注释里也写 `panel.innerHTML = …` 这种例子，数次数前先剔掉块注释
CODE = re.sub(r"/\*.*?\*/", "", HTML, flags=re.S)

# 逐格渲染用到的字段，顺序就是 rowSig 里的顺序
SIG_FIELDS = [
    "id", "name", "rel_path", "done", "size", "total", "speed", "conn", "status",
    "cloud_state", "cloud_path", "via", "aria2", "url_host", "attempts", "error",
]


def _arrow(name: str) -> str:
    """取出 `const name = (...) => { … };` 整块。"""
    hit = re.search(r"const " + name + r" = \(.*?\) => \{\n", HTML)
    assert hit, f"没找到 const {name}"
    end = HTML.index("\n};\n", hit.end())
    return HTML[hit.start():end]


def _cells() -> str:
    """取出 `const rowCells = (e) => [ … ];` 的数组部分。"""
    hit = re.search(r"const rowCells = \(e\) => \[\n", HTML)
    assert hit, "没找到 rowCells"
    return HTML[hit.end():HTML.index("\n];", hit.end())]


def test_panel_innerHTML_only_in_mount_and_empty():
    """详情区不许整块重绘：面板的 innerHTML 只该由 mountDetail 和空态写。"""
    mount = _arrow("mountDetail")
    assert mount.count("panel.innerHTML") == 1, "mountDetail 里应当只搭一次骨架"

    render = _arrow("renderDetail")
    assert render.count("innerHTML") == 1, f"renderDetail 不该拼整块 HTML：{render[:200]}"
    line = [ln for ln in render.splitlines() if "innerHTML" in ln][0]
    assert "emptyDetail" in line, f"renderDetail 里只剩空态可以写 innerHTML，实际：{line.strip()}"

    # 整个文件里对 #detail-panel 的 innerHTML 赋值就该是这两处（注释里举例的不算）
    assert CODE.count("panel.innerHTML") == 2, "除了 mountDetail 和空态，别处不该碰 panel.innerHTML"


def test_skeleton_is_reused_until_job_changes():
    """同一任务刷新时只走 paint*；换任务或面板被重写过才重搭。"""
    render = _arrow("renderDetail")
    assert re.search(r"if \(detailJob !== job\.id \|\| !detailEls \|\| !panel\.contains\(detailEls\.files\)\)",
                     render), "重搭骨架的条件漏了，面板被别人重写后会一直画在旧节点上"
    for painter in ("paintName", "paintDesc", "paintStatus", "paintActions", "paintProgress", "paintFiles"):
        assert f"{painter}(job" in render, f"renderDetail 里少了 {painter}"


def test_row_cache_keyed_by_entry_id_and_cleared():
    """行缓存按 entry.id 认人；换任务和空态必须清空。"""
    assert re.search(r"const rowCache = new Map\(\)", HTML), "rowCache 应当是 id -> <tr> 的 Map"
    files = _arrow("paintFiles")
    for call in ("rowCache.get(e.id)", "rowCache.set(e.id, row)", "rowCache.delete(id)"):
        assert call in files, f"paintFiles 里少了 {call}"
    assert "live.add(e.id)" in files, "得记下这一轮出现过的 id，才知道哪些行要删"
    assert "rowCache.clear()" in _arrow("mountDetail"), "mountDetail 换任务时要清行缓存"
    assert "rowCache.clear()" in _arrow("renderDetail"), "空态时要清行缓存"


def test_row_signature_covers_every_rendered_field():
    """指纹要算上所有会影响显示的字段，否则会出现"数据变了、格子没变"。"""
    hit = re.search(r"const rowSig = \(e\) => \[\n(.*?)\n\]\.join", HTML, flags=re.S)
    assert hit, "没找到 rowSig 的字段数组"
    fields = re.findall(r"e\.(\w+)", hit.group(1))
    assert fields == SIG_FIELDS, f"rowSig 的字段和约定的不一致：{fields}"

    # 每格画的东西都来自 SIG_FIELDS 里的字段（helper 里再用到的另行维护，见 gotchas）
    for field in re.findall(r"e\.(\w+)", _cells()):
        assert field in SIG_FIELDS, f"rowCells 用了 {field} 但指纹里没有"


def test_row_is_seven_blocks_in_aria2_order():
    """一块就是 AriaNg 那种三截：名字/状态/速度/按钮 → 条 → 数字与标签。顺序就是 DOM 顺序。"""
    kinds = re.findall(r'\{ cls: "([\w-]+)"', _cells())
    assert kinds == ["frow-name", "frow-stat", "frow-speed", "frow-ops",
                     "frow-bar", "frow-nums", "frow-chips"], f"逐文件的块变了：{kinds}"

    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert ".frow {" in css and "grid-template-areas:" in css, "块状行要靠 grid 摆位置"
    # 三截的顺序钉在 CSS 里：名字/状态/速度/按钮 一行，条一行，数字与标签一行
    areas = re.search(r"\.frow \{(.*?)\n\}", css, flags=re.S).group(1)
    rows = [line.split() for line in re.findall(r'"([^"]+)"', areas)]
    # 两行就够：名字/条/状态/速度/按钮，下面「数字靠左、标签铺右边四列」
    assert rows == [["name", "bar", "stat", "speed", "ops"],
                    ["nums", "chips", "chips", "chips", "chips"]], rows
    # 百分比写在条里面（省横向空间），不是条旁边另起一格
    cells = _cells()
    assert cells.index('<span class="frow-track">') < cells.index('class="frow-pct"') < cells.index("entryNums")
    assert '<span class="frow-track"><i' in cells, "填充还是条里的 i"


def test_cell_level_skip_keeps_nodes():
    """一格没变就别碰它：td.__sig 相同直接 return，行级指纹记在 tr.__sig 上。"""
    row = _arrow("paintRow")
    assert "if (cell.__sig === sig) return;" in row, "少了逐格跳过，等于整行重画"
    assert "row.__sig = rowSig(e);" in row, "行级指纹没记到行上，下一轮无法判断要不要重画"
    files = _arrow("paintFiles")
    assert "row.__sig !== sig" in files, "行指纹相同就不该 paintRow"
    assert "if (row === cursor) cursor = cursor.nextElementSibling;" in files, "顺序没变时连 insertBefore 都不该做"


def test_job_name_is_read_only_in_detail():
    """任务名就是落盘/转存目录名，界面上不给改：没有输入框、没有点击入口。"""
    name = _arrow("paintName")
    assert "name-edit" not in name and "<input" not in name, "名字那格不该再有输入框"
    assert "paintName" in CODE
    assert "h2.name" not in CODE, "标题上的改名点击入口已经删了"
    assert "renaming" not in CODE and "commitRename" not in CODE and "startRename" not in CODE, \
        "改名那套状态/函数/保护逻辑都该删干净"
    refresh = re.search(r"const refresh = async \(\) => \{.+?\n\};", CODE, flags=re.S)
    assert refresh, "没找到 refresh"
    assert "if (!renaming) renderDetail();" not in refresh.group(0), \
        "名字不可改之后轮询不用再绕开输入框，refresh 应当无条件重画"
    assert "renderDetail();" in refresh.group(0), "refresh 里得调 renderDetail"


def test_files_area_is_a_block_list_not_a_wide_table():
    """逐文件区不再是一张 13 列的宽表：块状行 + 一串标签，窄屏不用横向滚。"""
    assert "FILES_HEAD" not in CODE, "宽表头已经删了，别再拼回来"
    mount = _arrow("mountDetail")
    assert '<div class="files"></div>' in mount, "文件区就是一个空容器，行由 paintFiles 一行一个地放"
    assert "<table>" not in mount, "详情里不该再有表格"
    assert "detailEls.rows" not in CODE, "行容器就是 .files 本身，别再套一层"

    # 标签只留要人看的：云端那份删没删、试过几次、出错原因
    chips = _arrow("entryChips")
    for piece in ("cloudCell(entry)", "entry.attempts", "entry.error"):
        assert piece in chips, f"标签里少了 {piece}"
    for gone in ("viaCell", "entry.aria2", "entry.url_host"):
        assert gone not in chips, f"标签里别再有 {gone}"

    # 每秒在变的那几个数单独一格：已下/大小 · 剩余 · 连接数
    nums = _arrow("entryNums")
    assert "fmtBytes(entry.done, digits)" in nums, "已下那个数没了"
    assert "fmtBytes(entryTotal(entry), digits)" in nums, "分母要用 aria2 的 totalLength（清单里的 size 会报小）"
    assert "const entryTotal = (entry) => Number(entry.total) || Number(entry.size) || 0;" in CODE, \
        "entryTotal 得先认 total"
    assert "entryEta(entry)" in nums, "剩余时间没了"
    assert "entry.conn" in nums, "连接数没了——夸克按连接限速，这个数得看得见"


def test_pick_tree_has_no_summary_line():
    """勾选树上面那行「文件目录 共 N 个 · 10.3 GB」删掉了：数量和总量进度条那段已经有了。"""
    mount = _arrow("mountDetail")
    assert 'class="pick-head"' not in mount, "那行标题又回来了"
    assert "pick-count" not in CODE, "别再把个数写回那一格"
    assert "文件目录" not in CODE, "标题也没了"
    assert "pick-tools" in mount and "pick-tree" in mount, "勾选树和工具条要留着"


def test_percent_is_not_rounded_up_to_100_before_it_ends():
    """99.7% 不许印成 100%：页面上写着 100% 还在下，人只会以为它卡住了。

    aria2 那边显示 99.94%，我们四舍五入再加 `Math.min(100, …)` 就成了 100%，两处对不上。
    """
    common = (WEB / "common.js").read_text(encoding="utf-8")
    assert "const fmtPct =" in common, "显示用的百分比得有个统一实现"
    assert 'if (got >= size) return "100%"' in common, "只有字节齐了才能写 100%"
    assert "Math.min(99.99" in common, "差一个字节也要收在 99.99%"
    assert "toFixed(2)" in common, "两位小数，跟 AriaNg 印的那个数一致"
    assert "const pctOf =" in common, "条的宽度另有一份，不四舍五入"
    assert "digits !== null && i > 0" in common, "逐文件那行要能自己定小数位"

    pct = _arrow("entryPct")
    assert "fmtPct(entry.done, entryTotal(entry))" in pct, "逐文件的百分比走 fmtPct，分母用 entryTotal"
    bar = CODE[CODE.index("const barWidth"):][:240]
    assert "pctOf(entry.done, entryTotal(entry))" in bar, "逐文件的条走 pctOf，分母同样用 entryTotal"
    nums = _arrow("entryNums")
    assert 'entry.status === "downloading" ? 2 : null' in nums, "正在下的时候数字给两位小数"
    assert "fmtBytes(entry.done, digits)" in nums, "数字要用这个位数"
    parts = CODE[CODE.index("const progressParts"):][:240]
    assert "fmtPct(s.done, s.size)" in parts, "任务卡上的百分比也走 fmtPct"
    assert '"${s.width}%"' not in parts, "别再直接印 width，那是个四舍五入过的整数"


def test_eta_and_title_come_from_the_same_numbers():
    """剩余时间只有正在下的时候才写；标题里的总速度是所有文件速度加起来的。"""
    eta = _arrow("entryEta")
    assert 'entry.status !== "downloading"' in eta, "不是下载中就不该算剩余时间"
    assert "left / speed" in eta, "剩余时间 = 剩余字节 / 当前速度"

    title = _arrow("paintTitle")
    assert "e.speed" in title, "总速度要把每个文件的 speed 加起来"
    assert "document.title" in title, "标题得真的写进去"
    refresh = re.search(r"const refresh = async \(\) => \{.+?\n\};", CODE, flags=re.S)
    assert refresh and "paintTitle();" in refresh.group(0), "每轮刷新都要更新标题"
    assert "<title>下载任务</title>" in HTML, "默认标题还是「下载任务」，没速度时回到它"


def test_take_link_label_stays_out_but_suite_name_shows():
    """下载链接提供方式（代理/直链/夸克直链）不上界面；套件名要写进说明行，写成 aria2(飞牛)。"""
    for gone in ("VIA_TEXT", "viaCell", 'class="via"'):
        assert gone not in CODE, f"取链标签又回来了：{gone}"
    desc = _arrow("paintDesc")
    assert "aria2${job.aria2 ? `(<b>${esc(job.aria2)}</b>)` : \"\"}" in desc, "套件名要跟在 aria2 后面、带括号"
    assert "${aria2Badge(job.aria2)}" in desc, "连通灯得留着"


def test_desc_only_warns_about_deleting_for_mount_tasks_that_opted_in():
    """分享任务的转存副本下完必删，但不写在页面上；挂载盘任务只有勾了删源才提示一句。"""
    desc = _arrow("paintDesc")
    assert '!shareId && job.delete_after === "cloud"' in desc, "删源提示只给挂载盘任务，分享任务不写"
    assert "下载完会删源文件" in desc
    assert "下完删云端原件" not in CODE, "分享任务那句「下完删云端原件」已经删了，别再回来"


def test_delete_row_hides_it_and_never_touches_files():
    """✕ 只删「这一行」：删掉的默认不画、提示条说数量、动作只有四个，界面没有删文件的入口。"""
    actions = _arrow("entryActions")
    assert 'entryBtn(entry, "delete", "✕", DELETE_TITLE, false, "btn-x")' in actions, "✕ 按钮没了"
    assert '"remove"' not in actions, "动作名统一成 delete 了，别再留 remove"

    # 删掉的行走 deleted 状态，默认过滤掉；点「显示」才临时展开。没勾的（skipped）永远不画。
    # 这两个条件收在 listedEntries 里（文件表和分组计数共用一份），别在两处各写一遍
    listed = _arrow("listedEntries")
    assert 'e.status !== "skipped"' in listed, "没勾的行不该画出来"
    assert 'showDeleted || e.status !== "deleted"' in listed, "deleted 的行默认不该画出来"
    assert "listedEntries(job)" in _arrow("paintFiles"), "文件表得走 listedEntries"
    note = _arrow("paintNote")
    assert 'e.status === "deleted"' in note and 'data-toggle="deleted"' in note
    # 分子分母都不算它们，否则进度条会往回跳
    stats = _arrow("jobStats")
    assert all(word in stats for word in ['"deleted"', '"removed"', '"skipped"'])

    # 状态文案：removed 是「aria2 里没了」，deleted 是「已删」
    common = (WEB / "common.js").read_text(encoding="utf-8")
    assert 'removed: ["aria2 里没了", ""]' in common
    assert 'deleted: ["已删", ""]' in common

    # 后端动作表就四个，没有删文件的动作
    pipe = Path(__file__).resolve().parents[1] / "src" / "server" / "pandl" / "pool" / "pipeline.py"
    assert 'ENTRY_ACTIONS = ("pause", "resume", "retry", "delete")' in pipe.read_text(encoding="utf-8")


def test_detail_panel_renders_the_file_tree():
    """挑文件的树在右侧详情里，不再是一个建任务时弹出来的框。

    左侧表单只填名字/链接（查询结果都不显示），存下来之后任务停在「待选文件」，
    用户在详情里展开目录、勾文件，勾完才下。
    """

    from pathlib import Path

    from pandl.web.common import WEB_DIR

    html = (Path(WEB_DIR) / "index.html").read_text(encoding="utf-8")
    assert 'class="pick-panel"' in html
    assert 'class="pick-tree"' in html
    assert "pick-caret" in html          # 目录的展开箭头
    assert "data-twist=" in html
    assert "data-dir=" in html
    # 老的那个挑文件弹框整块删掉了
    assert 'id="pick-dialog"' not in html
    assert 'id="pick-list"' not in html


def test_no_cancel_button_only_pause_and_delete():
    """任务级的「停手」只有两种：能恢复的暂停、不可恢复的删除。

    取消任务和删除一样救不回来，只是多留一条用不上的记录，已经摘掉了；
    这里钉住两边都不许长回来。
    """
    assert 'data-act="cancel"' not in HTML, "取消任务的按钮不该再出现"
    assert "取消任务" not in HTML
    assert 'api(`/api/jobs/${selected}`, { method: "DELETE" })' not in HTML

    routes = (Path(__file__).resolve().parents[1] / "src" / "server" / "pandl" / "web" / "jobs_routes.py").read_text(encoding="utf-8")
    assert '@router.delete("/api/jobs/{job_id}")' not in routes, "取消任务的路由已经删了"
    # 暂停 / 删除都还在
    assert '@router.post("/api/jobs/{job_id}/pause")' in routes
    assert '@router.post("/api/jobs/{job_id}/purge")' in routes


def test_purge_needs_dialog_and_x_is_danger_red():
    """删整条任务必须先过页内弹框；逐文件的 ✕ 和「删除任务」同一个红。

    原生 `confirm()` 一律不用：用户勾过"禁止此页面再创建对话框"之后，
    `confirm()` 直接返回 false，删除就永远点不动了（或者反过来一点就没）。
    """
    assert '<dialog id="purge-dialog" class="confirm-dialog">' in HTML
    assert 'id="purge-ok"' in HTML and "btn btn-danger" in HTML
    assert 'id="purge-cancel"' in HTML
    assert 'id="purge-cloud"' in HTML                     # 云端那一步按任务类型写
    # 删除任务弹框里不再写那段长解释（用户要求删掉），但「不删文件」这件事仍由
    # 「云端没清干净」那个弹框的清单说清，所以整份 HTML 里这句话还得在
    purge = HTML.split('<dialog id="purge-dialog"', 1)[1].split("</dialog>", 1)[0]
    assert "盘上已经下好的文件不动" not in purge
    assert "盘上已经下好的文件不动" in HTML
    assert 'id="purge-files"' not in HTML                  # 不再问"要不要连文件一起删"
    assert "const askPurge = (job) =>" in HTML
    assert "const answer = await askPurge(job);" in CODE
    assert "if (!answer.ok) return;" in CODE
    assert "confirm(" not in CODE                          # 原生弹框已经全部拆掉
    assert 'box.showModal();' in HTML
    assert "resolve({ ok });" in HTML
    # 后端也没有"顺手删文件"这个选项：purge 路由只停手、清云端、删账
    routes = (SERVER / "pandl" / "web" / "jobs_routes.py").read_text(encoding="utf-8")
    purge = routes[routes.index('@router.post("/api/jobs/{job_id}/purge")'):]
    purge = purge[: purge.index('@router.post("/api/tick")')]
    assert "files" not in purge and "openlist.remove" not in purge

    # 云端清不干净时给用户第二条路：409 之后弹「强制删除」，取消就什么都不做
    assert '<dialog id="force-dialog" class="confirm-dialog">' in HTML
    assert 'id="force-ok"' in HTML and 'id="force-cancel"' in HTML
    assert "const askForce = (reason, name) =>" in HTML
    assert "if (err.status !== 409)" in CODE               # 只有 409 才问"要不要强制删除"
    assert "body: { force: true }" in CODE
    assert "okBtn.disabled" not in HTML                    # 每次点删除都真跑一遍清理，别提前拦
    assert "这次会再试一次" in HTML

    css = (WEB / "app.css").read_text(encoding="utf-8")
    # ✕ 与 .btn-danger 取同一组颜色变量，才不会两处各自调色
    assert (".btn-mini.btn-x { padding: .05rem .3rem; color: var(--danger); "
            "border-color: var(--danger-line); }") in css
    assert ".drive-dialog, .confirm-dialog {" in css        # 外壳共用一份，别复制一遍
    assert ".confirm-dialog { width: min(26rem" in css
    # .check 用 display:flex，会盖掉 hidden 属性，得显式压回去
    assert ".confirm-dialog [hidden] { display: none !important; }" in css


def test_a_finished_job_bar_turns_green():
    """整条任务下完了，条该是绿的。

    以前卡片和详情头各写一份 tone，都只有「失败红 / 暂停黄」两档，下完了还是主色的蓝，
    看着像还在下。现在判定收在 barTone 一处，多一档「下完了」。
    """
    assert "const barTone = (job, s) => {" in CODE
    tone = CODE[CODE.index("const barTone = (job, s) => {"):][:300]
    assert "s.failed" in tone and 'return "err"' in tone, "失败的还是红"
    assert 'jobState(job) === "completed"' in tone and 'return "ok"' in tone, "下完了要绿"
    assert "JOB_STOPPED.includes(job.status)" in tone, "已取消不该再染暂停的黄"
    assert CODE.count("barTone(job, s)") == 2, "卡片和详情头都走它，不许再各算一份"
    assert "const tone = s.failed ?" not in CODE, "旧的两份判定要清掉"

    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert ".bar.ok > i" in css
    assert "var(--success)" in css.split(".bar.ok > i")[1][:120]
    # 三个调色板（深色 / 手动浅色 / 跟随系统浅色）都要有这一档，否则浅色下条的左端是空的
    assert css.count("--success-bar:") == 3


def test_a_cleaned_file_wears_no_deleted_chip():
    """删干净是默认结局，不该每行挂一个「已删」；只有「该删没删掉」才提醒。"""
    assert 'deleted: ["已删", "g"]' not in CODE
    cloud = CODE[CODE.index("const CLOUD_TEXT = {"):][:200]
    assert "failed:" in cloud and "没删掉" in cloud
    assert "deleted:" not in cloud
    assert "补删云端" in CODE, "失败那条还得有地方点补删"


def test_a_task_card_shows_exactly_one_status():
    """任务卡上只有一个状态值：等云盘时把状态顶成「等待中」，还有文件在跑就还是「进行中」。

    以前是"状态 pill + 进度行尾巴上再挂一个『· 等待中』"，同一个任务同时显示两个状态。
    现在等待中由 jobState() 顶替原状态，进度行不再挂第二个字。
    """

    assert "task-wait" not in CODE, "别再在进度那一行挂第二个「等待中」"
    assert "task-wait" not in (WEB / "app.css").read_text(encoding="utf-8"), "那条样式也该删掉"

    common = (WEB / "common.js").read_text(encoding="utf-8")
    assert 'waiting: ["等待中", "y"]' in common, "任务级状态里要有「等待中」这一档"
    state = common[common.index("const jobState = (job) => {"):]
    state = state[:state.index("};")]
    assert "job.waiting?.only" in state, "顶成「等待中」要看后端给的 only"
    assert 'job.status !== "failed"' in state, "有失败的任务先报「有失败」"

    # 进度条也跟着变黄：卡在等云盘跟暂停一样，是"一步都动不了"
    tone = CODE[CODE.index("const barTone = (job, s) => {"):]
    tone = tone[:tone.index("};")]
    assert 'jobState(job) === "waiting"' in tone


def test_files_are_grouped_by_status():
    """文件表顶上一排分组按钮：分组边界照 infra/db.py 的状态机，点一下只换显示。

    一个任务几十个文件、状态各不相同，混在一列里看不出"还剩多少没下、下完的在哪"。
    分组由前端的 ENTRY_GROUPS 一处定义：文件表过滤和按钮上的计数都用它，别两处各写一份。
    """
    groups = CODE[CODE.index("const ENTRY_GROUPS = ["):]
    groups = groups[:groups.index("];")]
    # 走状态机的全部"会显示"的状态，一个都不能漏（漏了就等于那个状态的文件在分组里消失）
    for status in [
        "pending", "retry", "linking",  # 待提交（取直链只是提交前的一步，不单列状态）
        "queued",                     # 排队中
        "downloading",                # 下载中
        "verified", "cleaned",        # 已完成
        "paused",
        "failed", "cancelled", "removed",    # 失败
    ]:
        assert f'"{status}"' in groups, f"{status} 没归到任何一组"
    # 这两类是"不显示"而不是"某一组"：skipped 压根不画，deleted 走「已删」那条提示
    assert '"skipped"' not in groups and '"deleted"' not in groups

    # 按钮顺序就是文件的流转顺序：全部在最前，出岔子的「已暂停」「失败」压最后
    labels = re.findall(r'label: "([^"]+)"', groups)
    assert labels == ["全部", "待提交", "排队中", "下载中", "已完成", "已暂停", "失败"], labels
    assert "取直链" not in labels, "取直链是提交前的一步，不该单列一个状态"

    # 按钮上的字和每行的小状态必须是同一个词：按钮叫「待提交」，行里就不能写「待下载」
    status_text = (WEB / "common.js").read_text(encoding="utf-8")
    status_map = status_text[status_text.index("const STATUS_TEXT = {"):]
    status_map = status_map[:status_map.index("};")]
    for word in labels[1:]:
        assert f'"{word}"' in status_map, f"按钮「{word}」在行状态里找不到同名词"
    assert "待下载" not in status_map, "行状态里还留着「待下载」这个旧词"

    # 默认是「全部」，换任务回到「全部」
    assert 'let entryFilter = "";' in CODE
    assert "entryFilter = \"\";" in _arrow("mountDetail")

    # 文件表按当前组过滤；计数与按钮走 paintFilters，两者共用 listedEntries
    assert "groupOf(entryFilter).hit" in _arrow("paintFiles")
    filters = _arrow("paintFilters")
    assert "listedEntries(job)" in filters and "data-entry-filter=" in filters

    # 空的那一组也要占位置：七组常驻，计数写成「已暂停(0)」，只是压暗
    assert "counts[i]" in filters and "zero" in filters, "空组不能被跳过"
    assert "(${counts[i]})" in filters, "计数要带括号：已暂停(0)"
    assert 'if (!counts[i]' not in filters, "别再把空组藏起来"
    assert "el.hidden = !job.entries.length" in filters, "只有整个任务一个文件都没有时才不摆这排按钮"
    assert "chip.zero" in (WEB / "app.css").read_text(encoding="utf-8"), "空组得压暗，一眼看出是 0"

    # 点了个空组：列表位置说一句话，不留一片白
    files = _arrow("paintFiles")
    assert "这一组里没有文件" in files and "没有可显示的文件" in files

    # 点按钮只重画，不发任何请求（分组是纯前端视图，别为它新开接口）
    handler = CODE[CODE.index('const groupChip = ev.target.closest("[data-entry-filter]")'):]
    handler = handler[:handler.index("\n  }")]
    assert "paintFilters(job)" in handler and "paintFiles(job)" in handler
    assert "api(" not in handler and "fetch(" not in handler

    # 一排按钮得在骨架里、并且在"还没挑文件"时跟着藏起来
    assert 'class="files-filter chips"' in HTML
    assert "detailEls.filter.hidden = picking" in CODE
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert ".detail-body .files-filter" in css


def test_purge_toast_only_speaks_when_something_went_wrong():
    """删任务的提示只在真出岔子时出现。

    删干净时「暂停 0 条（留在 aria2 里），清云端 0 项，1 个文件记录」只是噪音——列表里那条
    任务当场消失本身就是结果（用户点名删掉这句）。但 `aria2_failed`（aria2 没暂停成，那条还
    在跑）和 `cloud_failed`（云端副本没清掉）要人接手，这两种情况必须说。
    """
    assert "任务已删除：" not in CODE, "删干净了不再弹「任务已删除：暂停 N 条…」那段汇总"
    assert "任务已删除，但" in CODE
    assert "留在 aria2 里）" not in CODE, "那几个计数器（暂停/清云端/文件记录）跟着那句一起删掉"

    branch = CODE[CODE.index('act === "purge"'):]
    branch = branch[:branch.index('act === "retry"')]
    assert "const bits = [" not in branch
    assert "result.aria2_failed" in branch and "result.cloud_failed" in branch
    assert "if (trouble.length) toast(" in branch   # 没岔子就一个字都不弹
