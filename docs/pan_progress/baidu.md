# 百度网盘（baidu）

> 一句话：只认得上分享链接——盘没挂进 OpenList、本项目的接口一行没写，连 A2 都还没有。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 百度网盘的 `refresh_token` 或网页 Cookie（`ADAPTERS["baidu"]` 的 `needs`） |
| 现状 | 空。`shares=False`、`direct=False`、`todo="分享转存还没写"` |

## OpenList 里的存储

**没有。** 当前 OpenList 的存储清单里没有任何百度网盘驱动，所以这块盘在本项目里只能靠"自己写接口"（A1/B1），A2/B2 无从谈起。

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 本项目 | ⬜ | 没有百度客户端；连挂载都没有，`rel_path` 无从算起 | 先在 OpenList 挂一块百度盘，或直接写官方接口 |
| A2 | OpenList | ⬜ | OpenList 里没有百度存储，`rel_path` 无从算起 | 去 OpenList 加存储 |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ⬜ | 转存接口没写 | 百度分享接口限制多（要 UA 白名单/验证码），先评估值不值 |
| B2 | 转存 | OpenList | ⬜ | 依赖 B1 | 同 B1 |
| B5 | 不转存 | 本项目 | ⬜ | 没验证过 | 同 B1 |
| B6 | 不转存 | OpenList | ⬜ | 不确定 OpenList 的百度分享驱动能不能直读 | 查驱动能力；能也别忘"要写 OpenList"这个约束 |

## 实测记录

- 没有。目前只做到"粘链接能识别"：`pan.baidu.com` / `yun.baidu.com` 的 `/s/<id>`，建任务时明确回「百度网盘的分享还没接（要 refresh_token 或 Cookie…）」。

## 已知坑

- **百度分享的 `surl` 要单独换 `bdstoken`/`sign`**：`/s/1AbCdEf` 里的 ID 只是 `surl` 的一半，真正调接口前还得走一次 `share/init`。
- **风控最严的一家**：UA、`Referer`、限速、验证码都参与判定，无头环境经常直接 `-6`（需要验证）。
- **没挂载就没有 A2**：这块盘要么挂进 OpenList，要么自己写全套，两条路差别很大，动手前先定。

## 下一步

1. 先决定路线：**挂进 OpenList**（最快能用 A2/B2）还是 **自己写官方接口**（能省一次中转，但风控最麻烦）。
2. 无论哪条路，都先把 `ADAPTERS["baidu"]` 的 `needs` 落实到设置页的扫码/粘贴流程。
3. 分享优先级排在阿里/夸克之后——它的转存链路最长、最容易被风控打断。

## 代码锚点

- 链接识别：[`shares.py`](../../src/server/pandl/api/shares.py) 的 `Provider("baidu", …)`（域 `pan.baidu.com` / `yun.baidu.com`）
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS["baidu"]`
- 测试：[`tests/test_shares.py`](../../tests/test_shares.py)、[`tests/test_providers.py`](../../tests/test_providers.py)
