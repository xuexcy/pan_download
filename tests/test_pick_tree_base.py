import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "src/web/index.html").read_text()
CSS = (ROOT / "src/web/app.css").read_text()


def _fn(name: str) -> str:
    hit = re.search(rf"const {name} = \(.*?\n\}};", HTML, re.S)
    assert hit, f"没找到 {name}"
    return hit.group(0)


def test_tree_roots_at_the_common_parent_of_the_selection():
    assert "const base = pickBase(source, job);" in HTML
    assert "buildPickTree(rooted, pickState.baseOpen ? \"\" : base)" in HTML
    assert 'data-pick="base"' in HTML
    assert ".pick-base {" in CSS


def test_top_bar_elides_long_mount_paths():
    assert "const elidePath = (text, max = 44)" in HTML
    assert "elidePath((job.subpath || \"\").replace(" in HTML


def test_pick_base_and_elide_path_behave():
    node = shutil.which("node")
    if not node:
        pytest.skip("没装 node")
    script = """
%s
%s
const jobs = [
  ["one file", ["影视/儿童-纪录片/斑马百科/自然科学 7季/斑马百科-昆虫 12集/01.什么是昆虫.mp4"], "影视/儿童-纪录片/斑马百科/自然科学 7季/斑马百科-昆虫 12集"],
  ["same dir", ["影视/a.mkv", "影视/b.mkv"], "影视"],
  ["two tops", ["影视/a.mkv", "音乐/b.flac"], ""],
  ["share", ["S01E01.mkv"], ""],
];
const out = jobs.map(([name, paths, want]) => {
  const entries = paths.map((rel_path) => ({rel_path, status: "pending"}));
  const got = pickBase(entries, {share_id: name === "share" ? "abc" : "", mount: "/m"});
  return {name, got, want, ok: got === want};
});
out.push({name: "elide short", ok: elidePath("影视/a.mkv") === "影视 › a.mkv"});
out.push({name: "elide long", ok: elidePath("影视/儿童-纪录片/斑马百科/自然科学 7季/斑马百科-昆虫 12集/01.什么是昆虫.mp4").includes("…")});
console.log(JSON.stringify(out));
""" % (_fn("pickBase"), _fn("elidePath"))
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    rows = json.loads(res.stdout)
    bad = [row for row in rows if not row["ok"]]
    assert not bad, bad


def test_tree_has_a_select_all_root_row():
    """分享链接有多个顶级目录时，树顶要有一行「全部文件」：勾一次 = 全选，不用一个目录点一次。"""
    assert "const pickRootHtml = (tree)" in HTML
    assert 'data-dir=""' in HTML
    # 根的 data-dir 是空串：不能拿 dataset.dir 的真假判断，否则点根那一行什么都不发生
    assert 'hasAttribute("data-dir")' in HTML
    # 根也要登记进 dirs（空串 key）：「全部文件」那一行的叶子全靠它
    assert "dirs.set(node.path, leaves);" in HTML
    # 根不能被顺手折起来：closed 只收非空路径（目录自己默认全折叠，见 test_pick_filter）
    assert "filter((path) => path)" in HTML and "openTop" not in HTML
    assert ".pick-row-root {" in CSS


def test_root_row_renders_every_top_level_dir_under_one_checkbox():
    node = shutil.which("node")
    if not node:
        pytest.skip("没装 node")
    script = """
%s
%s
%s
const ADDABLE = ["skipped", "deleted", "missing"];
const pickState = { mode: "pick", closed: new Set() };
const esc = (s) => String(s);
const fmtBytes = (n) => `${n} B`;
const tree = {
  dir: true, path: "", name: "", size: 100, count: 3,
  children: [
    { dir: true, path: "第1季音频", name: "第1季音频", size: 40, count: 1, children: [],
      files: [{ path: "第1季音频/1.mp3", name: "1.mp3", size: 40, status: "pending" }] },
    { dir: true, path: "Season 1", name: "Season 1", size: 60, count: 2, children: [],
      files: [{ path: "Season 1/1.mp4", name: "1.mp4", size: 30, status: "pending" },
              { path: "Season 1/2.mp4", name: "2.mp4", size: 30, status: "pending" }] },
  ],
  files: [],
};
const html = pickRootHtml(tree);
const out = {
  oneCheckbox: html.includes('data-dir=""'),
  label: html.includes("全部文件"),
  summary: html.includes("2 个目录") && html.includes("3 个文件"),
  bothDirs: html.includes('data-dir="第1季音频"') && html.includes('data-dir="Season 1"'),
  childrenIndented: html.includes('--depth:1') && html.includes('data-file="Season 1/2.mp4"'),
};
console.log(JSON.stringify(out));
""" % (_fn("pickFileHtml"), _fn("pickDirHtml"), _fn("pickRootHtml"))
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert all(json.loads(res.stdout).values()), res.stdout
