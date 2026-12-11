"""测试的公共脏活。

只用一件事：把 `Config` 里那些"默认落在仓库 data/ 下"的路径挪到临时目录。
否则随便哪个用例走一遍建任务，就会往用户真的 `data/logs/jobs/` 里塞几个日志文件、
甚至在 `data/pool.db` 上开一个只会让服务 500 的空库。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def isolate_data_dir(tmp_path, monkeypatch):
    """`DATA_DIR` 被 `Config` 的默认值在**调用时**读取，所以替换模块变量就够了。"""

    from pandl.infra import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
