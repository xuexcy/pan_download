# 夸克网盘（quark）

> 一句话：目前最完整的一家——挂载里的文件能本项目直连，分享能「转存 → 本项目或 OpenList 换链 → 下完删副本」，B1/B2 全通；「不转存直接拿分享直链」这条路已实测作废。

## 凭据

| 项目 | 现在 |
| --- | --- |
| 要什么 | 网页版 Cookie（`__pus`、`__puus` 那串） |
| 从哪来 | 用户自己贴进网盘页齿轮弹窗，存 `data/settings.json`（0600） |
| 怎么拿 | 齿轮弹窗里点「扫码登录」：夸克 App 扫码 + 手机确认，服务端用 `service_ticket` 换回 Cookie 自动填进输入框（2026-12-02 真机验过，见 `.agent/20261202-quark-qr.md`） |
| 本项目会去借 OpenList 的吗 | **不会**。`web/common.py` 的 `quark_cookie()` 只认本项目自己存的那份；OpenList 同挂载存储里的 cookie 只是观察对象，读写都不碰 |
| 失效表现 | `QuarkAuthError` → 文案「Cookie 过期了，去网盘页重新贴一次」；直连自检会先报红 |
| 起始目录从哪来 | 借 OpenList 同挂载存储的 `addition.root_folder_id`（`quark_account.borrowed_start()`，驱动名 `Quark`/`QuarkUC`），配置里手填 `root_fid` 时优先用它 |

## OpenList 里的存储

| 驱动 | 挂载路径 | 状态 | root_folder_id |
| --- | --- | --- | --- |
| `Quark` | `/薛成韵-夸克网盘` | work | `afe0a7b7bdb2434386e735dcad368a19`（= `alist共享`） |
| `Quark` | `/薛成韵-夸克网盘2` | `token is invalidated, code: 50051` | — |

第二条存储的 token 已失效，A2 走它会失败；本项目直连（A1）不看 OpenList 状态，只要本项目自己的 Cookie 有效就行。

## A1–B8 进展

只剩一个条件：**谁给 aria2 的链接**（本项目 / OpenList）。来源由系列说明（A 是挂载盘、B 是分享），是否转存只在 B 系列出现；「入口是 CDN 还是 `/d/`、字节经不经 OpenList」都是这一列的后果——本项目给就一定是 CDN 真链，OpenList 给就一定是 `/d/…?sign=`，302 还是转发由它自己定。见 [`../channels.md`](../channels.md) 第三节。

表里只剩 A1/A2 与 B1/B2/B5/B6：`A3`、`B3`、`B7` 已并入 A2/B2/B6——代理开没开不改变「谁给链接」，只改变 OpenList 收到 `/d/` 之后的行为；`A4`、`A5–A8`、`B4`、`B8` 本来就不成立。

### A 系列：OpenList 挂载盘里的文件

| 编号 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- |
| A1 | 本项目 | ✅ | 真机：往 `alist共享` 上传 23 B 的 `.pan_download_test.txt` → 建任务 → `via=quark` 下完（`cleaned`）；2026-12-01 复测 89,478,488 B：下到 8.4 MB 时重启服务，同一 gid 续到 `89478488/89478488`、`cleaned`、云端原件已删 | 大文件（GB 级 / 50 GB 上限）暂时不做，见 [`todo.md`](../todo.md) 第 9 条 |
| A2 | OpenList | ✅（要开代理） | `/d/` 直跳对夸克不可用（OpenList 官方：限速只能本地代理）；开代理后同一条 `/d/` 由它转发（`via=proxy`），2026-11-29 用 1 KB 探针验过 `Range: bytes=0-1` 回 206 | 关掉代理这条路就不成立；要真直链用 A1 |

### B 系列：网盘分享链接

| 编号 | 是否转存 | 谁给 aria2 的链接 | 状态 | 依据 | 差什么 |
| --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ✅ | 真机：73 个文件 / 398 GB 的分享，挑一条 1.19 GB 选集 → 转存到 `pan_download/<任务名>/` → `via=quark` 下完（约 600 KB/s）→ 副本删（`cloud_state=deleted`）→ 任务收尾把 `pan_download/<任务名>/` 整棵删掉。<br>2026-12-02 复测（扫码换的新 Cookie）：分享 `33da626ca609`（`杯雪·一战成名`，2 个文件 4.69 GB）→ 转存得 `transfer_fid`、两文件各有 `cloud_fid` → `via=quark` 双任务并发（各 128 连接）→ 下到 492 MB / 508 MB 时 `pkill` 服务，6 秒后重启，**两个 gid 原样续传** → 按用户要求主动 `purge` 收尾（`cloud:2` 已删、aria2 清空、NAS 半截文件已删）| — |
| B2 | 转存 | OpenList | ✅ | 任务选「交给 OpenList 换链」，转存后由它 `fs/get` 出链（`via=direct`）；存储开着代理，拿到的就是 `/p/` 转发（下到 12 MB 时我主动暂停清场） | — |
| B5 | 不转存 | 本项目 | ⛔ | 接口有（`POST /1/clouddrive/file/share/download` 传 `{fids, pwd_id, stoken}` 直接回 `download_url`，不占配额），但 CDN 一律拒：`*.pds.quark.cn` → `403 RequestDeniedByCallback: require login [auth expired]`、`*.drive.quark.cn` → `412 Precondition Failed`（Tengine）。带 Cookie/Referer/浏览器 UA/`Sec-Fetch-*`/各种 Range/HTTP 1.1 与 2/无头 Chrome 直开都试过；对照转存后同一账号 `file/download` 的 `pds` 直链能正常下 → 分享直链绑在别的会话或会员权限上。**网页端也一样**：点分享页的「下载」不产生直链下载，文件被直接保存进自己网盘（实测落在 `alist共享/B ハ佡/`） | 整格作废，官方没这条路 |
| B6 | 不转存 | OpenList | ✘ | OpenList 没有夸克分享驱动（只有 `Quark`/`QuarkOpen`/`QuarkTV` 这类个人盘驱动） | 整格作废 |

## 实测记录

- **2026-11-28 直连自检（A1）**：Cookie + 起始目录都齐，自检挑非空最小文件、`Range` 试读回 206；再用上传的 23 B 文件建任务，`via=quark`、23/23、`cleaned`。
- **2026-12-02 扫码 Cookie 复测（B1 + 中途重启）**：用扫码换回的新 Cookie 建任务，2 文件 4.69 GB 转存成功；`1080.mkv` / `4K.mkv` 各 128 连接但单文件只有 ~1.4 MB/s（夸克对这类大文件限速），跑了两分钟各下到 492/508 MB；中途重启服务后同一对 gid（`f120c3444d728404`、`90c77845a719374a`）继续、job 仍 `running`；随后主动 `purge`，云端 `alist共享/pan_download` 已空、aria2 `tellActive` 为空、NAS 半截目录已删。
- **2026-11-28/29 分享全流程（B1）**：73 个文件 / 398 GB 的真实分享，挑 1.19 GB 一集，转存 → 直链 → 下完 → 删副本 → 删转存目录，整条干净。分享票据几分钟就过期，转存前必须重取 token 并重新 `walk_share` 找回 `share_fid`（已实现）。
- **B10（channels 的 B2）**：最小一集验到 `/p/…/pan_download/<任务名>/…` 下到 12 MB。
- **B5 实验（作废）**：见上表 B5 一行的证据；当时还试过 `pds`/`drive` 两台 CDN 主机、HTTP 1.1/2、完整浏览器头、无头 Chrome 直开，结论一致。
- **2026-11-29 回收站与配额（决定性）**：转存 2.94 GB 的 `4K.mkv` → `used` 0.011 → 2.955 GB；用原生 `file/delete`（`action_type=2`）删掉后 → `used` 立刻回到 **0.011 GB**，而这份 2.94 GB 正躺在回收站里。同一份数据再来一遍（12:16）结果一致。**夸克的回收站不占配额。**
- **2026-11-29 有没有「只彻底删这几个」的接口**：`POST /1/clouddrive/file/recycle/remove` 只吃 `select_mode`——`1` 和 `3` 是**清空整个回收站**（`fids` 只给一个也全清），`2` 回 400，`0/4~9` 什么都不做；换键名（`fids`/`filelist`/`fid_list`）一样。`file/delete` 加 `action_type=4`、`permanent: true`、`?_is_permanent=1` 全部 400。OpenList 的 `fs/remove` 对夸克存储**也进回收站**（21 B 的 `pandl_ol_file.txt` 上传后删掉，回收站里出现了它）。→ 夸克做不到「不进回收站地删指定文件」，但**不需要做**，因为回收站不占配额。

## 已知坑

- **票据过期**：`share_token` 只活几分钟，转存前必须重取；转存时用的是 `share_fid`（分享里的文件号），重取后要重新 `walk_share` 找回。
- **没有分享驱动**：OpenList 侧不可能"临时挂载夸克分享"，所以 B6 永远做不了，别再想了。
- **配额**：`QuarkSizeLimit` → 文案「空间不够：清一下回收站，或换一个盘/账号」。注意这句提示对夸克其实多余：回收站不占配额（2026-11-29 实测），真满了是盘上活文件占的。
- **回收站只能整体清**：没有「彻底删指定 fid」的接口（见上），所以转存副本删完会留在回收站里；不占配额，但会攒。要清就 `/1/clouddrive/file/recycle/remove` + `{"select_mode": 1}` —— 那是**连你自己删的东西一起清**，所以流水线不做，留给人在需要时决定。
- **`/薛成韵-夸克网盘2` 那条存储 token 已失效**（`code: 50051`），走 OpenList 的路（A2/B2）别选它。
- **网页端「下载」= 保存到自己网盘**，不是下载——这是 B5 作废最直接的证据。

## 下一步

1. 没有新格子要开，B5/B6 都已结案。
2. 回头可做的小事：`/薛成韵-夸克网盘2` 那条失效存储要么修好要么删掉，免得 A2/B2 选错。
3. 可选：网盘页加一个「清空夸克回收站」按钮（一次性清空，要二次确认）——目前流水线不碰它。
3. 「按盘转存串行锁」**已经做了**（2026-12-04，见 [`transfer-quota.md`](../transfer-quota.md)）：早先的判断（转存落点按任务名分就没问题）只对「认错副本」成立，忽略了**同一账号的配额是共享的**——一个 21.49 GB 的副本写进 10 GB 的盘，第二个任务连 491 MB 都转不进去（32003），而当时的代码把它当普通失败，重试 3 次就判死。现在转存前按盘读容量、装批、一次提交、回查，装不下就下一轮再试（不判失败），副本删掉腾出空间立刻接着转。

## 代码锚点

- 协议：[`quark_api.py`](../../src/server/pandl/api/quark_api.py)（`share_token` / `share_root` / `walk_share` / `ensure_dir` / `save_share` / `delete` / `download_url`）
- 账号壳：[`quark_account.py`](../../src/server/pandl/pool/quark_account.py)（`resolve()` 挂载路径 → fid、`acquire()` 换链、`download(fid)`、`home_fid`）
- 流水线：[`pipeline.py`](../../src/server/pandl/pool/pipeline.py) 的 `_link()` / `_link_share()` / `_transfer()` / `_link_transferred()` / `cleanup_cloud()` / `_purge_cloud()`
- 能力表：[`providers.py`](../../src/server/pandl/api/providers.py) 的 `ADAPTERS["quark"]`（`shares=True`、`direct=True`、`share_transfer=True`）
- 测试：[`tests/test_share_quark.py`](../../tests/test_share_quark.py)（分享全流程）、[`tests/test_share_landing.py`](../../tests/test_share_landing.py)（转存落点）、[`tests/test_cloud_cleanup.py`](../../tests/test_cloud_cleanup.py)（删副本与收尾）、[`tests/test_quark_cookie.py`](../../tests/test_quark_cookie.py)、[`tests/test_share_subdir.py`](../../tests/test_share_subdir.py)
