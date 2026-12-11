"""网盘页「直链方式」那一格：说清是谁给直链，别把它和「流量过不过 OpenList」混成一个。

历史坑：添加账号那个弹窗把「直连」写死成只给夸克，阿里云盘在那边选了也会被悄悄改回
OpenList；选项文案又叫「走 OpenList 流量」，容易让人以为流量真的经过 OpenList。
"""

from __future__ import annotations

from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "src" / "web" / "drives.html").read_text(encoding="utf-8")


def test_both_dialogs_offer_the_same_two_routes():
    assert HTML.count('id="cookie-route"') == 1
    assert HTML.count('id="acct-route"') == 1
    for select in ("cookie", "acct"):
        head = HTML.split(f'id="{select}-route"', 1)[1][:260]
        assert ">OpenList</option>" in head, f"{select}-route 少了 OpenList"
        assert ">本项目</option>" in head, f"{select}-route 少了 本项目"


def test_direct_providers_comes_from_the_backend():
    assert "const directProviders = () =>" in HTML
    assert "r.direct_supported" in HTML
    sync = HTML.split("const syncAcctDirect = () => {", 1)[1].split("};", 1)[0]
    save = HTML.split("const saveAcctDialog = async () => {", 1)[1].split("\n};", 1)[0]
    assert "directProviders().has(acctProvider())" in sync, "名单由后端 direct_supported 决定，别写死"
    assert "directProviders().has(provider)" in save, "保存时也别写死"
    assert "DIRECT_PROVIDERS" not in HTML, "写死的名单会和 providers.py 漂开"


def test_table_cell_uses_the_new_wording():
    assert 'r.direct ? "本项目" : "OpenList"' in HTML
    assert "给直链" not in HTML, "值只写提供方，别再带「给直链」"


def test_every_direct_capable_provider_can_pick_the_direct_route():
    from pandl.api import providers

    for provider in ("quark", "tianyi", "mobile"):
        assert providers.supports_direct(provider), provider
    assert not providers.supports_direct("aliyun"), "阿里 2026-12-01 起不开放这一档"
    assert "视频" in providers.direct_reason("aliyun"), "拒的时候要说得清为什么"


def test_openlist_web_proxy_has_its_own_column():
    head = HTML.split('<tbody id="accounts">', 1)[0].split("<thead>", 1)[1]
    assert ">Web 代理</th>" in head, "代理要单独一列，别塞进直链方式"
    assert head.count("<th") == 7
    assert '<td colspan="7"' in HTML
    cell = HTML.split("const proxyCell = (r) => {", 1)[1].split("};", 1)[0]
    assert "r.web_proxy" in cell and "开" in cell and "关" in cell
    row = HTML.split("const acctRow = (r) => `", 1)[1].split("`;", 1)[0]
    assert "proxyCell(r)" in row and "routeCell(r)" in row
    route = HTML.split("const routeCell = (r) => {", 1)[1].split("};", 1)[0]
    assert "proxyPill" not in route, "直链方式那一格不再兼着说代理"


def test_openlist_mounts_table_has_the_same_proxy_column():
    head = HTML.split("const headHtml = (atRoot) => atRoot", 1)[1].split(": `<tr>", 1)[0]
    assert ">Web 代理</th>" in head, "挂载那张表也要单独一列"
    assert "<th class=\"num\">容量</span></th>" in head or "容量</span>" in head
    row = HTML.split("const driveRow = (r) => `", 1)[1].split("`;", 1)[0]
    assert "proxyCell(r)" in row
    assert "proxyPill" not in HTML, "胶囊那个写法已经换成独立列了"
    assert '<tbody id="files"><tr><td colspan="6"' in HTML

def test_share_root_is_offered_on_every_drive():
    """转存目录是项目侧的设置，四块盘共用一份；分享还没接的盘也先露出来。"""
    assert '<dt class="share-only">转存目录</dt>' in HTML
    assert "const shareRow = true;" in HTML
