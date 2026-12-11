"""勾选树上的筛选框：「清空」那一行，按名字/路径筛，支持正则。

分享里几千个文件时，要在树里找自己想要的只能滚——所以工具条里加了一个输入框，
敲字就筛，`/xxx/i` 当正则写（留空不过滤）。这里守三件事：

1. 结构：框在「清空」那一行的工具条里，走的是「翻 hidden」而不是重搭 innerHTML
   （重搭会丢勾选、几千行也顶不住）；行是 `display: flex`，浏览器给的 `[hidden]` 压不过它，
   所以这条样式必须自己写一遍——漏了就是「框里敲了字，树纹丝不动」；
2. 写法：照 JS 正则字面量来（`/…/flags`，只认首尾两个斜杠，中间的斜杠归正文），
   写错了框描红、树照旧全显——不能因为一行错字就把整个清单清空；
3. 口径：筛着的时候勾目录、勾「全部文件」只动看得见的文件，不能把筛掉的文件一起下下来。

结构部分是静态断言，行为部分把 index.html 里的真函数抽出来交给 node 跑。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "web"


def _fn(js: str, name: str) -> str:
    """从 index.html 的内联脚本里切一个函数出来（顶层 `const xxx = (...) => {...};`）。"""

    found = re.search(rf"const {name} = \(.*?\n\}};", js, re.S)
    assert found, f"找不到 {name}"
    return found.group(0)


@pytest.fixture(scope="module")
def js() -> str:
    return (WEB / "index.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    return (WEB / "app.css").read_text(encoding="utf-8")


# ---------- 结构：框放哪儿、怎么筛 ----------

def test_box_sits_in_the_clear_row(js: str) -> None:
    """框跟「清空」「刷新清单」挤在同一行，且在「开始下载」前面。"""

    tools = js[js.index('<div class="pick-tools"'):]
    tools = tools[: tools.index('<div class="pick-tree">')]
    assert 'class="pick-search"' in tools, "筛选框不在挑文件的工具条里"
    assert 'type="search"' in tools, "第 8 个字符要能被框自带的 × 一键清掉"
    assert 'data-pick="none"' in tools and 'data-pick="start"' in tools
    assert tools.index("pick-search") < tools.index('data-pick="start"'), "筛选框要排在「开始下载」前面"
    assert "aria-label=" in tools, "框里只有 placeholder，读屏得有个名字"


def test_filter_flips_hidden_instead_of_rebuilding(js: str) -> None:
    """筛一次只翻 hidden：重搭 innerHTML 会丢勾选，几千行也顶不住。"""

    paint = _fn(js, "paintPickPanel")
    # 重搭完的节点默认全显，所以画完的收尾必须重新落一遍筛选，而不是只 syncPickPanel()
    after = paint.split("innerHTML = rows.length")[1]
    assert "applyPickFilter();" in after
    assert "syncPickPanel();" not in after, "重搭之后要先落筛选，再谈勾选状态"

    apply = _fn(js, "applyPickFilter")
    assert "innerHTML" not in apply, "筛选不能重画树"
    assert "child.hidden = !on" in apply, "筛不中的行翻 hidden"
    assert "nodeEl.hidden = filtering && !selfHit && kept === 0" in apply, "自己没命中、下面也没东西的目录整棵收起来"
    assert "syncPickPanel();" in apply, "筛完目录的勾/半选要按看得见的叶子重算"


def test_dirs_are_searched_by_their_own_path(js: str) -> None:
    """目录自己也参与匹配：想搜「第 2 季」这种文件夹，得能直接搜到它。

    命中的目录要露出来（不只是"下面有文件命中"），并且下面整棵摊开——
    搜到文件夹却看不见里面的东西，等于没搜到。
    """

    apply = _fn(js, "applyPickFilter")
    assert 'input[data-dir]' in apply, "目录行自己的路径要拿来匹配"
    assert "selfHit" in apply and "forced" in apply, "目录命中要往下面传，把子树整棵露出来"
    assert "pick-node-root" in apply, "树顶「全部文件」那行没有自己的路径，不能拿空串去匹配"
    assert "dirHits" in apply and "个目录" in apply, "计数要说清命中的是几个目录"


def test_rows_need_their_own_hidden_rule(css: str) -> None:
    """`.pick-row` 是 display: flex，作者样式压得过浏览器给的 `[hidden] { display: none }`。"""

    flat = re.sub(r"\s+", " ", css)
    assert ".pick-row[hidden], .pick-node[hidden] { display: none; }" in flat


def test_note_line_and_error_state(css: str, js: str) -> None:
    """计数/错误写在框右边的一行小字里；空的时候不占位。"""

    flat = re.sub(r"\s+", " ", css)
    assert ".pick-search-note:empty { display: none; }" in flat
    assert '.pick-search[aria-invalid="true"]' in flat
    assert 'class="pick-search-note"' in js


def test_debounced_input_and_esc(js: str) -> None:
    """敲字防抖 120ms（三千行不跟着每一下都过一遍），Esc 清空。"""

    assert "pickFilterTimer = setTimeout(() => {" in js
    assert "}, 120);" in js
    assert 'ev.key !== "Escape"' in js
    assert 'box.classList.contains("pick-search")' in js


def test_dir_tick_only_touches_visible_leaves(js: str) -> None:
    """筛着的时候勾目录/勾全选只动看得见的文件——点一下全选把筛掉的也下了，是最怕的事。"""

    handler = js[js.index('detail-panel").addEventListener("change", (ev) => {'):]
    handler = handler[: handler.index("syncPickPanel();")]
    assert "pickLeaves(box.dataset.dir)" in handler
    assert "(pickState.dirs.get(box.dataset.dir) || [])" not in handler


def test_switch_job_clears_the_query(js: str) -> None:
    """换任务把筛选词清掉：上个任务的词套在新任务上，多半只画出一片空。"""

    mount = _fn(js, "mountDetail")
    assert 'pickFilter = "";' in mount


# ---------- 行为：把真函数交给 node 跑 ----------

def _run(tmp_path: Path, source: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("没有 node，跳过前端函数的行为断言")
    path = tmp_path / "probe.js"
    path.write_text(source, encoding="utf-8")
    out = subprocess.run([node, str(path)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_matcher_reads_plain_text_and_regex(tmp_path: Path, js: str) -> None:
    """留空/只有空格 = 不过滤；写 `/…/flags` 的字面量（只认首尾两个斜杠），否则按不区分大小写的子串。"""

    source = f"""
{_fn(js, "pickMatcherOf")}

const m = (q) => {{
  const got = pickMatcherOf(q);
  return {{ re: got.re ? String(got.re) : null, error: got.error }};
}};
const hit = (q, text) => {{
  const got = pickMatcherOf(q);
  return got.re ? got.re.test(text) : null;
}};

const cases = [
  ["", "a.mkv"],
  ["   ", "a.mkv"],
  ["mkv", "S01E01.MKV"],
  ["mkv", "S01E01.mp4"],
  ["S01E01", "剧集/S01E02.mkv"],
  ["^S01E0[1-2].mkv$", "S01E01.mkv"],
  ["^S01E0[1-2].mkv$", "S01E03.mkv"],
  ["/^s01e0[1-2]/i", "S01E01.mkv"],
  ["/^s01e0[1-2]/", "S01E01.mkv"],
  ["/^S01E0[1-2]/", "s01e01.mkv"],
  ["/剧集/S01/", "剧集/S01E01.mkv"],
  ["/剧集/S01/", "剧场/S01E01.mkv"],
  ["/花絮/", "幕后/花絮1.mkv"],
  ["幕后", "S01E01.mkv"],
  ["花絮", "幕后/花絮1.mkv"],
  ["/x/g", "x.mkv"],
  ["([a", "a.mkv"]
];
const rows = cases.map(([q, text]) => [q, text, hit(q, text)]);
// 带 g 的正则连测两次不该第二次变 false（lastIndex 的坑）
const g = pickMatcherOf("/x/g");
const twice = Boolean(g.re) && g.re.test("x") && g.re.test("x");
const err = m("([a");
console.log(JSON.stringify({{ rows, twice, err, blank: m(""), pad: m("  ") }}));
"""
    got = _run(tmp_path, source)
    rows = {(q, text): hit for q, text, hit in got["rows"]}

    assert got["blank"]["re"] is None and got["pad"]["re"] is None, "留空不该生成正则"
    assert rows[("", "a.mkv")] is None
    assert rows[("mkv", "S01E01.MKV")] is True, "子串默认不区分大小写"
    assert rows[("mkv", "S01E01.mp4")] is False
    assert rows[("S01E01", "剧集/S01E02.mkv")] is False
    assert rows[("^S01E0[1-2].mkv$", "S01E01.mkv")] is True, "子串里写到 ^ $ 就是按真正则跑"
    assert rows[("^S01E0[1-2].mkv$", "S01E03.mkv")] is False
    assert rows[("/^s01e0[1-2]/i", "S01E01.mkv")] is True, "字面量里写的标志照用"
    assert rows[("/^s01e0[1-2]/", "S01E01.mkv")] is False, "写了 /…/ 就照字面量来，不再自动补 i"
    assert rows[("/剧集/S01/", "剧集/S01E01.mkv")] is True, "只认首尾两个斜杠，中间的斜杠归正文"
    assert rows[("/剧集/S01/", "剧场/S01E01.mkv")] is False
    assert rows[("/花絮/", "幕后/花絮1.mkv")] is True
    assert rows[("幕后", "S01E01.mkv")] is False
    assert rows[("花絮", "幕后/花絮1.mkv")] is True
    assert rows[("/x/g", "x.mkv")] is True
    assert got["twice"] is True, "写了 g 也得连测两次都算数"
    assert got["err"]["error"], "写错了要能报出来，好描红"
    assert rows[("([a", "a.mkv")] is None, "写错了先当不过滤，别把树清空"


def test_leaves_follow_the_filter(tmp_path: Path, js: str) -> None:
    """筛选时 pickLeaves 只回看得见的叶子；不筛时原样全回。"""

    source = f"""
let pickShown = null;
const pickState = {{ dirs: new Map([
  ["", ["a/1.mkv", "a/2.mkv", "b.flac"]],
  ["a", ["a/1.mkv", "a/2.mkv"]],
]) }};
{_fn(js, "pickLeaves")}

const all = {{ "": pickLeaves(""), a: pickLeaves("a"), z: pickLeaves("z") }};
pickShown = new Set(["a/2.mkv", "b.flac"]);
const some = {{ "": pickLeaves(""), a: pickLeaves("a") }};
console.log(JSON.stringify({{ all, some }}));
"""
    got = _run(tmp_path, source)
    assert got["all"] == {"": ["a/1.mkv", "a/2.mkv", "b.flac"], "a": ["a/1.mkv", "a/2.mkv"], "z": []}
    assert got["some"] == {"": ["a/2.mkv", "b.flac"], "a": ["a/2.mkv"]}


def test_path_and_every_name_segment_are_tried(tmp_path: Path, js: str) -> None:
    """整条路径、每一级文件夹名、文件名，三样都试。

    行的 `data-file` 是 `6凡ren修👈xian传/虚天战纪/01.mp4`，人看见的却是「虚天战纪」和「01.mp4」两截：
    光拿整条路径去对 `^`，开头是上一级目录，永远对不上；只试最后一段，又漏掉中间那几级文件夹。
    """

    apply = _fn(js, "applyPickFilter")
    assert "if (hits(path)) return true;" in apply, "整条路径要先试"
    assert "pickSegs(path).some((seg) => hits(seg))" in apply, "每一段名字都得单独试"
    assert "hitRow(selfBox.dataset.dir)" in apply and "hitRow(box.dataset.file)" in apply, "目录行和文件行都得走这一条"

    got = _run(tmp_path, f"""
{_fn(js, "pickSegs")}
const cases = ["6凡ren修/虚天战纪", "6凡ren修/虚天战纪/01.mp4", "a.mkv", "", "/x/y/"];
console.log(JSON.stringify(cases.map((c) => [c, pickSegs(c)])));
""")
    assert got == [
        ["6凡ren修/虚天战纪", ["6凡ren修", "虚天战纪"]],
        ["6凡ren修/虚天战纪/01.mp4", ["6凡ren修", "虚天战纪", "01.mp4"]],
        ["a.mkv", ["a.mkv"]],
        ["", []],
        ["/x/y/", ["x", "y"]],
    ]

    rows = _run(tmp_path, f"""
{_fn(js, "pickMatcherOf")}
{_fn(js, "pickSegs")}
const hit = (re, path) => Boolean(re.test(path) || pickSegs(path).some((seg) => re.test(seg)));
const cases = [
  ["^虚天战纪", "6凡ren修/虚天战纪"],
  ["^虚天战纪", "6凡ren修/虚天战纪/01.mp4"],
  ["^01", "6凡ren修/虚天战纪/01.mp4"],
  ["^第2季", "剧/第2季/03.mkv"],
  ["（上）$", "剧/第1季/花絮（上）"],
  ["^6凡", "6凡ren修/虚天战纪/01.mp4"],
  ["^03", "剧/第1季/03.mkv"],
];
console.log(JSON.stringify(cases.map(([q, p]) => [q, p, hit(pickMatcherOf(q).re, p)])));
""")
    assert [r[2] for r in rows] == [True, True, True, True, True, True, True], rows

    miss = _run(tmp_path, f"""
{_fn(js, "pickMatcherOf")}
{_fn(js, "pickSegs")}
const re = pickMatcherOf("^01").re;
const path = "6凡ren修/虚天战纪/02.mp4";
console.log(JSON.stringify([re.test(path), pickSegs(path).some((seg) => re.test(seg))]));
""")
    assert miss == [False, False]


def test_no_backtick_in_the_toolbar_markup(js: str) -> None:
    """工具条那段 HTML 是 `panel.innerHTML = \`` 模板串的一部分，里面不许有反引号。

    给 title 顺手包一层 ``^虚天战纪``，先闭合了模板串，中间的 `^虚天战纪` 于是变成表达式——
    `^` 恰好是异或，语法居然还合法，node --check 一声不响；接着下一个反引号又开一模板，
    整串 HTML 从此错位，只有浏览器里才炸成「读取任务失败：虚天战纪 is not defined」。要强调就用「」。
    """

    start = js.index('<div class="pick-tools">')
    end = js.index('<div class="pick-tree">', start)
    chunk = js[start:end]
    assert "pick-search" in chunk and "清空" in chunk, "切出来的不是工具条那段？"
    if "`" in chunk:
        bad = next(l.strip() for l in chunk.splitlines() if "`" in l)
        raise AssertionError(f"工具条 HTML 里出现了反引号：{bad[:100]}")


def test_inline_script_parses(tmp_path: Path, js: str) -> None:
    """内联脚本得是合法 JS：`mountDetail` 的 innerHTML 是模板字符串.

    在属性里顺手写一个反引号（比如给 title 加 ``^虚天战纪``），模板串当场断开，
    整段脚本变成语法错误——页面不报 JS 错，只写「读取任务失败：xxx is not defined」，
    看着像接口挂了。静态断言看不出这种问题，只有真的让 node 解析一遍才发现。
    """

    node = shutil.which("node")
    if not node:
        pytest.skip("没装 node，跳过语法检查")
    blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", js, re.S)
    assert blocks, "index.html 里一段内联脚本都没找到？"
    for i, body in enumerate(blocks, 1):
        path = tmp_path / f"inline-{i}.js"
        path.write_text(body, encoding="utf-8")
        run = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        assert run.returncode == 0, f"第 {i} 段内联脚本语法错：{run.stderr[:800]}"
