# Ghost 下载器 · 飞牛（fnOS）应用封装

把 [Ghost-Downloader-3](https://github.com/XiaoYouChR/Ghost-Downloader-3) 做成飞牛应用：无头常驻下载 +
轻量网页控制台 + 按需拉起原生桌面界面（noVNC），走飞牛统一网关访问，免端口。

## 能力一览

| 模块 | 说明 |
|---|---|
| 下载引擎 | Ghost Downloader v4.6.5，以应用用户运行，配置与任务存在 `@appdata`，默认下载目录是数据共享目录 |
| 网页控制台 `/app/ghost-downloader` | 加任务、进度、暂停/继续、勾选批量删除、三档筛选、深浅色主题、引擎日志 |
| 设置面板 | 默认目录 / 并发数 / 分片数 / 限速 / 同名策略 / 保留 mtime / 证书校验 / 刷新间隔，写入 GD 的 `UserConfig.json` |
| 底层更新 | 控制台里检查并原地替换 GD 运行时（下载 → 校验 → 解压 → 换目录 → 重启引擎 → 同步 payload），失败自动回滚 |
| 桌面界面 `/desktop` | 按需启动 Xvnc + 把引擎切到窗口模式，浏览器里通过 noVNC 操作原生 GUI；**分辨率跟随浏览器窗口**（拖大窗口自动重建），闲置 180s 自动回收 |
| 目录授权 | 读取 `TRIM_DATA_ACCESSIBLE_PATHS`，只允许写入已授权目录；新增授权后自动重启控制台生效 |

## 目录结构

```
manifest                 # 飞牛应用元信息（appname/version/platform...）
config/privilege         # run-as: package
config/resource          # data-share: ghost-downloader
cmd/main                 # 生命周期：prepare/start/stop/status/restart-console
cmd/*_callback           # 安装/升级/卸载/配置变更回调（config 变更会重启控制台）
app/server/main.py       # 全部后端：控制台 API + WS→VNC 桥 + 桌面会话管理
app/www/index.html       # 网页控制台（单文件，无框架）
app/www/desktop.html     # 桌面视图外壳（内嵌 noVNC + 悬浮按钮）
app/www/novnc/           # noVNC 1.6.0 静态文件
app/payload/gd.tar.xz    # Ghost Downloader Linux x86_64 运行时（版本见 payload/VERSION）
tools/update-gd.sh       # 只更新底层运行时
tools/update-app.sh      # 热替换应用本体（不卸载，保留授权与任务）
```

## 从源码构建

仓库里只放源码，两个大件（Ghost Downloader 运行时 62 MB、noVNC 9 MB）在构建前拉取：

```bash
cd ghost-downloader-fnos

# 1) 拉 Ghost Downloader 运行时（约 62 MB，写入 app/payload/）
curl -fL -o /tmp/gd.tar.xz \
  https://github.com/XiaoYouChR/Ghost-Downloader-3/releases/download/v4.6.5/Ghost-Downloader-v4.6.5-Linux-x86_64.tar.xz
mkdir -p app/payload && mv /tmp/gd.tar.xz app/payload/gd.tar.xz
echo -n 4.6.5 > app/payload/VERSION

# 2) 拉 noVNC 静态文件（约 9 MB）
./tools/fetch-novnc.sh

# 3) 生成图标（纯标准库，无 Pillow 依赖）
python3 tools/gen_icons.py .

# 4) 打包（需要飞牛的 fnpack）
fnpack build --nosign
```

产物为 `ghost-downloader.fpk`，安装：`appcenter-cli install-fpk ./ghost-downloader.fpk`。

> 也可以直接用 `./tools/update-gd.sh` 自动下载最新运行时并打包。

## 常用操作

```bash
# 改完界面/后端：热替换并重启（不丢授权）
./tools/update-app.sh --hot

# 只更新 Ghost Downloader 运行时（跟最新 release / 指定 tag / 热替换）
./tools/update-gd.sh
./tools/update-gd.sh v4.7.0
./tools/update-gd.sh latest --hot

# 打安装包（会抬 patch 版本，产物 ghost-downloader.fpk）
./tools/update-app.sh --pack
```

安装/卸载（注意：卸载会清掉应用设置里授权的目录，需要重新授权）：

```bash
appcenter-cli install-fpk ./ghost-downloader.fpk
appcenter-cli uninstall ghost-downloader
```

## HTTP 接口（都挂在统一网关同一 socket 上）

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/overview` | 任务列表 + 引擎状态 + 目录 + 更新状态 |
| GET/POST | `/api/settings` | 读写设置（含引擎重启） |
| GET | `/api/folders` | 当前可写目录 |
| POST | `/api/add` | 加任务（支持多链接、指定目录） |
| POST | `/api/action` | pause / start / remove（可带 deleteFiles） |
| GET | `/api/logs` | 引擎日志尾部 |
| GET | `/api/desktop` | 桌面会话状态 |
| POST | `/api/desktop/start` \| `/resize` \| `/stop` | 按需启停/按窗口尺寸重建桌面会话（body: `{width, height}`） |
| GET | `/desktop/ws` | WebSocket → `127.0.0.1:5921`（VNC） |
| GET/POST | `/api/update/check` \| `/apply` | 检查/执行底层更新 |

鉴权：网关校验 NAS 登录态后注入 `X-Trim-Userid`，后端只信任这个头（`GHD_DEV=1` 时跳过，仅本地调试）。

## 运行布局

- 应用代码：`/vol1/@appcenter/ghost-downloader`（`/var/apps/ghost-downloader/target`）
- 数据：`/vol1/@appdata/ghost-downloader`
  - `gd/` 运行时（启动时按版本解压，约 230 MB）
  - `gdhome/.local/share/GhostDownloader/` GD 的配置与 `tasks.jsonl`
  - `version.txt` 当前应用版本（热替换时写入）
  - `console-settings.json` 控制台设置
  - `gd.log` / `console.log` / `info.log` / `xvnc.log`
- 下载目录：数据共享目录 `/vol1/@appshare/ghost-downloader`（+ 管理员授权的其它目录）

## 已知约束

- 引擎在无头与窗口模式间切换需要重启（约 5–10 秒），任务进度从 `tasks.jsonl` 恢复
- 桌面模式占额外 ~70 MB（Xvnc），闲置即释放
- 网关必须转发 WebSocket，`/desktop/ws` 才可用（已在飞牛网关上验证可用）
- 卸载会丢失目录授权：日常发版请用 `tools/update-app.sh --hot`

## 许可与第三方组件

本仓库（fnOS 封装层：`cmd/`、`app/server/`、`app/www/index.html`、`app/www/desktop.html`、`tools/`）以 **MIT** 发布，见 [LICENSE](LICENSE)。

打包出的 `.fpk` 会额外包含两个第三方组件，分发时请遵守各自许可：

| 组件 | 许可 | 说明 |
|---|---|---|
| [Ghost Downloader](https://github.com/XiaoYouChR/Ghost-Downloader-3) | GPL-3.0 | 以独立进程调用，未修改其源码；`.fpk` 内含其二进制运行时 |
| [noVNC](https://github.com/novnc/noVNC) | MPL-2.0 | 静态文件原样 bundle，未修改 |

正因为 GPL-3.0，**分发包含 Ghost Downloader 运行时的 `.fpk` 时应一并提供其源码获取方式**（指向上游仓库即可）。
