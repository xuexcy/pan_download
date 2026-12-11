# 取链情况矩阵（来源 × 转存 × 谁给链接）

这份文档只做**跨盘对比**：把"一条文件从哪个网盘、经过谁、以什么方式交到 aria2 手里"的条件列全，一眼看全谁支持、谁不支持。

**每一块盘自己的进展（凭据怎么来、每格凭什么算通、踩过什么坑、下一步做什么）在各盘的文档里**，见下面的逐盘索引。这里只留符号，不留实验记录。

## 一、三个条件

一条文件从"在哪儿"到"交给 aria2"，只由三个条件决定：

| 条件 | 取值 | 说明 |
| --- | --- | --- |
| 来源 | 挂载路径 / 分享链接 | 挂载走 `/api/jobs {path}`；分享走 `/api/jobs {url}`；A / B 两个系列就是它 |
| 是否转存 | 不转存 / 转存 | 只有分享才可能转存；挂载文件本来就在自己盘里 |
| 谁给 aria2 的链接 | 本项目 / OpenList | 本项目调官方接口（[pipeline.py](../src/server/pandl/pool/pipeline.py) 的 `_link()`）；OpenList 走 `fs/get` + 它自己的 `/d/` |

**入口不是条件**：本项目给的必然是网盘 CDN 真链；OpenList 给的必然是 `/d/…?sign=`，至于它内部 302 到 CDN 还是自己转发，由那条存储的「Web 代理」决定，列在表里只是复述后果。以前设置页有过「走 OpenList 转发」开关，已经删掉——它既改不了 OpenList 的行为，代理没开时还会把能用的 `/d/` 变成 403。

## 二、其他变量（不进矩阵，但决定"能不能做"）

1. **厂商与驱动能力**：夸克、天翼云盘、移动云盘可以本项目直连（Cookie / 扫码会话 / `authorization`）；阿里云盘这一档 2026-12-01 起关掉（网页通道对视频一律回空地址，视频只能走 OpenList），其余只能走 OpenList。分享方向还受 OpenList 驱动限制——它**没有夸克分享驱动**（只有 `Quark`/`QuarkOpen`/`QuarkTV` 这类个人盘驱动），这直接决定"分享 + 不转存 + OpenList"对谁可行。
2. **凭据从哪来**：本项目自己填 / 借 OpenList 存储的 `root_folder_id` 定起点 / OpenList 存的 cookie 只读观察。借来的东西会不会过期，决定失败文案。归属结论见「九、决策记录：凭据归属」。
3. **文件类型**：阿里云盘网页通道对视频（`category=video`）返回空 `url` 和空 `cdn_url`，本项目直连拿不到 → 自动回退 OpenList 换链（`AliyunNoLink`）；转存出来的副本不受这条限制。所以「直连体检」会先挑非视频文件当样本，整个挂载全是视频时就直说是视频限制（不是整盘不通）。
4. **aria2 套件**：多套、各自的 `dest_dir`、本地还是远端 NAS；`dest_dir` 决定落盘位置，`aria2` 选择决定提交到哪台机器。
5. **删除策略**：挂载盘"删源"由用户勾（默认不勾）；分享转存的副本**必删**；删完按"空目录 + 本任务还有没有活"决定收尾。
6. **重试与退避**：`retry_backoff × attempts`（封顶 30 分钟）、`max_attempts`、同一轮不重投。
7. **分享形态**：要不要提取码、`stoken` 会不会中途过期（实测几分钟就过期，转存前必须重取）。
8. **访问控制**：页面访问码、同源校验（403）。
9. **目标位置**：`dest_dir` 在 NAS 上时，直连 CDN 的流量走 NAS 出口，不走运行服务的这台机器。

## 三、A / B 两张总表（每格 × 每块盘）

只留一个条件列：谁给 aria2 的链接。入口与「字节经不经 OpenList」都是它的后果：

| 谁给链接 | aria2 拿到的地址 | 入口 | 字节经 OpenList |
| --- | --- | --- | --- |
| 本项目 | 网盘 CDN 真链（配各自需要的 header，夸克是三件套） | 直连 CDN | 否 |
| OpenList | `{OpenList}/d/<逐段编码的路径>?sign=…`，与网页端「发送到 aria2」逐字相同 | 它自己定：`web_proxy` 关 → 302 到网盘 CDN；开 → 它转发 | 关代理时否，开代理时是 |

**「本项目 + 经 OpenList」不存在**：我们换来的 CDN 地址 OpenList 不认识、转发不了。

状态：`✅` 已支持（真机跑通）· `🔶` 待验证（通道/驱动存在，没真机验过，或本项目还没接这一步）· `⬜` 待开发（还没写，也没验证能不能做）· `✘` 无法支持（有证据做不到）· `⛔` 已结案作废。

### A 系列：OpenList 挂载盘里的文件

共 2 行。来源固定是挂载路径、一律不转存，由系列本身说明，不再占列。

| 编号 | 谁给 aria2 的链接 | 夸克 | 阿里 | 天翼 | 移动 | 115 | 迅雷 | 机制 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A1 | 本项目 | ✅ | ✘ | ✅ | ✅ | ⬜ | ⬜ | 本项目调官方接口换 CDN 直链，`via=quark`/`tianyi`/`yiyun`；夸克/天翼/移动都真机跑过。**阿里是 `✘`**：网页通道对 `category=video` 一律回空 `url`/`cdn_url`，2026-12-01 起把这一档关掉（`providers.direct_off`），配置里硬开会被拒 |
| A2 | OpenList | ✅（要开代理） | ✅ | ✅ | ✅ | 🔶 | ✘ | `fs/get` 拿 `raw_url` + `sign`，本项目按 OpenList 自己的形状拼 `/d/…?sign=` 交 aria2（`via=direct`）；存储开了「Web 代理」时同一条 `/d/` 由它转发（`via=proxy`），所以**入口形态取决于代理**：阿里开着、天翼 2026-11-29 关掉、夸克只能开（官方限速必须本地代理）、迅雷存储 `password_wrong` |

### B 系列：网盘分享链接

共 4 行。来源固定是分享链接，不占列；`是否转存` 区分 B1/B2（转存）与 B5/B6（不转存）。

| 编号 | 是否转存 | 谁给 aria2 的链接 | 夸克 | 阿里 | 天翼 | 移动 | 115 | 迅雷 | 机制 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | 转存 | 本项目 | ✅ | ✅ | ✅ | ✅ | ⬜ | ⬜ | 转存到 `<挂载目录>/<转存目录>/<任务名>/…` → 用新 fid 换直链 → 下完删副本、收尾删整棵目录 |
| B2 | 转存 | OpenList | ✅ | ✅ | ✅ | ✅ | ⬜ | ⬜ | 转存后文件已在**自己盘**，让 OpenList 对同一路径 `fs/get`；建任务选「交给 OpenList 换链」；代理开着时同一条 `/d/` 由它转发 |
| B5 | 不转存 | 本项目 | ⛔ | ⛔ | ✅ | ✅ | ⬜ | ⬜ | 直接拿分享的直链。夸克、阿里已实测结案；天翼**已接进任务流程**：`link_mode=share` → `_link_shared_direct()` 按 `share_fid` 取链，不建目录、不转存、下完不删任何东西（`tests/test_share_direct.py` 10 项；2026-11-29 真机 1.28 GB 一次跑完） |
| B6 | 不转存 | OpenList | ✘ | ⛔ | ✘ | ✘ | 🔶 | ⬜ | 「不转存直接读别人的分享」没有实现路径：夸克、天翼都缺分享驱动（天翼：94 个驱动里 `189` 只有个人盘的 `189Cloud`/`189CloudPC`/`189CloudTV`）；移动的 `139` 驱动虽支持 `Type=share`，但要另建一条分享存储（本项目只读现有挂载盘）；阿里 2026-11-29 定**不做**；115 有 `115 Share` 但要写 OpenList 配置 |

百度、123 只有链接识别、盘没挂，A 系列对它们等于全 `✘`、B 系列也没验，所以不进这两张表，细节见 [pan_progress/baidu.md](pan_progress/baidu.md)、[pan_progress/p123.md](pan_progress/p123.md)。

### 入口不是条件：只看 `fs/get` 给的 `raw_url`

| `raw_url` 形态 | 入口 | 谁在传字节 | 记录 | 说明 |
| --- | --- | --- | --- | --- |
| `https://cd…`（驱动直接给 CDN） | 直连 CDN | 网盘 CDN | `via=direct` | 驱动支持直接出链（如 115） |
| `{OpenList}/d/<路径>?sign=…` | 我们一律改成这个 | 由 OpenList 决定 | 代理关：`via=direct`；代理开：`via=proxy` | 需要额外 header 的地址（`header` 非空，如夸克直连）不能换，只能照用；`/d/` 与网页端提交的地址逐字相同——同一个 `path` 逐段 `encodeURIComponent`、`sign` 原样不编码 |
| `{OpenList}/p/<路径>?sign=…` | 同上，仍改写成 `/d/` | 同左 | 同左 | `web_proxy=true` 时 `fs/get` 直接给 `/p/`，改写后行为一致；本地盘没有外部 CDN，只能由它转发 |

按"格子 × 盘"数一遍（6 格 × 6 盘 = 36）：

| 盘 | ✅ | 🔶 | ⬜ | ✘ | ⛔ | 说明 |
| --- | --- | --- | --- | --- | --- | --- |
| 夸克 | 4 | 0 | 0 | 1 | 1 | A1/A2、B1/B2 通；A2 要开代理（官方限速必须本地代理）；B5 结案、B6 无分享驱动 |
| 阿里 | 3 | 0 | 0 | 1 | 2 | A2/B1/B2 通；A1 关闭（视频回空地址）；B5/B6 结案不作 |
| 天翼 | 5 | 0 | 0 | 1 | 0 | A1/A2、B1/B2/B5 全通；B6 无分享驱动；两条存储现在代理关着，A2 走 302 |
| 移动 | 5 | 0 | 0 | 1 | 0 | A1/A2、B1/B2/B5 全通（2026-12-02 真机）；B6 要另建分享存储，结案 |
| 115 | 0 | 2 | 4 | 0 | 0 | 全待验证，先验 A2 |
| 迅雷 | 0 | 0 | 5 | 1 | 0 | 最空白，连分享链接都认不出；A2 存储 `password_wrong` |

两处需要单独说明的：

- **迅雷**：`api/shares.py` 的 `PROVIDERS` 里没有迅雷域名，粘迅雷分享会被判成"认不出链接"；A2 是 `✘` 因为 OpenList 那条存储 `password_wrong`。
- **阿里 B6**：不做（2026-11-29 定）。不转存直接拿分享直链在阿里没有可用入口。

## 四、逐盘索引

| 盘 | 文档 | 一句话 |
| --- | --- | --- |
| 夸克网盘 | [pan_progress/quark.md](pan_progress/quark.md) | 最完整：A1/A2、B1/B2 全通，B5/B6 结案 |
| 阿里云盘 | [pan_progress/aliyun.md](pan_progress/aliyun.md) | A1 关闭；A2、B1/B2 通；B5/B6 结案不作 |
| 天翼云盘 | [pan_progress/tianyi.md](pan_progress/tianyi.md) | A1/A2 与 B1/B2/B5 都通（B5 已接流程；两条存储现在代理关着，A2 走 302） |
| 移动云盘 | [pan_progress/mobile.md](pan_progress/mobile.md) | A1/A2 与 B1/B2/B5 都通（分享域 `share-kd-njs` + AES 请求体）；B6 结案 |
| 115 网盘 | [pan_progress/p115.md](pan_progress/p115.md) | 有挂载，本项目没接 |
| 迅雷云盘 | [pan_progress/xunlei.md](pan_progress/xunlei.md) | 连接链都认不出，挂载还坏着 |
| 百度网盘 | [pan_progress/baidu.md](pan_progress/baidu.md) | 只认链接，盘没挂 |
| 123 云盘 | [pan_progress/p123.md](pan_progress/p123.md) | 只认链接，盘没挂；但 `123PanShare` 是不转存最有希望的一家 |

## 五、跨格行为（不属于任何单格，但会改结果）

- **阿里视频降级**：B1 里遇到 `category=video` 或超大文件（转存出来的副本一样）→ `AliyunNoLink` → 记 warn「…改走 OpenList 流量」→ 落到 B2；A1 已于 2026-12-01 关闭，不再走这条降级。所以"勾了直连"不等于"一定走直连"。挂载和分享共用同一套出口：`_degrade()` 记那一句 warn、`_link_path()` 拼 OpenList 路径、`_openlist_target()` 换链并包成 Target——分享只是路径多两层（转存目录 + 任务名）、直链要拿转存回来的 `cloud_fid` 去要。
- **分享票据过期**：B1 里 `share_token` 几分钟就过期，转存前必须重取 token + 重新 `walk_share` 找回 `share_fid`（已实现）。
- **直连优先于 OpenList 里的地址**：勾了「本项目」且凭据可用时，就不问 OpenList 要地址了（A1 优先于 A2）。
- **删除与取链无关**：任何一格的删除都只动"这一格自己产生的东西"——挂载文件删源由用户勾，分享转存的副本必须删。

## 六、建议实现顺序

1. **代理形态（原 A3/B3）**：不是独立格子了，想验就在 OpenList 打开那条存储的「Web 代理」，A2/B2 会自动变成转发形态。夸克、阿里验过；移动/115/迅雷的存储还关着。
2. **B5**：夸克、阿里两家作废（证据见 [quark.md](pan_progress/quark.md)、[aliyun.md](pan_progress/aliyun.md)）；天翼、移动**已接进任务流程**（`link_mode=share`，见 [tianyi.md](pan_progress/tianyi.md)、[mobile.md](pan_progress/mobile.md)）。剩下 115/迅雷若要做，先花半小时验单文件分享，别先写代码。
3. **B6**：目前不做。阿里已定不做；剩下的 115 要动之前，先在它的 `pan_progress` 文档里立一份「不转存也能读到分享」的证据，再谈实现。
4. **A1/B1 补盘**：115、百度、123 —— 顺序建议按"盘是否已在 OpenList 挂好"排，挂好的先做，没挂的（百度、123）先定路线。天翼、移动已补齐。
5. A3 / B3 / B7 不是「暂缓」，是并入了 A2/B2/B6；A4 / B4 / B8 根本没有这回事，界面上也不提供入口。

## 七、A1 是怎么定位到"云端哪个文件"的

举例：夸克网盘只挂了 `alist共享` 这一个目录，OpenList 里的挂载路径叫 `/薛成韵-夸克网盘`；用户在网盘页点「下载」某个文件 `A`。

1. **任务里存什么**：`jobs.mount = "/薛成韵-夸克网盘"`，条目里存 `entries.rel_path = "A"`（相对挂载点的路径，就是 OpenList 列出来的名字）。两者都是 OpenList 侧的名字。
2. **挂载点对应云端哪个目录**：读 OpenList 存储的 `addition.root_folder_id`（本项目只读，不含凭据）。夸克存储指向 `afe0a7b7…`（= `alist共享`），阿里云盘指向 `666447570190f6c7ba1349bebf41e13aa7f1f98b`（= `alist共享`）。这一步是 [`borrowed_start()`](../src/server/pandl/pool/aliyun_account.py)；配置里手填了 `root_fid` 就优先用它。
3. **逐段下钻找 fid**：从那个起始 fid 出发，按 `rel_path` 的每一段列目录、按名字匹配，拿到文件自己的 `fid`（[`quark_account.resolve()`](../src/server/pandl/pool/quark_account.py) / `AliyunAccount.resolve()`）。
4. **换链**：`download_url(fid)` → CDN 地址 + 需要的 header → aria2。

**不是全量递归扫描**：只沿 `rel_path` 逐级列目录（每一级各请求一次），不会把起点目录整棵遍历一遍。全量递归只出现在两处与任务无关的地方——直连自检挑样本的 `walk_files()`（深度 4、最多 50 个）和建任务时 OpenList 侧的 `walk()`。

所以**语义上等价于「alist共享/A」**，但实现不是拼字符串：网盘接口按 `fid` 走，路径拼串没有稳定接口（同名、改名、特殊字符都会翻车），而 OpenList 显示的名字就是云端名字，逐段匹配更可靠。装好之后按挂载路径缓存起点 `fid`，同一任务的后续文件只做"下钻 → 换链"。

兜底：`resolve()` 的候选起点依次是「配置/借来的 `root_fid`」→「账号根 `0`」→「挂载路径尾巴逐级 `_find_dir()`」。前面两个覆盖"存储根就是账号根"，最后一个是覆盖"云端目录名恰好和挂载名一样"。找不到就报「夸克盘上找不到：A」。

前提：**OpenList 侧显示的名字必须与云端一致**。如果哪天用 `Alias` 驱动改了显示名，或 OpenList 侧做了重命名映射，逐段匹配会失败（报上面那句）。

## 八、代码锚点

- 判定顺序：[pipeline.py `_link()`](../src/server/pandl/pool/pipeline.py)（分享 → `DIRECT_ROUTES` 里的本项目直连 → OpenList：有 `sign` 且无需 header 时拼它自己的 `/d/`，否则用 `raw_url`）；各家的差异只在 `DIRECT_ROUTES` 那张表里（账号池、缺凭据文案、起始目录从哪来），取链与提交是同一条路
- 分享转存与收尾：[pipeline.py](../src/server/pandl/pool/pipeline.py) 的 `_link_share()` / `_transfer()` / `cleanup_cloud()` / `_purge_cloud()` / `_drop_cloud()`（删云端：原生删 → OpenList 兜底）
- OpenList 换链：[openlist_api.py](../src/server/pandl/api/openlist_api.py) 的 `get_link()` / `mount_root_fid()` / `mount_flags()`（行级 `web_proxy`，网盘页那一列就是它）
- 各盘直连：[quark_api.py](../src/server/pandl/api/quark_api.py)、[aliyun_api.py](../src/server/pandl/api/aliyun_api.py)、[tianyi_api.py](../src/server/pandl/api/tianyi_api.py)
- 分享按网盘分派：[pipeline.py](../src/server/pandl/pool/pipeline.py) 的 `SHARE_DRIVERS` / `SHARE_VIA` / `_share_provider()` / `_share_client()`；两家协议同名，所以 `_link_share()` / `_transfer()` / 清理那段是共用的
- 链接识别：[shares.py](../src/server/pandl/api/shares.py) 的 `PROVIDERS`
- 网盘能力表：[providers.py](../src/server/pandl/api/providers.py)（`supports_direct` / `supports_shares`）

## 九、决策记录：凭据归属（2026-11-28）

结论：**维持现状**——本项目与 OpenList 各用各的凭据，本项目不读、不写 OpenList 的 cookie。

- 挂载盘文件走 A2 时，一切由 OpenList 用它自己存储里的 cookie 完成，本项目连读都读不到。
- 本项目自己的 Cookie / `refresh_token` / 扫码会话只服务两件事：分享的转存与取链（B1）、以及用户主动勾选的直连（A1）。
- 不做「Cookie 同步到 OpenList」：`POST /api/admin/storage/update` 能改、`/create` 能建影子存储，但两条都要写 OpenList 配置，而收益只是把"两份会话"降成"一份会话两家读"（分享转存仍必须本项目自己调各家的接口），代价是 OpenList 从此依赖本项目刷新。等真的遇到两边互踢再议。
- 因此 `find_fid()` / `resolve()` 这套路径解析继续保留：它只在 A1 与 B1 里用，不能因为"OpenList 也会解析"而删掉——`fs/list`/`fs/get` 都不返回 fid，解析结果出不了 OpenList。
