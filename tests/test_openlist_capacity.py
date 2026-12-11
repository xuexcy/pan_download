"""容量表要"新"：OpenList 不带 refresh 会给我们缓存里的旧占用。

踩过的真事：在夸克网盘里删了一大批文件，OpenList 还报着"已用 6.1 GB"，
而夸克自己说只有 11 MB。池按那个数判断容量，等于拿一张旧账本算余额。
`/api/fs/list` 的 `refresh` 参数会让 OpenList 重新问一遍每个存储——实测立刻就对上了。

这里钉住四件事：
1. 默认要刷新（`refresh` 传上去）；
2. 刷新失败（OpenList 老版本 / 某个存储挂了）退回缓存，别把整页弄崩；
3. 有总量但用量一个都没给 → 当"不知道"，不能当"已用 0"；
4. 只给可用时用量倒推，别把 owned 全算成已用；
5. 「GB」按 1024 换算，和 OpenList 网页上的数字一致（见 test_capacity_is_1024_based...）。
"""

from __future__ import annotations

import json

import httpx

from pandl.api.openlist_api import OpenListClient


class FakeMounts:
    """假 OpenList：只实现 /api/fs/list，并记录每次请求的 refresh 值。"""

    def __init__(self, *, content=None, fail_on_refresh: bool = False):
        self.refreshes: list[bool] = []
        self.fail_on_refresh = fail_on_refresh
        self.content = content if content is not None else [
            {
                "name": "夸克网盘",
                "is_dir": True,
                "mount_details": {"total_space": 10 * 1024**3, "used_space": 11 * 10**6,
                                  "free_space": 10 * 1024**3 - 11 * 10**6},
            }
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/api/fs/list":
            return httpx.Response(404, json={"code": 404, "message": "no"})
        body = json.loads(request.content or b"{}")
        refresh = bool(body.get("refresh"))
        self.refreshes.append(refresh)
        if refresh and self.fail_on_refresh:
            return httpx.Response(200, json={"code": 500, "message": "storage is broken"})
        return httpx.Response(200, json={"code": 200, "data": {"content": self.content}})


def rig(fake: FakeMounts) -> OpenListClient:
    return OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake.handler))


async def test_capacity_asks_openlist_to_refresh():
    fake = FakeMounts()
    caps = await rig(fake).mount_capacities()
    assert fake.refreshes == [True], "默认必须带 refresh，否则拿到的是缓存"
    cap = caps["/夸克网盘"]
    assert cap.known
    assert cap.total == 10 * 1024**3
    assert cap.used == 11 * 10**6
    assert cap.free_gb == round((10 * 1024**3 - 11 * 10**6) / 1024**3, 2)


async def test_capacity_falls_back_to_cache_when_refresh_fails():
    fake = FakeMounts(fail_on_refresh=True)
    caps = await rig(fake).mount_capacities()
    assert fake.refreshes == [True, False], "刷新失败要退回不刷新，而不是整页 502"
    assert caps["/夸克网盘"].known


async def test_capacity_says_unknown_instead_of_zero_when_usage_is_missing():
    fake = FakeMounts(content=[{"name": "神秘盘", "is_dir": True,
                                "mount_details": {"total_space": 100 * 1024**3}}])
    cap = (await rig(fake).mount_capacities())["/神秘盘"]
    assert cap.total == 100 * 1024**3
    assert cap.known is False, "有总量没用量：不能报「已用 0、可用满」"
    assert cap.used == 0 and cap.free == 0


async def test_capacity_derives_used_from_free_when_only_free_is_given():
    fake = FakeMounts(content=[{"name": "只报可用", "is_dir": True,
                                "mount_details": {"total_space": 100 * 1024**3,
                                                  "free_space": 40 * 1024**3}}])
    cap = (await rig(fake).mount_capacities())["/只报可用"]
    assert cap.known
    assert cap.used == 60 * 1024**3
    assert cap.free == 40 * 1024**3


async def test_capacity_can_be_asked_not_to_refresh():
    """调用方明确说"别刷"时也要听话（例如页面只要一个大概数）。"""
    fake = FakeMounts()
    await rig(fake).mount_capacities(refresh=False)
    assert fake.refreshes == [False]


async def test_capacity_is_1024_based_like_the_openlist_web_page():
    """用户当场报的三个数：OpenList 网页按 1024 显示，我们也必须一模一样。

    2026-12-02：天翼个人云 32212254720 字节，OpenList 写「30 GB」，我们按 1e9 除
    显示成「32.2 GB」；阿里 105 GiB 显示成「112.7 GB」；飞牛 vol2 的 949 GiB 显示成
    「1019.0 GB」。同一块盘两个页面两个数，用户一眼就看出来了。
    """

    fake = FakeMounts(content=[
        {"name": "薛成韵-阿里云盘", "is_dir": True, "mount_details": {
            "total_space": 112742891520, "used_space": 24280630663, "free_space": 88462260857}},
        {"name": "薛成韵-天翼云盘-个人云", "is_dir": True, "mount_details": {
            "total_space": 32212254720, "used_space": 3162596186, "free_space": 29049658534}},
        {"name": "飞牛-共享(vol2)", "is_dir": True, "mount_details": {
            "total_space": 1019001438208, "used_space": 822179135488, "free_space": 196822302720}},
    ])
    caps = await rig(fake).mount_capacities()
    assert (caps["/薛成韵-阿里云盘"].total_gb, caps["/薛成韵-阿里云盘"].free_gb) == (105.0, 82.39)
    assert caps["/薛成韵-天翼云盘-个人云"].total_gb == 30.0
    assert (caps["/飞牛-共享(vol2)"].total_gb, caps["/飞牛-共享(vol2)"].free_gb) == (949.02, 183.31)
