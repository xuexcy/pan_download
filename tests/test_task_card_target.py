"""左侧任务卡要写明「这条任务交给哪套 aria2、文件落到哪个目录」。

以前这两样只在详情头（`aria2(飞牛)`）和它的 title 里，列表上完全看不出来，
要看一条任务下到哪台机器的哪个目录，得先点开它。这里守四件事：

1. `renderTasks` 里真的画了 suite 与目录两格（不再是只画名字/进度/条）；
2. 目录是从 `job.dest` 去掉最后一段任务名得来的——任务名上面那行已经写了，不重复；
   套件没配 `dest_dir` 时后端给的是 `…/任务名`，这时宁可不写，也别摆一个 `…` 当目录；
3. 绝对路径的开头 `/` 不能丢（`/vol2 › …` 才不会看着像相对路径）；
4. CSS 得有对应三格，否则文字会挤成一条、或者目录不省略。

和 `test_detail_render.py` 一样是静态断言：内联脚本是纯文本，不用起服务。

功能还没做（见 `docs/todo.md` 的「任务卡：套件与落盘目录」），整个文件暂时 `xfail`；
做得差不多时 strict 会让它变成 XPASS，那时把这个标记删掉就行。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.xfail(strict=True, reason="任务卡上的「套件 / 落盘目录」两格还没做（docs/todo.md）")

WEB = Path(__file__).resolve().parents[1] / "src" / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
CSS = (WEB / "app.css").read_text(encoding="utf-8")


def _arrow(name: str) -> str:
    """取出 `const name = (...) => { … };` 整块。"""
    hit = re.search(r"const " + name + r" = \(.*?\) => \{\n", HTML)
    assert hit, f"没找到 const {name}"
    end = HTML.index("\n};\n", hit.end())
    return HTML[hit.start():end]


def test_card_shows_suite_and_dest_dir():
    """任务卡上要能直接看到套件名和落盘目录，不用点开详情。"""
    cards = _arrow("renderTasks")
    assert 'class="task-line task-target"' in cards, "card 上少了套件/目录那一行"
    assert "job.aria2" in cards, "套件名得画出来"
    assert "<b>${esc(job.aria2)}</b>" in cards, "套件名要能一眼看到（加粗），不是一句灰话"
    assert "aria2${job.aria2 ?" in cards, "套件名接在 aria2 后面写"
    assert '" 未指定"' in cards, "没有套件的任务要明说，别留个空位让人猜"
    assert "task-dest" in cards and "jobDestDir(job)" in cards, "目录格没画"
    # 目录外面套一层 title，省略掉的那截还能悬停看全
    assert 'title="文件落在这里：' in cards


def test_dest_dir_drops_the_task_name_and_keeps_absolute_prefix():
    """`job.dest` = 套件目录 + 任务名；卡上只写目录，且绝对路径的 `/` 不许丢。"""
    dest_dir = _arrow("jobDestDir")
    assert 'dest.lastIndexOf("/")' in dest_dir, "目录 = dest 去掉最后一段"
    assert 'dir === "…" ? "" : dir' in dest_dir, "后端只给了 `…/任务名` 时没有真目录可说，返回空串"

    elide = re.search(r"const elideDir = \(dir, max = 30\) =>\n.*?\n\n", HTML, flags=re.S)
    assert elide, "没找到 elideDir"
    assert 'startsWith("/") ? "/" : ""' in elide.group(0), "绝对路径开头的 `/` 不能被 elidePath 吃掉"


def test_card_target_line_has_css():
    """三格各自的样式：整行左对齐、目录省略、套件名不被压缩、未指定用警示色。"""
    for rule in (
        r"\.task-target \{[^}]*justify-content: flex-start",
        r"\.task-target > \.task-suite \{[^}]*flex: none",
        r"\.task-target > \.task-suite\.warn",
        r"\.task-target > \.task-dest \{[^}]*text-overflow: ellipsis",
    ):
        assert re.search(rule, CSS, flags=re.S), f"app.css 少了：{rule}"
