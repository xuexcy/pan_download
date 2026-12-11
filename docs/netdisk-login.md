# 网盘账号登录

目标：在「网盘 → 网盘账号」里点一下就能登录，不用手动从浏览器 F12 复制 Cookie。
登录结果写进本项目自己的配置（`conf/settings.json` 的 `drives[].cookie` / `drives[].refresh_token`），
**不动 OpenList 的存储**。

## 现在接到哪一步

| 网盘 | 方式 | 状态 | 拿到的凭据 |
|---|---|---|---|
| 阿里云盘 | 扫码（passport 二维码） | ✅ `/api/netdisk/login/aliyun/*` | `refresh_token` → `drives[].refresh_token` |
| 天翼云盘 | 扫码（open.e.189.cn） | ✅ `/api/netdisk/login/tianyi/*` | `sessionKey`/`sessionSecret` → `data/tianyi_sessions.json` |
| 移动云盘（139） | 扫码（yun.139.com） | ✅ `/api/netdisk/login/mobile/*` | `authorization` → `drives[].authorization` |
| 夸克 | 扫码（CAS 票据换 Cookie） | ✅ `/api/quark/login/qr/*` | Cookie → `drives[].cookie` |

四家的路由是同一套形状：`POST /api/netdisk/login/{provider}/start` → `GET …/{session_id}` 轮询（只回掩码与状态）→ `POST …/claim` 一次性取走明文。provider 不在名单里点按钮**不会静默失败**：接口回 501，页面把「还没接、先用 Cookie」那句原话弹出来。

## 阿里云盘（已实现）

三步，都是 passport 域：

1. `GET https://passport.aliyundrive.com/newlogin/qrcode/generate.do?appName=aliyun_drive&fromSite=52&appEntrance=web`
   → `content.data` 里的 `t`（时间戳）、`ck`（轮询凭据）、`codeContent`（画成二维码的内容）；
2. `POST https://passport.aliyundrive.com/newlogin/qrcode/query.do?appName=aliyun_drive&fromSite=52&_bx-v=2.0.31`
   form 传 `t`、`ck` → `qrCodeStatus`：`NEW` 待扫 / `SCANED` 已扫待确认 / `CONFIRMED` 已确认 / `EXPIRED` / `CANCELED`；
3. 确认后 `data.bizExt` 是 **base64 包着的 GB18030 JSON**，里面 `pds_login_result.refreshToken` 就是长期凭据
   （顺带 `nickName` 用来在页面上打个招呼）。

实现：`src/server/pandl/pool/aliyun_login.py`（会话与判定）+ `src/server/pandl/api/aliyun_login_api.py`（官方接口）（会话在内存里、3 分钟过期、轮询只回掩码，
`claim` 一次性取走明文）；路由 `src/server/pandl/web/netdisk_login_routes.py`。
协议来源两处独立实现互相对过：飞牛应用市场那个阿里云盘 App 解出来的 `server.mjs`
（见 `.agent/fnos_recon/FINDINGS.md`），以及社区项目 `ImYrS/aliyundrive-qr-login`。

## 天翼云盘（已实现）

从飞牛的天翼云盘 App 里抽出来的流程（`cloudpan189_server.mjs`，`.agent/fnos_recon/FINDINGS.md` 有摘要）：

1. `GET https://cloud.189.cn/api/portal/unifyLoginForPC.action?appId=9317140619&clientType=10020&returnURL=…`
   跟重定向，从 `finalUrl` 的 query 里拿 `lt` / `reqId`（拿不到就正则扫页面里的 `lt="…"`）；
2. `POST https://open.e.189.cn/api/logbox/oauth2/getUUID.do`（form `appId`，header 带 `REQID` / `lt`）
   → `uuid`、`encryuuid`；
3. 二维码图片直接由 `GET https://open.e.189.cn/api/logbox/oauth2/image.do?uuid=…&REQID=…` 给出（content-type 就是图片）；
4. `POST https://open.e.189.cn/api/logbox/oauth2/qrcodeLoginState.do`（form 里 `uuid` / `encryuuid` / `paramId` / `date`）
   → `status`：`0` 已确认 / `-106` 等待 / `-11002` 已扫待确认 / `-11001`、`-20099` 过期；
5. 确认后拿 `redirectUrl` 去 `POST https://cloud.189.cn/api/getSessionForPC.action?...&redirectURL=…`
   → `sessionKey`（XML 或 JSON 都解析一遍）。

## 移动云盘 139（已实现）

飞牛应用里的实现（`yun139_server.mjs`）分两段：

1. `GET https://yun.139.com/orchestration/auth-rebuild/key/v1.0/getRsaPublicKey` 拿 RSA 公钥，
   本地生成 `sid` / `deviceID`，用 RSA 把 `AUTH_KEY` 加密成 `mcloud-skey`；
2. 二维码内容是 `https://yun.139.com/w/#/qrcLogin?sID=<sid>&dID=<deviceID>&cType=9`，
   轮询 `POST https://user-njs.yun.139.com/user/thirdlogin`（AES-256-CBC 信封 + 签名），
   成功回 `authorization = base64("pc:" + account + ":" + token)`；
   状态码 `200059541` 等待 / `548` 已扫 / `542` 过期 / `549` 取消。

## 安全约束（已落地的部分）

- 凭据只回掩码：`GET /api/config` 里 `refresh_token` 与 `cookie` 都走 `settings.mask`，
  页面把掩码原样提交回来等于「没改」；
- 明文只在 `claim` 这一步出现一次，轮询响应里永远是掩码；
- 数据库文件 `0600`、日志里不写凭据；
- 会话只在进程内存里，二维码 3 分钟过期，关弹窗即作废。

## 凭据给谁用：已定，只进本项目

2026-11-25 定：**登录拿到的凭据只写进本项目自己的配置，不碰 OpenList 的存储**
（OpenList 那边继续各管各的，本项目对它保持只读）。也就是说：

- 阿里云盘：`refresh_token` 存 `drives[].refresh_token`；
- 天翼云盘：扫码会话（`sessionKey`/`sessionSecret`）存 `data/tianyi_sessions.json`，由 `infra/session_store.py` 读写，
  直连时由 `pool/tianyi_account.py` 带进 `api/tianyi_api.py` 的签名；
- 移动云盘：`authorization` 存 `drives[].authorization`；
- 四家的直连适配器都已落地（`api/providers.py` 里 `direct=True`），登录完就能在网盘页把「下载链接提供方」选成本项目。
  凭据没填时后端直接拒掉直连，不会先建任务再失败（见 [`gotchas.md`](gotchas.md) 的「登录成功 ≠ 立刻能下」）。

## 每种盘只摆它真会用的凭据

「网盘账号」那一列叫**凭据**，不是 Cookie：

| 网盘 | 那一格写什么 | 弹窗里显示什么 |
|---|---|---|
| 夸克 | 已登录（Cookie）/ 未登录 | Cookie 输入框 + 夸克扫码 |
| 阿里云盘 | 已登录（refresh_token）/ 未登录 | 只有 refresh_token（+ 阿里云盘扫码） |
| 天翼 | 已登录（access_token + refresh_token）/ 未登录 | 两个输入框（access_token 隐藏）+ 天翼扫码 |
| 移动 | 已登录（authorization）/ 未登录 | authorization 输入框 + 移动扫码 |

阿里云盘**没有**要用 Cookie 的地方（它的 OpenAPI 认 refresh_token），所以那一行不摆 Cookie 输入框；
四家都摆的是「真正会被读」的那一格：夸克 Cookie、阿里 refresh_token、天翼 access_token + refresh_token、移动 authorization。
