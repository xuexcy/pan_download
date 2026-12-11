"""配色：两套主题的变量必须对齐，规则里不许写死颜色。

这些是静态断言——`app.css` / `theme.js` / 五个页面的 head 都是纯文本，不需要起服务。
它们守的是三件容易被改坏的事：

1. 浅色那组声明在 CSS 里出现了两次（手动选浅色 + 跟随系统），两处必须一模一样；
2. 规则区不许出现十六进制色或 rgba()，否则那个角落在另一套主题下会留在原色上；
3. 每个页面都得在 head 里加载 theme.js（登录页没有 common.js，也得有配色）。
"""

from __future__ import annotations

import re
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "src" / "web"
# 注释里会写 `#05a2c2`、`rgb(var(--x-rgb) / .16)` 这类例子，先剔掉再分析
CSS = re.sub(r"/\*.*?\*/", "", (WEB / "app.css").read_text(encoding="utf-8"), flags=re.S)
THEME_JS = (WEB / "theme.js").read_text(encoding="utf-8")
PAGES = ("index.html", "drives.html", "settings.html", "logs.html", "login.html")


def _body(text: str, open_brace: int) -> str:
    """从 `{` 的位置往后取配对的声明体。"""
    depth = 0
    for i in range(open_brace, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1:i]
    raise AssertionError("括号没配平")


def _rule(text: str, selector: str) -> tuple[str, int]:
    """取出某个选择器的声明体，以及这个块结束后的位置（用来划分"变量区"和"规则区"）。"""
    hit = re.search(re.escape(selector) + r"\s*\{", text)
    assert hit, f"没找到 {selector}"
    body = _body(text, hit.end() - 1)
    return body, hit.end() + len(body) + 1


def _decls(block: str) -> dict[str, str]:
    return {
        m.group(1): " ".join(m.group(2).split())
        for m in re.finditer(r"(--[\w-]+)\s*:\s*([^;]+);", block)
    }


def _light_blocks() -> tuple[str, str]:
    """两条浅色声明：手动选的（属性选择器）与跟随系统的（媒体查询）。"""
    attr, _ = _rule(CSS, ':root[data-theme="light"]')
    media, _ = _rule(CSS, ':root:not([data-theme="dark"])')
    return attr, media


def test_light_palette_defined_twice_and_identical():
    """两处浅色声明必须逐条一致：CSS 没法复用，靠这个测试盯着。"""
    attr, media = _light_blocks()
    assert _decls(attr) == _decls(media)
    # 变量之外的 color-scheme 也要一起在（原生滚动条/下拉框跟着变）
    assert "color-scheme: light" in attr and "color-scheme: light" in media


def test_dark_palette_covers_light_and_sets_color_scheme():
    dark_body, _ = _rule(CSS, ":root")
    dark = _decls(dark_body)
    light = _decls(_light_blocks()[0])
    assert "color-scheme: dark" in dark_body
    # 浅色可以少定义（--on-accent / --radius / --topbar-h 由暗色继承），但不能冒出暗色没有的变量
    assert set(light) <= set(dark)
    # 两套主题都该有这几组核心变量，缺一个就会在某个主题下取到空值
    for name in ("--bg", "--panel", "--text", "--muted", "--line", "--accent", "--accent-rgb"):
        assert name in light, name


def test_no_hardcoded_colour_outside_the_palette():
    """规则区只许用 var(--x)；写死颜色会在另一套主题下留在原色上。"""
    _, media_end = _rule(CSS, ':root:not([data-theme="dark"])')
    rules = CSS[media_end:]
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", rules), "规则区里有十六进制色"
    # rgb(var(--accent-rgb) / .12) 是允许的写法：颜色仍由变量给，只是拆成三元组配透明度
    assert not re.search(r"\brgba?\((?!\s*var\()", rules), "规则区里有 rgba()/rgb() 字面量"


def test_every_var_used_is_defined():
    """`var(--x)` 里的 x 必须在暗色那组里定义（注释里的例子不算）。"""
    dark = _decls(_rule(CSS, ":root")[0])
    used = set(re.findall(r"var\((--[\w-]+)", CSS))
    assert used - set(dark) == set()


def test_pages_load_theme_js_and_declare_both_schemes():
    for name in PAGES:
        html = (WEB / name).read_text(encoding="utf-8")
        assert '<script src="/static/theme.js"></script>' in html, name
        assert '<meta name="color-scheme" content="dark light" />' in html, name
        for scheme in ("dark", "light"):
            assert f'media="(prefers-color-scheme: {scheme})"' in html, (name, scheme)


def test_theme_key_lives_in_one_place():
    """选择存哪一格只由 theme.js 说，common.js 只走 window.pandlTheme。"""
    assert THEME_JS.count('"pandl.theme"') == 1
    assert "pandl.theme" not in (WEB / "common.js").read_text(encoding="utf-8")
    # 跟随系统时不许写 data-theme：CSS 的媒体查询才是那一路的来源
    assert 'delete document.documentElement.dataset.theme' in THEME_JS


def test_three_content_pages_share_one_content_width():
    """网盘 / 设置 / 记录三页的正文区必须同宽，卡片左右边界才对得齐。

    宽度写死在两处（`.drives-wrap` 与 `.settings-wrap, .logs-wrap`），改一处忘了另一处，
    就会出现"这三页没占满、那页占满"的观感，光看代码看不出来。
    """
    assert ".drives-wrap { max-width: 1320px;" in CSS
    m = re.search(r"\.settings-wrap, \.logs-wrap \{\s*max-width: ([0-9.]+px)", CSS)
    assert m, "设置/记录页的正文区宽度没写在一处"
    assert m.group(1) == "1320px"
