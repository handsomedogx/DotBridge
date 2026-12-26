# DotBridge

小豆专用的 Windows 远程操作控制台。小豆在浏览器里观察截图、选择动作、查看回执，再主动刷新。DotBridge 只执行明确请求，不运行模型、任务规划、调度、自动点击循环、连续视频流或移动端服务。控制台、FastAPI 和 Windows 适配器共用一个进程。

## 在这台电脑上启动

请在已登录且未锁屏的 Windows 交互桌面上，以普通用户身份打开 PowerShell，进入 DotBridge 目录。本机已准备好独立的 `.venv` 和 `.env`。

```powershell
.\.venv\Scripts\python.exe -m app.main
```

打开 [本机控制台](http://127.0.0.1:8765/)，输入本地 `.env` 中的 `DOTBRIDGE_PASSWORD`。口令只交给可信操作者，请通过安全渠道另行提供。查看口令后先关掉显示口令的窗口，再获取桌面截图。

首次在新目录安装时，使用 Python 3.13 和 uv，建议 Windows 11。Windows 10 需支持每显示器 DPI 感知 V2。

```powershell
uv venv --python 3.13
uv pip install -r requirements.txt
.\.venv\Scripts\python.exe -m app.main --init
.\.venv\Scripts\python.exe -m app.main
```

`--init` 生成随机口令并创建 `.env`，已有文件不会被覆盖。缺少口令或口令不足 24 个字符会拒绝启动。修改配置后需重启，重启将清除会话、租约、画面、日志和去重记录。环境变量优先于 `.env`，默认值见 [.env.example](.env.example)。

## 小豆的操作顺序

1. 登录，确认设备名、桌面尺寸和 DPI，点 **获取控制权**。独占控制默认 90 秒，按需点 **续期控制**。登录默认有效 1 小时。
2. 点 **获取截图**。自适应模式在 1600 × 1000 内等比缩小并压缩为 JPEG。原始分辨率使用 PNG。指定区域采用虚拟桌面物理像素，左侧或上方副屏的起点可以为负数。
3. 在原生图片上点选，或输入 **图片 X / 图片 Y**。核对物理坐标后再点单击、双击、右击或滚动。选点本身不会操作桌面。选点后点 **放大** 会以该位置为中心放大，可滚动查看或进入全屏。点百分比恢复适应窗口。
4. 键盘页可发送单键或组合键，如 `Enter`、`Ctrl+A`、`Alt+Tab`。文字页用 SendInput 发送 Unicode 文本。应用页只可启动系统计算器和记事本。Windows 可能把新窗口放在后台，发送按键或文字前请截图确认前台窗口和输入焦点。
5. 收到“已发送”后，再点 **获取截图** 观察结果。界面每 5 秒查询一次设备和控制状态，不会自动截图或自动续期。画面默认 30 秒有效，允许连续明确动作。新截图替换旧帧，租约到期、释放、停止、注销或显示器布局及 DPI 改变均会使原帧失效。
6. 用完点 **释放控制** 和 **退出登录**。任何已登录会话都可点 **停止控制** 撤销当前租约和画面。需要重新申请控制权才能继续。已经送达 Windows 的输入无法撤销。

## 临时 HTTPS 外网访问

本地验收通过后，先在当前服务的终端按 `Ctrl+C`，然后运行以下命令。同一个端口只启动一个实例。

```powershell
.\.venv\Scripts\python.exe -m app.main --tunnel
```

- 需要 PATH 中的 `cloudflared.exe`。使用启动输出里的 **Quick Tunnel** 完整 HTTPS 地址。每次重启会生成新的 `trycloudflare.com` 子域名。临时地址只适合测试，连接质量取决于本机网络及 Cloudflare。见 [Cloudflare Quick Tunnels](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)。
- 默认使用 DotBridge 的随机口令登录。未登录时只提供登录页面及静态资源。**可选邮箱验证**可在 `.env` 中将 `DOTBRIDGE_ALLOWED_MAIL` 设为一个指定邮箱，再启动隧道。需要 cloudflared 2026.9.2 或更新版本，访客先完成 Cloudflare 邮箱验证码验证，再登录 DotBridge。未提供邮箱时没有这一层验证。
- 服务独占绑定 `127.0.0.1` 后才启动专属隧道，只接受当次精确域名和 HTTPS 转发。本机和外网的会话隔离。已有 cloudflared 配置文件时停止创建临时隧道，不会替换其他服务的配置。若网络依赖 `HTTPS_PROXY`，启动器短暂使用本机随机端口把注册请求转交给固定的 Cloudflare 注册接口，建立隧道后关闭。没有修改系统代理、DNS、防火墙或注册开机服务。
- **关闭外网**可以在启动窗口按 `Ctrl+C`。如在后台运行，在本项目目录执行 `.\Stop-DotBridge.ps1`。自定义端口需附加 `-Port 端口号`。脚本核对监听进程、命令行和项目虚拟环境，仅停止本项目服务及其专属隧道。之后可用不带 `--tunnel` 的命令恢复本机模式。网页停止控制只撤销当前控制权，服务仍会运行。

## 权限与边界

- 只允许同源请求。POST 使用 JSON，校验 Host 与 Origin。除登录外还需会话 Cookie 和 `X-CSRF-Token`。远端使用 Secure、HttpOnly、SameSite=Strict 的主机专用 Cookie。60 秒内 8 次口令错误后暂时限制登录。
- 控制者具有当前 Windows 用户的桌面操作能力。服务无命令执行接口，启动应用使用固定系统路径，拒绝路径、命令和额外参数。**应用允许列表只约束启动接口**，桌面操作本身仍可通过系统界面打开其他程序。只授权可信使用者。锁屏、安全桌面和高权限窗口可能无法截图或接收输入。
- 截图只在响应和浏览器内存中传递，响应禁止缓存。操作日志在内存中保留最近 80 条，仅含时间、动作类别和状态，无输入文字、按键内容或认证凭证。`.env`、本地截图、验收文件及日志由 Git 忽略。
- 单进程、单工作器，控制权按浏览器会话独占。同一浏览器的多个标签页共享会话，建议只在一个标签页操作。状态轮询与动作不会自动续期。无需数据库和 WebSocket。本项目与 AllRound 的进程、端口、凭证、配置文件和虚拟环境独立。不同程序操作的是同一 Windows 桌面，避免同时驱动鼠标键盘。

## HTTP 接口

同源前缀为 `/api`，POST 请求需带准确的 `Origin`、`Content-Type: application/json` 和长度，正文上限 32 KiB。登录后由浏览器保存 Cookie，将响应的 `csrf` 放入后续 POST 的 `X-CSRF-Token` 请求头。

| 接口 | 参数或返回 |
| --- | --- |
| POST `/login`、`/logout` | 登录提交 `password`，退出提交 `{}` |
| GET `/status`、`/logs` | 登录后获取设备、控制状态、当前帧 ID、CSRF 令牌或操作日志 |
| POST `/control/acquire`、`/control/release`、`/control/stop` | 提交 `{}`，返回 `state` 和剩余秒数 `seconds` |
| POST `/screen` | `mode` 为 `auto` 或 `raw`，可选 `region` 含 x、y、width、height。返回 `frame_id`、`screen`、`region`、图片宽高、有效秒数及图片 Data URL |
| POST `/action` | 提交当前 `frame_id`、唯一 UUID `action_id`、`type` 和对应字段。成功返回 `status=sent`，鼠标动作另返回实际物理坐标 `physical` |

动作字段见 [models.py](app/api/models.py)。`click` 需要图片像素 x、y，可选 button、count。`scroll` 需要 x、y、steps（向上为正，每次 1 至 20 格）。`key` 需要小写键名数组 keys，可用键名见 [windows.py](app/adapters/windows.py)。`text` 需要 text，最多 2000 字符。`launch` 只接受 app 为 `calculator` 或 `notepad`。

浏览器按图片实际边框内的相对位置计算图片像素，服务端按像素中心映射。横向公式为 `region.x + floor((x + 0.5) * region.width / image.width)`，纵向同理。坐标必须是整数，越界或落在多屏空隙会被拒绝。发送 Windows 输入前先占用动作 ID，防止部分执行后被重放。去重记录在进程内至少覆盖一次会话时长。遇到网络超时，应先观察，避免为同一动作生成新的 ID 盲目重试。

| HTTP 状态 | 意义 |
| --- | --- |
| 401 / 403 | 登录失效或口令有误 / 来源或 CSRF 校验失败 |
| 409 | 过期或已替换的画面、重复动作 |
| 422 / 423 | 参数或坐标无效 / 没有独占控制权 |
| 429 / 503 | 触发登录限制 / 桌面不可用或输入未完整发送 |

## 验收

```powershell
uv pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m pytest -q
```

自动化测试使用模拟桌面及本地隧道替身，不驱动真实输入。已有 Chromium 时可设置 `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`。缺少浏览器时会跳过浏览器测试。

本机实测通过控制台启动 Windows 计算器，切换到标准模式，先取自适应截图，再按顺序选点并单击 C、1、5、7、×、2、3、=。在 1920 × 1080 桌面、1600 × 900 截图、918 像素预览宽度下，8 次光标回读均与映射值相同。用原始分辨率重新截取计算器区域，显示 **157 × 23 = 3,611**。独立请求验证未登录返回 401，30 秒后使用过期帧返回 409，重放动作 ID 返回 409。
