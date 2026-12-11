"""字节 → 「GB」的唯一换算口径：一律按 1024，和 OpenList 网页对上账。

踩过的真事（2026-12-02，用户当场报）：同一块盘两个页面两个数。
天翼个人云 `32212254720` 字节，OpenList 网页写「30 GB」，我们按 1e9 除显示成
「32.2 GB」；阿里 `112742891520` 显示成「112.7 GB」（实际 105 GiB）；飞牛 vol2
`1019001438208` 显示成「1019.0 GB」（实际 949 GiB）。

根因是云盘报的总量本身就是 1024 的整数倍（105 GiB / 30 GiB / 10 GiB），而 OpenList
前端 `formatBytes(bytes, 2)` 的基数也是 1024，所以它显示得整齐；我们这边用 1e9
就全部偏大 7.4%。前端 `fmtBytes`（common.js）早就是 1024，只有后端这几处 ÷1e9，
同一个页面里「文件大小」和「容量」两套口径。

结论：凡是写「GB」的地方都走这里，别再各写各的 `/ 1e9`。但**页面上的容量格不要用这里**：
先化成 GB 再由前端拼字符串会二次取整（74,448,896 字节 → 0.1 GB → 「102 MB」，真值是 71.00 MB；
夸克 10,81 MB 更会印成「0 B」）。接口只交字节，页面统一 `fmtBytes(x, 2)`；
`gb()` / `gb_text()` 留给日志消息和 `DriveCapacity.total_gb` 这种"人就扫一眼"的地方。
"""

from __future__ import annotations

GB = 1024 ** 3


def gb(num_bytes: object, digits: int = 1) -> float:
    """字节 → GB（1024 口径）。默认一位小数，够日志用；页面别用它排版。"""

    try:
        value = float(num_bytes or 0)
    except (TypeError, ValueError):
        value = 0.0
    return round(value / GB, digits)


def gb_text(num_bytes: object, digits: int = 2) -> str:
    """给日志/提示用的一行字：「1.28 GB」。"""

    return f"{gb(num_bytes, digits):.{digits}f} GB"
