# 转存配额：32003 的语义、按盘容量、装批与回查

只讲当前版本怎么做，不记历史版本。队列怎么排、闸怎么卡、清云端怎么删，见 [`account-queues.md`](account-queues.md)；这里只讲「转存」这一步的规则。

## 一、为什么要有这一层

2026-12-04 生产事故：`给阿嬷的情书` 转存了一个 21.49 GB 的文件（夸克盘只有 10 GB），写入成功后账号直接超额（used 23.07 GB / total 10 GB / free −11.48 GB），此后同账号**任何**转存都被拒：

```
POST /1/clouddrive/share/sharepage/save   → 200 + task_id
GET  /1/clouddrive/task?task_id=…         → {"code":32003,"message":"capacity limit[{0}]"}
```

关键语义：**夸克的 32003 判的是「账号当前是否已超额」，不是「这次要放的文件放不放得下」。**

- 转存前 used≈0，一次写 21.49 GB 进 10 GB 的盘 → 成功；
- 之后 free 是负数，连 491 MB 都被 32003 拒；
- 失败不产生副本、不消耗每日转存次数。

老逻辑把 32003 当普通错误，重试 3 次就 `failed`，任务卡死等人工点「重试」。现在的处理见第五节。

## 二、容量：一块盘一个数，按需读

容量是**每块盘（每个网盘账号）一个数**，不是全局一个数。读法只有一条，读单块盘：

```
POST {openlist}/api/fs/get   {"path": "/薛成韵-夸克网盘", "refresh": true}
→ data.mount_details.{total_space, used_space, free_space}
```

`src/server/pandl/api/openlist_api.py` 的 `mount_capacity(mount, refresh=True)` 封这一层（读不到就退回 `mount_capacities()` 的根列表读法）。只读单盘是因为 `fs/list` 根目录会把所有挂载点的驱动都问一遍，而我们只关心正在下载的那一块。

**不记账，按需读**（细节在 [`account-queues.md`](account-queues.md) 第三节）：写操作（转存成功、删副本成功）之后才重读，兜底 5 分钟一次，撞 32003 立刻置脏。读接口本身失败（限流、超时）→ 该盘读退避 60 秒，沿用上一次读数，不让读数把任务卡死。

要注意的三件事：

1. **报不出容量的盘**（驱动不给、或打开了 `hide_storage_details`）：`known=False`（移动云盘实测三个字段全空），这块盘走「探测模式」，见第四节。
2. **只认池子里用到的盘**：OpenList 里可能挂着十几块盘（本地目录、禁用存储、别的账号）。容量只对 `conf.drives` 里配了 `mount` 的盘算，其余忽略。
3. **容量以官方接口为准**（2026-12-05 实测）：夸克 `GET /1/clouddrive/member`、阿里 `POST /adrive/v1/user/driveCapacityDetails`、天翼 `GET /portal/getUserSizeInfo.action`、移动 `POST user-njs.yun.139.com/user/disk/quota/detail`（回的是 MB）。四家在删掉副本后 1 秒内就变，OpenList 的 `mount_details` 滞后约 3 分钟、`refresh=true` 催不动，所以它只当兜底。每次真读顺手记一行 `容量对账 …`（官方 / OpenList / 记账推算三列并排）。

## 三、装批：一批算好容量、一次提交

转存不是逐条做，而是**装一批、一次 `save`**：

1. 按 `queue_seq`（入队顺序，入队前已按 `dir/name` 排序）取待转存条目；
2. **同一任务 + 同一目标目录**的连续条目算一批的开始。夸克的 `save` 只接受一个 `to_pdir_fid`，所以一批天然止步于目录边界——这不是「按目录重排」，只是顺序走到目录边界就切一批；
3. 从队头累加 `size`，累计不超过该盘可用容量；装不下就停（**不跳过**，严格顺序）；
4. 整批**一次** `save_share(items=[…])`，拿到 fid 列表。

提交后必须**回查目标目录确认**：接口回 200 不等于转存成功（任务可能失败，也可能只回了 fid）。规则：

- 列一次目标目录，**按文件名认领**；目录里看不到这一条就判「未生效」，按普通失败计数（会重试，不无限等）；
- 文件号仍用提交时返回的那个（与 `items` 同序），不拿列表里的改写：139、阿里那边两套编号并不通用，拿列表里的去换链会取不到；
- 回查接口本身失败、或列出来一条名字都读不出（驱动不返回文件名）时保持乐观，按返回值记成功并记一条 warn——宁可多删一次，也不要因为查不动把一批文件判死。

一批失败**不做二分重试**：整批按错误类型处理（32003 → 写退避 + 降级探测；403 → 盘冷却；其他 → 正常失败计数）。真遇到「一批里只有一个文件有问题」再补二分。

## 四、装不下与探测模式

- **装不下就等，不设等待状态**：剩余 3 GB、队头要 4 GB 时，这一轮什么都不转，条目保持 `pending`，下一轮再读容量再试，不计 `attempts`；
- **探测模式**：容量 `known=False`，或该盘连续出现「算得够却仍 32003」，就退化成一次只转 1 个文件：成功继续、失败再退避。探测模式下不看容量数字，只看结果；
- **文件比整盘还大**（21.49 GB vs 10 GB）：容量算法永远说装不下，严格 FIFO 等于死锁。
  处理：标 `entries.overflow=1` 挪到队尾，等该盘普通文件都处理完再按体积升序试；**轮到它时还要求这块盘空闲 ≥ 90%**（`BIG_FILE_FREE_RATIO`）。
  为什么加这个门槛：夸克只校验"写之前账号是否已超额"，盘上空着有 6.7 GB 它也会放行一个 21.49 GB 的文件，
  于是账号被压成 −17.8 GB、后续全部 32003（2026-12-06 实况）。这不是跳队，是「这条永远排不进正常序列」。

## 五、32003 与 403 的处理

| 现象 | 含义 | 处理 |
|---|---|---|
| `{"code":32003,"message":"capacity limit"}` | 账号已超配额 | 该盘**写退避 60 秒**（期间照常读容量，不发起 `save`）+ 降级为一次一条；若这批全是超容量文件，`next_try_at = now + 1 小时` 止损 |
| `HTTP 403` | 同账号短时间连续 `save` 触发的 WAF 限流（实测间隔 1.2 秒就中），不是配额 | 盘级写退避：30 秒起、每次翻倍、上限 30 分钟 |
| `HTTP 401/403 + cookie/登录` | 凭据失效 | `QuarkAuthError`，事件里提示重新登录，不重试 |

两者都**不计** `attempts`：它们不是「这个文件失败了」。

## 六、字段与状态

| 位置 | 字段 | 用途 |
|---|---|---|
| `entries` | `overflow` | 0 = 普通文件，1 = 超容量队列 |
| `entries` | `queue_seq` | 入队顺序，FIFO 的唯一依据 |
| `entries` | `error` | 失败/退避的原因，界面直接显示 |
| `entries` | `transfer_state` | `pending` / `done` |
| `entries` | `cloud_fid` | 回查确认后写回，写回即视为「这一条不用再转存」 |

不改状态机：装不下、退避都还是 `pending`，只写 `error` 和 `next_try_at`，界面的筛选、计数、按钮都不用动。

## 七、代码落点

| 事情 | 位置 |
|---|---|
| 容量读数 + 对账账本 + 账号锁 | `src/server/pandl/pool/accounts.py`（`CapacityView`、`AccountState`、`Accounts`） |
| 取件、装批、转存、提交 | `src/server/pandl/pool/queues.py`（`AccountQueue.step`）→ `pipeline.py` 的 `pack_batch` / `run_batch` / `_transfer_batch` |
| 32003 识别 | `src/server/pandl/api/quark_api.py`（`QuarkCapacity`、`is_capacity_error`） |
| 入队序号 | `src/server/pandl/infra/db.py`（`_next_seq`、`queue_seq`） |
