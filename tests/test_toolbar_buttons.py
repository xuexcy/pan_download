"""任务页不再有「刷新」「推进一次」：刷新交给 3 秒轮询，推进一次挪到设置页当调试阀。

为什么删「刷新」：页面本来就每 3 秒拉一次 `/api/overview`，切回前台还会立刻补一次；
一个只会把下一次轮询提前 0～3 秒的按钮，占着工具栏只会让"全局动作"和"选中任务的动作"混在一起。

为什么留「推进一次」：它是排障阀（改完设置想立刻生效、轮询间隔调大了不想等、
排查"这个文件为什么还没提交"）。但它是**给人按的**——agent 侧的等价物是
`curl -X POST /api/tick`，不需要 UI。所以它留在设置页 →「任务池」，并写清这是调试。
"""

from __future__ import annotations

from pathlib import Path

from test_job_merge import client  # noqa: F401  复用假 OpenList 的 client fixture

WEB = Path(__file__).resolve().parents[1] / "src" / "web"


def test_task_page_has_no_global_buttons():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="btn-refresh"' not in html, "任务页不该再有全局「刷新」"
    assert 'id="btn-tick"' not in html, "任务页不该再有「推进一次」"
    assert "推进一次" not in html
    assert "rail-actions" not in html


def test_settings_page_keeps_the_debug_tick():
    html = (WEB / "settings.html").read_text(encoding="utf-8")
    assert 'id="btn-tick"' in html
    assert "调试" in html, "得说清这不是日常操作"
    assert 'api("/api/tick"' in html
    assert "disabled = false" in html, "跑完要恢复可点，否则一次失败就再也按不动"


def test_rail_actions_style_is_gone():
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert ".rail-actions" not in css


def test_tick_endpoint_still_runs_a_round(client):
    resp = client.post("/api/tick", json={})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"ok": True}
