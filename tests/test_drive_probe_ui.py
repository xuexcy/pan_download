"""网盘页拆成两块以后，两个"测一下"的按钮各自的位置和说辞。

踩过的真事（两次）：
1. 按钮一个叫「体检」一个叫「测试直连」，用户看不出区别——「体检」两个字完全没说
   它测的是 OpenList 那条取链路（不需要 Cookie）。
2. Cookie 本来就不属于 OpenList 的挂载配置，却和挂载设置挤在同一个弹窗里，
   于是「这块是 OpenList 的，那块是我自己的」完全看不出来。

所以钉住：顶栏叫「网盘」；① OpenList 挂载只读、里面不出现 Cookie；
② 网盘账号一行一个挂载，Cookie / 直连 / 单批都在这儿；两个按钮都写「取直链」并
各自说明走哪条路；没有直连适配器的盘「测试取直链」是禁用的，不是点了才说废话。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "src" / "web"
PAGES = ("index.html", "drives.html", "settings.html", "logs.html")


def drives() -> str:
    return (WEB / "drives.html").read_text(encoding="utf-8")


def test_nav_says_netdisk_not_openlist():
    for name in PAGES:
        html = (WEB / name).read_text(encoding="utf-8")
        assert 'href="/drives"' in html, name
        assert ">网盘</a>" in html, f"{name} 的顶栏还写着 OpenList"
        assert ">OpenList</a>" not in html, name


def test_page_is_split_into_two_sections():
    html = drives()
    # 两块各一个标题，不带编号（用户明确要求去掉 ①②）
    # 第一块标题栏第一行就是当前路径（根上是「OpenList」），不再另起「OpenList 挂载」标题行
    assert '<h2 class="ol-path"><span class="crumbs" id="crumbs">' in html
    assert '<h2><span data-label="mount">OpenList 挂载</span></h2>' not in html, "标题行不再叫「OpenList 挂载」"
    # 页面上不再有只说「OpenList 挂载」的标签：一律是「OpenList 挂载目录」
    assert 'data-label="mount"' not in html
    assert "<h2>网盘账号" in html
    assert "①" not in html and "②" not in html
    assert 'id="accounts"' in html
    # 账号那一块一行一个挂载：渲染的是 rows（下载池里的盘），不是另一个来源
    assert "rows.map(acctRow)" in html
    assert "const acctRow = (r) =>" in html
    assert 'data-key="${esc(r.key)}"' in html


def test_both_sections_can_add():
    html = drives()
    # 挂载能加：按钮长在「OpenList 挂载」这一块的标题栏里，不在两块外面
    assert 'id="btn-add-drive"' in html and 'id="add-drive-form"' in html
    at = html.index('id="btn-add-drive"')
    assert html.index('<h2 class="ol-path">') < at < html.index("<h2>网盘账号"), "加挂载的按钮属于第一块"
    assert at < html.index('id="btn-refresh"'), "与「重新读容量」同一排"
    # 当前路径就在标题栏这一行里，排在「重新读容量」前面，不再单独占一行
    assert html.index('id="crumbs"') < at < html.index('id="btn-refresh"')
    assert "ol-navrow" not in html, "面包屑不再自己占一行"
    # 账号也能加：自己一个按钮 + 自己的弹窗
    assert 'id="btn-add-acct"' in html and ">+</button>" in html
    assert 'id="acct-dialog"' in html
    for name in ("acct-mount", "acct-cookie", "acct-route", "acct-save"):
        assert f'id="{name}"' in html, name
    # 网盘类型不给选：一个挂载挂的是什么盘是固定的，只读展示
    assert '<select id="acct-provider">' not in html
    assert '<input type="hidden" id="acct-provider" />' in html
    assert 'id="acct-provider-text"' in html
    assert 'document.getElementById("acct-mount").addEventListener("change"' in html
    # 挂在某个挂载上：没进池的保存时一起加进来
    assert "const saveAcctDialog = async () =>" in html
    assert "我已" not in html
    assert "autoKey(mount, provider)" in html
    # 添加表单只要「选哪个挂载」一项：取文件方式（转存/直读）已整个删掉
    assert 'id="f-mode"' not in html and "取文件方式" not in html


def test_accounts_table_says_whether_a_share_has_to_be_transferred():
    """这块表是「处理分享链接的账号」，所以每行要能看出这家的分享要不要先转存。

    转存会占这块盘的空间，用户得先知道；还没接的盘补一句「还没接」，别让人
    以为现在粘链接就能下。还没确认的写「待确认」，不许替它答。
    """

    html = drives()
    assert ">分享文件</th>" in html
    assert 'colspan="7"' in html
    assert "const shareCell = (r) =>" in html
    assert "r.share_transfer === true" in html
    assert "r.share_supported" in html and "（还没接）" in html
    assert "需要转存" in html and "待确认" in html


def test_accounts_block_hides_inside_a_mount():
    html = drives()
    # 点进某个挂载的目录后，只看文件：账号那整块收起来
    assert 'document.querySelector(".ol-acct").classList.toggle("hidden", Boolean(path));' in html


def test_mount_section_does_not_ask_for_cookie():
    html = drives()
    # 挂载设置弹窗里不再有 Cookie / 直连的输入
    assert 'id="dlg-cookie"' not in html
    assert 'id="dlg-direct"' not in html
    assert 'id="dlg-quark-btn"' not in html


def test_buttons_say_which_path_and_end_with_link():
    html = drives()
    assert ">测试 OpenList 取直链</button>" in html
    # 「测试取直链」只在弹窗里保留一个，行内按钮已删（弹窗那个能测未保存的输入）
    assert 'id="cookie-test"' in html
    assert ">测试取直链</button>" in html
    assert 'data-acct="test"' not in html
    assert "const probeDirectSaved" not in html
    assert ">体检</button>" not in html
    assert ">测试直连</button>" not in html


def test_buttons_carry_a_one_line_explainer():
    html = drives()
    assert 'id="dlg-probe-help"' in html
    assert "不需要 Cookie" in html             # OpenList 那条
    assert "不经过 OpenList" in html            # Cookie 那条（按钮 title 与结果提示里都有）
    # 用户要求把那两段长说明删掉：块头只留标题，别再自言自语
    assert 'id="acct-hint"' not in html
    assert "Cookie 留空 = 借 OpenList 同挂载那条存储里配好的" not in html
    assert "这些是 OpenList 里已经挂好的目录" not in html


def test_results_say_which_path_was_used():
    html = drives()
    assert "<b>走 OpenList 取链</b>" in html
    assert "走 OpenList 取链</b>失败" in html
    # 行内「测试取直链」的旧通知文案已随按钮删除
    assert "用${esc(label)}直连</b>" in html


def test_share_mode_is_gone_entirely():
    """转存还没做，分享链接处理方式这个选择先整个清掉，别留着骗人。"""
    html = drives()
    assert 'id="dlg-mode"' not in html, "挂载齿轮里不该有分享链接处理方式"
    assert 'id="cookie-mode"' not in html, "账号齿轮里也不该有了"
    assert "分享链接处理方式" not in html
    assert "转存到我的盘" not in html
    # 单批上限整个删掉了（按字节卡反而更慢，见 docs/todo.md「还没遇到相关问题」）
    assert 'id="cookie-batch"' not in html and 'id="dlg-batch"' not in html
    assert "单批上限" not in html
    # 直链方式和分享链接处理方式一样是下拉选项，不是单选组
    assert 'id="cookie-route"' in html and "<select id=\"cookie-route\">" in html
    assert 'id="cookie-route-openlist"' not in html and 'id="cookie-route-direct"' not in html
    # 两个齿轮里都能把这块盘从池里移除（挂载齿轮原来没有，用户要求补上）；标签统一写「移除」
    assert 'id="dlg-remove"' in html and 'id="cookie-remove"' in html
    assert "移除这个盘" not in html


def test_credential_cell_says_what_each_provider_actually_uses():
    html = drives()
    # 每种盘只说它真正会用到的那样东西：夸克是 Cookie，阿里云盘是 refresh_token，别的还没接。
    assert "const credCell = (r) =>" in html
    assert "已登录（Cookie）" in html and "未登录" in html and "还没接" in html
    assert "已登录（refresh_token）" in html
    assert "<th>凭据</th>" in html and "<th>Cookie</th>" not in html
    assert "cookie_from" not in html, "借 OpenList Cookie 那条路已经删了"
    assert "借 OpenList" not in html
    assert "字符" not in html, "凭据那格不报长度"
    assert "cookie_len" not in html
    # 后端得真的给出这两个字段
    routes = (WEB.parent / "server" / "pandl" / "web" / "drives_routes.py").read_text(encoding="utf-8")
    assert '"has_cookie": bool(drive.cookie),' in routes
    assert '"has_refresh_token": bool(drive.refresh_token),' in routes


def test_dialog_cookie_probe_takes_the_unsaved_cookie_without_hitting_openlist():
    html = drives()
    assert "const testCookieInDialog = async () =>" in html
    assert 'cookie: document.getElementById("cookie-text").value.trim()' in html
    assert "refresh_token: document.getElementById(\"cookie-refresh-token\").value.trim()" in html
    assert "/probe-direct`, {" in html
    assert "用${esc(label)}直连" in html

def test_aliyun_qr_login_lives_in_the_account_dialog():
    """阿里云盘扫码登录：入口在「网盘账号」的弹窗里，扫完填 refresh_token（不是 Cookie）。"""

    HTML = drives()
    assert 'id="cookie-aliyun-start"' in HTML
    assert "扫码登录" in HTML
    assert 'id="cookie-refresh-token"' in HTML
    assert "refresh_token" in HTML
    # 字段各管一种盘：夸克看 Cookie、阿里云盘看 refresh_token（其余盘没有凭据字段，也就没有那行提示）
    assert 'class="aliyun-only"' in HTML and 'class="quark-only"' in HTML
    assert "other-only" not in HTML
    assert "const aliyunRow = provider === \"aliyun\";" in HTML
    assert "const quarkRow = provider === \"quark\";" in HTML
    # 扫完是去 claim 拿 refresh_token，而不是往 Cookie 格子里塞
    assert "/api/netdisk/login/aliyun/" in HTML
    assert "claimAliyun" in HTML
    assert "document.getElementById(\"cookie-refresh-token\").value = got.refresh_token" in HTML
    # 关弹窗要把没确认的会话作废
    assert "stopAliyunPoll()" in HTML


def test_direct_probe_button_follows_the_backend_flags():
    html = drives()
    assert 'probeBtn.classList.toggle("hidden", !row.probe_supported);' in html
    assert "probeBtn.textContent = row.probe_label" in html
    assert "已经登录（扫码会话" not in html
    assert "access_token</code> 直接用来建会话" in html
