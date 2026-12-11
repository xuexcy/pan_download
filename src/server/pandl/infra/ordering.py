"""下载顺序：按完整相对路径逐段比较（先目录，再文件名）。

以前的顺序是 `entries` 表自己排的 `size ASC, created_at ASC`——**小文件先下**。
一批剧集大小不一样，于是真实表现成一会儿这个目录下一集、一会儿那个目录下一集，
用户看到的就是「没有顺序」。`quark_auto_download` 里一直是按完整路径排的
（`file_api.full_path_sort_key()`：`tuple(part.casefold() for part in path.split("/"))`），
这里照同一套语义实现，两边行为对齐。

分段比较而不是整串比较：「影片/a/01.mkv」与「影片2/b.mkv」按段比是 a < 2，
按整串比 '/' 也小于 '2'，结果一样；但「影片/a」与「影片/a-b」这类用整串比会把
目录当成文件名的一部分，分段比才是「先把一个目录下完」的语义。
"""

from __future__ import annotations

from typing import Any, Iterable


def path_sort_key(rel_path: str) -> tuple[str, ...]:
    """把相对路径变成可比较的元组：`s01/e01.mkv` → `("s01", "e01.mkv")`。"""
    raw = str(rel_path or "").replace("\\", "/").strip("/")
    return tuple(part.casefold() for part in raw.split("/") if part not in ("", "."))


def in_path_order(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `rel_path` 排好的条目列表；路径相同（理论上不会有）时用 id 兜底，保证稳定。"""
    return sorted(
        entries,
        key=lambda entry: (path_sort_key(entry.get("rel_path", "")), str(entry.get("id", ""))),
    )
