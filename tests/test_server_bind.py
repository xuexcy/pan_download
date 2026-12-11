"""监听地址：默认只开回环，部署时用环境变量放开，写错不静默退回默认值。"""

from __future__ import annotations

import pytest

from pandl.infra.config import ConfigError
from pandl.server import bind


def test_default_is_loopback_only(monkeypatch):
    monkeypatch.delenv("PAN_DL_HOST", raising=False)
    monkeypatch.delenv("PAN_DL_PORT", raising=False)

    assert bind() == ("127.0.0.1", 8770)


def test_env_opens_it_up(monkeypatch):
    monkeypatch.setenv("PAN_DL_HOST", "0.0.0.0")
    monkeypatch.setenv("PAN_DL_PORT", "8089")

    assert bind() == ("0.0.0.0", 8089)


def test_non_integer_port_is_an_error(monkeypatch):
    monkeypatch.setenv("PAN_DL_PORT", "87o0")

    with pytest.raises(ConfigError, match="PAN_DL_PORT 不是整数"):
        bind()


@pytest.mark.parametrize("port", ["0", "65536", "-1"])
def test_out_of_range_port_is_an_error(monkeypatch, port):
    monkeypatch.setenv("PAN_DL_PORT", port)

    with pytest.raises(ConfigError, match="PAN_DL_PORT 超出"):
        bind()


def test_missing_fastmcp_does_not_stop_the_app(monkeypatch):
    """没装 fastmcp：`build_mcp` 必须回 None，整站照常起。

    生产机上就是这样——`fastmcp` 是可选依赖（`pip install -e '.[mcp]'` 才装），
    而 `mcp_server.build()` 里的 `from fastmcp import FastMCP` 在执行期才抛 ImportError。
    只在 import 处兜底是不够的：异常会一路冒到 `create_app`，服务起不来。
    """

    from pandl.web import mcp_routes, mcp_server

    def boom(_state):
        raise ImportError("No module named 'fastmcp'")

    monkeypatch.setattr(mcp_server, "build", boom)
    assert mcp_routes.build_mcp(state=None) is None
