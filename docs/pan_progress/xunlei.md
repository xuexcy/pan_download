# 迅雷云盘（xunlei）

> 一句话：这是目前最空白的一块盘——**本项目连迅雷的分享链接都还认不出来**（`PROVIDERS` 里没有 xunlei），OpenList 里那条挂载也在报错。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 迅雷网页 Cookie（如果将来要做 A1/B1） |
| 现状 | 没有。`ADAPTERS` 里**没有 xunlei 这一条**，所以网盘页的能力列、设置里的直连开关都不会出现迅雷 |

## OpenList 里的存储

| 驱动 | 挂载路径 | 状态 |
| --- | --- | --- |
| `Thunder` | `/薛成韵-迅雷云盘` | `ErrorCode: 0 password_wrong` —— 挂载不可用 |

状态不是 work 的存储，`fs/list` / `fs/get` 都可能直接失败，所以这块盘现在连 A2 都走不了。

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 本项目 | ⬜ | 没有迅雷客户端 | 写客户端 + 账号壳 |
| A2 | OpenList | ✘ | OpenList 那条 `Thunder` 存储 `password_wrong`，列目录就失败 | 先在 OpenList 里把密码改对，状态变 work 后再重新评估 |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ⬜ | 没写过 | 先加链接识别，再说转存 |
| B2 | 转存 | OpenList | ⬜ | 依赖 B1 | 同 B1 |
| B5 | 不转存 | 本项目 | ⬜ | 没法评估 | 同 B1 |
| B6 | 不转存 | OpenList | ⬜ | 不确定 OpenList 有没有迅雷分享驱动 | 查一下；没有就是 `✘` |

## 实测记录

- 没有。唯一的事实：OpenList 里 `Thunder` 存储 `ErrorCode: 0 password_wrong`（也就是 OpenList 管这块盘的时候密码就不对）。

## 已知坑

- **认不出链接**：`api/shares.py` 的 `PROVIDERS` 没有迅雷域名，粘迅雷分享进来会被判成"认不出这是什么链接"。这是这块盘真正要补的第一件事。
- **挂载本身就坏着**：OpenList 那边 `password_wrong`，不是本项目的 bug；本项目只会照实报错。
- **没有能力表条目**：`ADAPTERS` 里缺 xunlei，所以网盘页看不到"分享还没接"的说明——加一块新盘时这条最容易漏。

## 下一步

1. **先在 OpenList 里修好 `Thunder` 存储**（密码/验证码），让它变 work。这一步不做，后面全是空谈。
2. 修好后立刻验 A2（放 66 B 文件 → `fs/get` → `Range`）。
3. 再决定要不要接分享：`shares.py` 加迅雷域名正则 + `ADAPTERS` 加一条（`shares=False`、`needs` 写清要什么），先把"认得出、说清楚"做到位。

## 代码锚点

- 链接识别：[`shares.py`](../../src/server/pandl/api/shares.py) 的 `PROVIDERS`（**缺 xunlei**）
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS`（**缺 xunlei**）
- OpenList 侧：`Thunder` 存储，`/薛成韵-迅雷云盘`
