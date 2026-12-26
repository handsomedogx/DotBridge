# DotBridge

小豆专用的 Windows 远程操作控制台。外部 AI 在浏览器里观察截图、明确下达动作，再核对返回的画面。DotBridge 只执行请求，不运行模型、任务规划、调度、自动点击循环、连续视频流或移动端服务。控制台、FastAPI 和 Windows 适配器共用一个进程。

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

1. 登录，确认设备名、桌面尺寸和 DPI，点 **获取控制权**。独占控制默认 90 秒，主动截图、观察和执行动作会续期。空闲自动释放。登录默认有效 1 小时，续期不会延长登录会话。
2. 点 **获取截图**。自适应模式在 1600 × 1000 内等比缩小并压缩为 JPEG。原始分辨率使用 PNG。指定区域采用虚拟桌面物理像素，左侧或上方副屏的起点可以为负数。
3. 默认 **人工模式** 在图上选点，再用按钮执行。切换到 **AI 模式**，在图片上单击、右击或滚轮滚动会直接发送。滚动格数由鼠标面板指定。浏览器快速双击预览只处理第一次单击，预览图没有绑定远程 `dblclick`。需要双击时，在坐标表单填入 **图片 X / 图片 Y** 后点 **双击**，或用 JSON 发送一次 `count: 2`。
4. 键盘页可发送单键或组合键，如 `Enter`、`Ctrl+A`、`Alt+Tab`。文字页用 SendInput 发送 Unicode 文本。应用页只可启动系统计算器和记事本。Windows 可能把新窗口放在后台，发送按键或文字前请截图确认前台窗口和输入焦点。
5. 两种模式默认 **动作后截图**。普通动作等待时间可在面板调为 0–1000 毫秒，默认 150 毫秒。启动应用会单独等待新窗口出现、可见、有焦点且在前台，最长 8 秒。动作 POST 返回回执及图片元数据，浏览器再用同一登录会话 GET 二进制图片。等待期间保留旧图并标为不可操作，收到新图且解码完成后才允许下一步。画面默认有效 30 秒。关闭回图后需手动截图。
6. 用完点 **释放控制** 和 **退出登录**。任何已登录会话都可点 **停止控制** 撤销当前租约和画面。需要重新申请控制权才能继续。已经送达 Windows 的输入无法撤销。

### JSON 命令与观察

在 **AI 模式 → 示例与参数** 中可查看单击、双击、键盘、文字和批量按键的 JSON 及参数说明。**复制 JSON** 和 **填入** 均不会执行动作。检查参数后点 **执行命令**。校验失败时查看字段路径，如 `actions[1].keys[0]` 表示第二步的第一个按键。图片坐标从当前操作图的左上角算起，示例使用当前图片中心。面板自动附加帧 ID 和新动作 ID。以下各行应分别执行。

```jsonl
{"type":"click","x":800,"y":600}
{"type":"click","x":80,"y":60,"count":2}
{"type":"key","keys":["ctrl","a"]}
{"type":"text","text":"你好，小豆"}
[{"type":"key","keys":["1"]},{"type":"key","keys":["5"]},{"type":"key","keys":["7"]}]
```

- 单条动作支持原有五类输入。批次仅接受 2–8 个单键动作，允许数字和 `add / subtract / multiply / divide / decimal`，不允许批量点击、启动程序、文本、组合键、回车或任意命令。服务先验证整组，键间至少等 60 毫秒。遇到错误或变化即暂停，不自动恢复。
- 批次逐步检查前台窗口、进程、焦点控件、位置、显示器布局及所选区域的视觉差异。建议把区域限定在目标窗口，避免其他应用更新引起暂停。守卫按 96 × 64 网格比较原图，任一色道差值达到 16 视为格子变化。整体变化达到 4% 或局部 11 × 11 网格有约三分之二变化就暂停。该检查无法识别所有细小变化或两次检查之间的瞬时切换，也不判断业务语义。对焦点和结果敏感的操作应单步核对。
- **高清观察** 使用独立的只读 PNG，可选全桌面或物理区域，支持原图尺寸、适应窗口、缩放和滚动。观察图不能发送动作，也不会替换正在操作的帧。需要点击局部画面时，在主预览选择 **指定区域** 并获取截图。主预览支持全屏和缩放，点百分比恢复适应窗口。
- 回执展示动作 ID、状态、完成数量、服务端耗时、浏览器往返耗时、响应正文大小、帧 ID、原屏和图片尺寸、实际物理坐标及截图范围。自动回图的正文大小合计 JSON 与二进制图像，不含 HTTP 头和 TLS 开销。
- 启动应用时，服务按系统路径或 Windows 应用包身份核对新窗口，连续三次确认处于前台，并在截图前后复核。若系统拒绝激活、复用旧窗口或用户切换窗口，可能返回暂停。检查任务栏并手动截图，避免重复启动。**已发送**仅表示输入已送达，无法保证应用已处理完毕。

### 网关错误和执行结果回查

1. 控制台先读取 HTTP 状态码。遇到动作请求超时、连接中断、502、非 JSON 响应或重复 ID 时，旧画面保持锁定，只用原 `action_id` 发起只读查询。不会重试输入。回执尚未生成或仍在执行时会短暂复查，最多共三次。
2. 点 **查询动作状态**，保留自动填入的 ID 或输入同一登录会话内的完整 UUID，再点 **查询回执**。可核对发送数量、状态、实际坐标和原回图 ID。找不到记录不能证明动作未执行。
3. 点 **截图核对** 重新观察。收到回执后若仅图片请求失败，原动作状态仍保留。401 需重新登录，403 请核对域名和会话。执行请求超时为 20 秒，单次回查为 5 秒，读图为 12 秒。

## 固定 HTTPS 域名

使用启动时 **Named Tunnel** 输出的完整 HTTPS 地址。如需迁移，按照 [Cloudflare Tunnel 配置指南](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/get-started/create-remote-tunnel/) 创建 DotBridge 专属的远程管理隧道，把完整主机名的路由指向 `http://127.0.0.1:8765`，保留原始 Host。按需给整个域名加 [Cloudflare Access 策略](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)。DotBridge 的登录校验始终保留。

在本机 `.env` 中填写 `DOTBRIDGE_CF_TUNNEL_TOKEN`（隧道连接令牌）和 `DOTBRIDGE_CF_HOSTNAME`（完整主机名，不带协议、端口或路径）。更换配置后先停止本项目，再启动。

```powershell
.\Stop-DotBridge.ps1
.\.venv\Scripts\python.exe -m app.main --named-tunnel
```

固定域名只接受精确主机名和 HTTPS 转发。启动器通过 [子进程环境变量](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/run-parameters/) 传递令牌，命令行不含令牌。两个值缺少任一项时不会启动固定隧道，也不会自动降级到临时地址。不要把令牌发到聊天或提交到 Git。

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
- 服务只在内存保留最新主帧和最新高清观察帧。图片响应禁止缓存。新图替换、帧过期、释放、停止或退出后不能再读取旧图。操作日志只保留最近 80 条。动作回执限同一登录会话查询，退出、过期或重启后不再可用。日志和回执不含文字输入、按键内容或凭证。`.env`、本地截图、验收文件及日志由 Git 忽略。
- 单进程、单工作器，控制权按浏览器会话独占。同一浏览器的多个标签页共享会话，建议只在一个标签页操作。每 5 秒仅查询状态，不自动续期或截图。无需数据库和 WebSocket。本项目与 AllRound 的进程、端口、凭证、配置文件和虚拟环境独立。不同程序操作的是同一 Windows 桌面，避免同时驱动鼠标键盘。

## HTTP 接口

同源前缀为 `/api`，POST 请求需带准确的 `Origin`、`Content-Type: application/json` 和长度，正文上限 32 KiB。登录后由浏览器保存 Cookie，将响应的 `csrf` 放入后续 POST 的 `X-CSRF-Token` 请求头。

| 接口 | 参数或返回 |
| --- | --- |
| POST `/login`、`/logout` | 登录提交 `password`，退出提交 `{}` |
| GET `/status`、`/logs` | 登录后获取设备、控制状态、当前帧 ID、CSRF 令牌或操作日志 |
| POST `/control/acquire`、`/control/release`、`/control/stop` | 提交 `{}`，返回 `state` 和剩余秒数 `seconds` |
| POST `/screen` | `mode` 为 `auto` 或 `raw`，可选 `region` 含 x、y、width、height。返回 `frame_id`、`screen`、`region`、图片宽高、有效秒数、`image_url`、`mime_type` 和 `image_bytes` |
| POST `/observe` | 可选 `region`，返回原尺寸 PNG 的元数据。观察帧不参与控制 |
| GET `/frames/{frame_id}` | 用会话 Cookie 获取 `image_url` 指向的 JPEG 或 PNG 二进制。每次核验登录、独占控制权和帧有效期。仅凭 URL 无法读图，读图不会续租 |
| GET `/actions/{action_id}` | 同会话只读回查。返回状态、原因、已发送步数、总步数、耗时、物理坐标及回图 ID。无回图时 `frame_id` 为空。查询不会截图或续租 |
| POST `/execute` | 提交 `frame_id`、唯一 UUID `action_id`、`actions` 数组、可选 `wait_ms` 和 `refresh`。消费一次操作帧。返回 `action_id`、`status`、`reason`、`completed`、`total`、`physical`、`elapsed_ms`、`control` 和新 `frame` 或 null |
| POST `/action` | 兼容第一版的单动作接口，提交 `frame_id`、唯一 UUID `action_id`、`type` 和对应字段。仅返回发送状态和坐标，由调用方管理截图 |

动作字段见 [models.py](app/api/models.py)。`click` 需要图片像素 x、y，可选 button、count。`scroll` 需要 x、y、steps（向上为正，每次 1 至 20 格）。`key` 需要小写键名数组 keys，可用键名见 [windows.py](app/adapters/windows.py)。`text` 需要 text，最多 2000 字符。`launch` 只接受 app 为 `calculator` 或 `notepad`。

浏览器按图片实际边框内的相对位置计算图片像素，服务端按像素中心映射。横向公式为 `region.x + floor((x + 0.5) * region.width / image.width)`，纵向同理。坐标必须是整数，越界或落在多屏空隙会被拒绝。发送 Windows 输入前先占用动作 ID，防止部分执行后被重放。去重记录在进程内至少覆盖一次会话时长。遇到网络超时，应先观察，避免为同一动作生成新的 ID 盲目重试。

| HTTP 状态 | 意义 |
| --- | --- |
| 401 / 403 | 登录失效或口令有误 / 来源或 CSRF 校验失败 |
| 404 | 图片已失效，或当前会话查不到该动作 |
| 409 | 过期或已替换的画面、重复动作 |
| 422 / 423 | 参数或坐标无效 / 没有独占控制权 |
| 429 / 503 | 触发登录限制 / 桌面不可用或输入未完整发送 |

`/execute` 返回 HTTP 200 时仍需读取 `status`。可能为 `sent`（已发送）、`paused`（暂停）或 `unknown`（无法确定发送结果）。回查另可返回 `pending`（执行中）。`reason=capture_failed` 表示动作已发送但回图失败，应单独获取截图。`launch_timeout`、`launch_unconfirmed` 或 `launch_focus_lost` 表示无法确认前台目标，服务不会把其他前台窗口的截图作为启动成功的回图。

## 验收

```powershell
uv pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m pytest -q
```

自动化测试使用模拟桌面及本地隧道替身，不驱动真实输入。已有 Chromium 时可设置 `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`。缺少浏览器时会跳过浏览器测试。

在独立 Windows 标准计算器实测。1920 × 1080 桌面压缩为 1600 × 900，浏览器预览宽 871 像素。点击清除后改用 316 × 524 的计算器区域，批量发送 1、5、7，再直接点 ×、2、3、=。鼠标物理坐标均与光标回读一致，等号动作自动返回的截图显示 **157 × 23 = 3,611**。未登录返回 401，30 秒自然过期和重复动作均返回 409，释放后返回 423。

独立二进制读图版本实测，计算器新窗口进入前台并返回元数据耗时 709 毫秒。JPEG 为 410,882 字节，同图 Base64 编码需 547,844 字节，图像正文缩减约 25%，另有 508 字节 JSON 回执和一次 GET。实际端到端耗时会受网络往返影响。在计算器上单击清除用时 176 毫秒，模拟执行成功后代理返回 502，浏览器只提交一次动作，通过原 ID 查到已发送，随后单独截图核对。

以下为上一版的本机单轮对照样本，含默认等待时间。旧版响应字节数为含 Base64 图像和元数据的 HTTP 正文，不含协议头或 TLS 开销。等号动作浏览器往返 177 毫秒。

| 动作 | 服务端毫秒 | 图像字节 | 响应字节 |
| --- | ---: | ---: | ---: |
| 清除，缩小全屏 | 214 | 174210 | 232745 |
| 157，三键批次 | 514 | 29089 | 39245 |
| × | 165 | 29502 | 39799 |
| 2 | 174 | 29089 | 39251 |
| 3 | 169 | 29664 | 40015 |
| = | 174 | 30473 | 41095 |
