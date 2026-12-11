# 部署：飞牛 NAS

正式环境就一台：飞牛 NAS（`xcy-fnOS`，`192.168.1.100`），目录 `/vol2/1000/xuechengyun_project/pan_download`，整站开在 **8770**（`http://192.168.1.100:8770/`）。开发机（macOS）上的 `.venv` 只是本地调试用，不参与部署。

## 一句话结构

仓库即部署：`src/`、`conf/`、`data/` 都按仓库布局就地读（见 [`structure.md`](structure.md)），`pip install -e .` 只负责让 `pandl` 可 import。所以部署 = 把仓库拷过去 + 一个 venv + 一个 systemd 单元；没有打包、没有镜像。

## 本机/开发机启停：`bin/`

开发机上不想常开一个前台终端，用仓库根的三个脚本后台跑（正式环境仍走下面的 systemd 单元，两边别混用，否则抢同一个端口）：

```bash
bin/start.sh      # 后台起，PID 写进 data/pan_download.pid
bin/stop.sh       # 先 SIGTERM 让它收尾，15 秒不退再 SIGKILL
bin/restart.sh    # stop + start
```

- 监听地址还是 `PAN_DL_HOST` / `PAN_DL_PORT` 那套，命令行里带上就只对这一次生效：`PAN_DL_HOST=0.0.0.0 bin/start.sh`。
- 已经在跑时 `start.sh` 不动它，只报 PID；要换进程用 `restart.sh`。PID 文件是旧的（进程早就没了）会自动清掉再起。
- `stop.sh` 动手之前核对身份：先看命令行里有没有 `pandl.server`，受限环境读不到命令行就退一步看进程的工作目录是不是仓库根；PID 已经被别的进程复用时**不杀**，只清 PID 文件并退出 1。
- 进程日志仍按配置落到 `data/logs/server.log`；`data/logs/nohup.log` 只兜"服务接管日志之前"的那几行（配置写错、import 失败），启动失败时脚本会把这两个文件的尾部一起打出来，并且删掉写了一半的 PID 文件。
- 脚本不认 systemd 的状态：NAS 上照旧 `sudo systemctl restart pan_download`。

## 前置条件

- **Python 3.12**：`python3.12`（3.12.4）。系统默认的 `python3` 是 3.11，本项目要 3.12+，建 venv 时别用错。
- **装依赖走清华源**：NAS 上 `https://pypi.org` 直连被重置（`curl: (56) Recv failure`），`pip` 必须带 `-i https://pypi.tuna.tsinghua.edu.cn/simple`（实测 200）。
- **OpenList 与 aria2 都是飞牛应用中心装的**，没有 systemd 单元（`systemctl status aria2` → 找不到），由飞牛自己拉起。所以本服务的单元**不写 `After=aria2`**：它们起晚了，页面上的灯先红后绿，不影响进程活着。
- `/vol2` 是独立 LVM 卷，单元里用 `RequiresMountsFor=` 等它挂好——挂不上就不启动，免得起来以后 `conf/`、`data/` 全是空的。

## 配置：带非密基线，凭据自己带

`conf/pool.yaml` 是唯一从开发机带过去的配置文件——只放非密基线（OpenList 地址、aria2 那套、容量阈值），把指向 NAS 自己的地址从局域网 IP 换成 `127.0.0.1`：

```bash
sed -i 's#http://192\.168\.1\.100:#http://127.0.0.1:#g' conf/pool.yaml
```

网页保存的东西（各盘 Cookie / 令牌、访问码口令摘要、页面上改过的开关）写在 **`data/settings.json`**（0600）：它既是凭据又是用户数据，所以跟 `data/` 一起走，`rsync` 两道都排掉（`--exclude 'data'`、`--exclude 'conf'`）。生产首次上线有两种填法：在网盘页一条条重填，或把开发机那份手工带一次——

```bash
scp data/settings.json 192.168.1.100:/vol2/1000/xuechengyun_project/pan_download/data/settings.json
ssh 192.168.1.100 'chmod 600 /vol2/1000/xuechengyun_project/pan_download/data/settings.json'
```

老版本把覆盖层放在 `conf/settings.json`；升级时在 NAS 上搬一次就沿用原有凭据（权限不用重设）：

```bash
mv conf/settings.json data/settings.json
```

改完是这三处：

- `openlist.base_url` → `http://127.0.0.1:5255`（OpenList 监听 `*:5255`）
- aria2 那套（`飞牛`）的 `rpc_url` → `http://127.0.0.1:6800/jsonrpc`（aria2 监听 `0.0.0.0:6800`）
- 同一套的 `dest_dir` 不动：`/vol2/@team/家庭共享_薛成韵/下载/aria2/pan_download`，就是 aria2 那台机器上的落盘根（`/var/apps/aria2/var/aria2.conf` 里 `dir=/vol2/@team/家庭共享_薛成韵/下载/aria2`）

`data/` **不拷**：生产从空库开始，开发库里的测试任务不该跟着上生产。第一次起进程时自己会建 `data/pool.db` 与 `data/logs/`。

## 步骤

在开发机（仓库根）同步代码，排除的东西都是"本机专用"或"生产自己管"的：

```bash
rsync -a --delete \
  --exclude '.venv' --exclude '.git' --exclude '.agent' --exclude 'data' \
  --exclude 'conf' --exclude '.pytest_cache' --exclude '__pycache__' --exclude '*.egg-info' \
  --exclude '.DS_Store' --exclude '.dsh-vision-router' --exclude '.token.tmp' \
  ./ 192.168.1.100:/vol2/1000/xuechengyun_project/pan_download/
```

`--delete` 不会碰 `data/`、`.venv/`——它们被 `--exclude` 保护着（没用 `--delete-excluded`）。`conf/` 也是排掉的：第一次按上一节手工带过去，之后更新代码不再覆盖它，免得把 NAS 上改过的地址/开关盖回开发机的值。

然后在 NAS 上装依赖：

```bash
ssh 192.168.1.100
cd /vol2/1000/xuechengyun_project/pan_download
python3.12 -m venv .venv
.venv/bin/pip install -e . -i https://pypi.tuna.tsinghua.edu.cn/simple
```

首次部署要先有 `conf/pool.yaml`（见上一节）；`data/` 留空，凭据覆盖层 `data/settings.json` 等起来后在网盘页填，或手工带一次。

## 服务单元

`/etc/systemd/system/pan_download.service`（`sudo` 写，`root` 拥有）：

```ini
[Unit]
Description=pan_download 多网盘下载池 (:8770)
After=network-online.target
Wants=network-online.target
# /vol2 是独立卷，必须等它挂好再启动，否则 conf/、data/ 都读不到
RequiresMountsFor=/vol2/1000/xuechengyun_project/pan_download

[Service]
Type=simple
User=xuechengyun
Group=Users
WorkingDirectory=/vol2/1000/xuechengyun_project/pan_download
# 只给局域网用：0.0.0.0 才能从别的机器打开；不设就只听 127.0.0.1
Environment=PAN_DL_HOST=0.0.0.0
Environment=PAN_DL_PORT=8770
Environment=PYTHONUNBUFFERED=1
ExecStart=/vol2/1000/xuechengyun_project/pan_download/.venv/bin/python -m pandl.server
# 崩了自动拉起
Restart=always
RestartSec=3
StandardOutput=append:/var/log/pan_download.log
StandardError=append:/var/log/pan_download.log

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pan_download
sudo systemctl restart pan_download     # 更新代码后只重启这一句
```

监听地址不写死在代码里（`src/server/pandl/server.py` 的 `bind()`）：默认 `127.0.0.1:8770`，要靠 `PAN_DL_HOST` / `PAN_DL_PORT` 才放开。值写错（不是整数、超出 1–65535）直接报错退出，不静默退回默认——端口被占了却还听不见，比报错难查得多。

## 日志

- `data/logs/server.log`：进程日志，按天切、留 `logs.keep_days` 天（默认 15），uvicorn 的访问日志也在这里。任务日志在 `data/logs/jobs/<id>.log`，跟着任务记录一起活。
- `/var/log/pan_download.log`：只有应用接管日志之前的那几行（import 失败之类）。正常跑起来以后这里基本是空的。
- `systemctl status pan_download` / `journalctl -u pan_download -n 50`：单元自己的启停与崩溃原因。

## 部署后验收

在 NAS 上：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8770/    # 200
curl -s http://127.0.0.1:8770/api/health/openlist                  # level=green, mounts=10
curl -s http://127.0.0.1:8770/api/health/aria2                     # level=green, 1.36.0
curl -s http://127.0.0.1:8770/api/overview                         # jobs 为空, aria2=飞牛
```

再从局域网打开 `http://192.168.1.100:8770/`：四个页面（`/`、`/drives`、`/settings`、`/logs`）都回 200，顶栏 OpenList 灯绿，建一条任务后任务详情的 aria2 灯绿，就算落地了。

## 更新与回滚

更新 = 覆盖代码 + 重启；`conf/`、`data/` 既不在 `--delete` 的范围里、也不会被覆盖，配置与任务库都留着：

```bash
rsync -a --delete --exclude ... ./ 192.168.1.100:/vol2/1000/xuechengyun_project/pan_download/
ssh 192.168.1.100 'sudo systemctl restart pan_download'
```

- 只改配置**不用重启**：设置页保存时热换 `AppState`。
- 生产**没装** `fastmcp`（它是可选 extra）：`.venv/bin/pip install -e '.[mcp]'` 才会挂 `/mcp`。不装时整站照常跑，设置页那盏 MCP 灯是红的、`/mcp` 不挂载。
- **加了新依赖**才需要再跑一次 `.venv/bin/pip install -e . -i <清华源>`。
- 回滚：先把 `conf/`、`data/` 打包（本机放 `.agent/agent_bak/`），代码退回上一个能跑的提交重新 rsync，再重启。

## 访问码现在没开

整站对 `192.168.1.x` 敞开，谁在这个网段里谁就能改配置、建任务、删云端副本。要不要开访问码（设置页「访问控制」，开了整站挡住、接口回 401）取决于这个网段里还有什么设备；开了以后 `request.client.host` 的限速逻辑不受影响，因为这里没有反向代理，请求来源就是真实地址（见 [`todo.md`](todo.md) 的「访问码」一节）。
