"""下载顺序：按完整相对路径（目录逐层、再文件名）排，不按文件大小。

`quark_auto_download` 一直是这么排的（`file_api.full_path_sort_key()`），本项目以前是
`entries` 表里 `ORDER BY size ASC`——小文件先下，一批剧集就变成「一会儿这个目录、
一会儿那个目录」。这里把语义钉住。
"""

from __future__ import annotations

from pandl.infra.ordering import in_path_order, path_sort_key


def test_paths_sort_by_directory_then_file_name():
    paths = [
        "影片/b/02.mkv",
        "影片/a/02.mkv",
        "影片/b/01.mkv",
        "影片/a/01.mkv",
        "影片/预告.mkv",
    ]
    # 根上的文件和子目录按名字一起比（'a' < '预'），所以「预告.mkv」排在 a、b 之后；
    # 关键是同目录的文件连在一起，不会 a/01 → b/01 → a/02 这样跳
    assert sorted(paths, key=path_sort_key) == [
        "影片/a/01.mkv",
        "影片/a/02.mkv",
        "影片/b/01.mkv",
        "影片/b/02.mkv",
        "影片/预告.mkv",
    ]


def test_a_directory_is_finished_before_the_next_one():
    """a/ 下最后一个文件要排在 b/ 第一个文件之前——不是按文件名全表排。"""

    paths = ["b/01.mkv", "a/09.mkv", "a/01.mkv", "b/00.mkv"]
    assert sorted(paths, key=path_sort_key) == ["a/01.mkv", "a/09.mkv", "b/00.mkv", "b/01.mkv"]


def test_sorting_ignores_case_and_leading_slashes():
    assert path_sort_key("/影片/A/01.MKV") == path_sort_key("影片/a/01.mkv")
    assert path_sort_key("影片\\a\\01.mkv") == ("影片", "a", "01.mkv")
    assert path_sort_key("") == ()


def test_in_path_order_sorts_entries_and_keeps_it_stable():
    entries = [
        {"id": "e3", "rel_path": "剧集/S02/E01.mkv"},
        {"id": "e1", "rel_path": "剧集/S01/E02.mkv"},
        {"id": "e2", "rel_path": "剧集/S01/E01.mkv"},
    ]
    assert [entry["id"] for entry in in_path_order(entries)] == ["e2", "e1", "e3"]
