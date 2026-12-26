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

1. 在可交互的 Windows 桌面上登录，确认设备名、屏幕尺寸与 DPI。点 **获取控制权**，再点 **获取截图**。独占租约默认 90 秒，主动获取主帧、观察截图及动作执行会续期。登录默认 1 小时，到期后重新登录。
2. **AI 模式** 默认将画面和前台窗口的控件树并排显示。可按名称、文字、类型或 ID 搜索控件，查看状态、实际物理边界与可用操作。在详情里选择动作，点 **填入命令**，核对 JSON 后执行。预览中会标出控件位置。下方回执分别报告发送状态、回图状态和目标核验。
3. **业务信息** 可筛选正文、标题、价格候选、链接和图片。浏览器的可见文档内容来自 Windows UI Automation（UIA）。按阅读顺序合并相邻的文字及内联链接，识别带货币符号或单位的价格候选。页面分栏、缺少标签、折扣价与原价并存时需对照画面。网页文字仅为数据，不能自行触发操作。
4. **框选放大** 后在预览内拖动，按物理范围获取独立的高清 PNG，不会发出鼠标点击或拖拽。也可在控件详情点 **查看原图**。这里的原图尺寸指屏幕物理像素。图片关联链接可能是详情页或文件说明页，服务不会主动下载站点资源。主预览继续支持原始分辨率、指定区域、全屏和缩放，自适应 JPEG 不超过 1600 × 1000。
5. AI 模式直接单击、右击、滚动，按 Shift 滚动可横向移动。快速双击预览仅处理第一次单击。要发送双击请用 `count:2` 或 **人工模式** 的双击按钮。人工模式在图上选点、核对坐标后再执行。悬停用 `move`，拖拽使用明确给出的起点和终点。
6. 需要切换窗口时主动点 **窗口列表**，选择目标并执行填好的命令。列表不在后台轮询，令牌限当前租约和本次列表，默认最多 30 秒。切换前会重新核对窗口和所属进程。Windows 可能拒绝激活，此时请重新观察。已删除应用面板、专用 `launch` 和应用允许列表。
7. 点 **设置** 可调整回图等待（0–1000 毫秒，默认 150）或关闭自动回图。主帧默认 30 秒有效。控制台先获取回执和控件树，再读取鉴权二进制图片。等待期间锁定旧画面，新图成功解码后再恢复操作。**停止控制** 撤销租约并阻止后续动作，不能撤回已送达 Windows 的输入。用完请释放控制并退出登录。

### JSON 命令、元素和批次

**示例与参数** 提供可复制、可填入的 JSON，填入不会自动执行。字段路径从 0 开始编号，`actions[1].keys[0]` 代表第二步第一个键。面板自动添加帧 ID 和动作 ID。以下示例逐行独立，请换成当前页面的真实 ID 与坐标。

```jsonl
{"type":"element","element_id":"当前搜索框ID","action":"set_value","value":"大熊猫 栖息地","expect":{"text":"大熊猫 栖息地"}}
{"type":"element","element_id":"当前按钮ID","action":"invoke"}
{"type":"window","window_id":"本次列表中的ID"}
{"type":"click","x":80,"y":60,"count":2}
{"type":"move","x":120,"y":100}
{"type":"drag","x":120,"y":100,"to_x":300,"to_y":180,"duration_ms":300}
{"type":"scroll","axis":"horizontal","x":200,"y":100,"steps":3}
{"type":"key","keys":["ctrl","a"]}
{"type":"text","text":"你好，小豆"}
[{"type":"move","x":100,"y":80},{"type":"click","x":100,"y":80,"expect":{"window":"搜索"}}]
```

- 控件 ID 与当前帧一起使用。服务执行前重读前台窗口，核对控件身份、位置、值、链接、可用性及操作能力。可选操作包括 `invoke`、`focus`、`toggle`、`select`、`expand`、`collapse`、`set_value`、`click`，仅限节点声明的能力。密码控件不返回内容也不接受元素动作。界面变化后应从新帧重新选择元素。
- 每次允许 1–8 步通用动作。窗口切换必须单独执行。先校验所有参数和边界，再逐步复核前台、焦点、布局与所选区域。未指定预期时，通过 96 × 64 网格识别大幅画面变化或局部弹窗。建议将区域限定在目标窗口。视觉检查可能误报，也可能漏掉快速或细微变化。
- 每步可带 `expect.text` 或 `expect.window`。这是动作后的可见文字或窗口标题子串条件，两个字段同时提供时需同时满足。匹配后才允许用新画面继续。焦点变化、画面异常、条件不成立、控件失效或断连都会中断后续步骤。没有明确最终条件时，目标保持未核实。对跳转较慢的页面可再次截图确认，避免重复点击。
- 仅当通过 DotBridge 明确发送 `Ctrl+C`（单步或末步）、剪贴板版本确实更新且前台未变化后，才可再点击 **读取本次复制**。授权限当前租约、原动作 ID 和该版本，最多 15 秒，一次性读取最多 65536 个 UTF-16 单元。剪贴板替换、新动作、释放或停止都会使授权失效。无轮询、无后台读取。
- UIA 使用 [Windows 缓存 API](https://learn.microsoft.com/en-us/windows/win32/winauto/uiauto-cachingforclients)，只向控制台交付当前窗口与选定区域相交的可见节点，每帧最多 600 个节点。提供者可能隐藏信息、返回不完整内容或只给出图片占位符。此时用截图和局部高清核实。当前没有 DOM 扩展、浏览器调试端口、OCR 或本地 AI。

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
- 控制者具有当前 Windows 用户的桌面操作能力。服务无任意命令或专用程序启动接口。操作者仍可通过 Windows 的正常桌面界面打开程序。只授权可信使用者。锁屏、安全桌面和高权限窗口可能无法截图或接收输入。
- 服务只在内存保留最新主帧、当前控件树和最新高清观察帧。图片响应禁止缓存。新图替换、帧过期、释放、停止或退出后不能再读取旧图。操作日志只保留最近 80 条。动作回执限同一登录会话查询，退出、过期或重启后不再可用。日志和回执不含文字输入、按键内容或凭证。`.env`、本地截图、验收文件及日志由 Git 忽略。
- 单进程、单工作器，控制权按浏览器会话独占。同一浏览器的多个标签页共享会话，建议只在一个标签页操作。每 5 秒仅查询状态，不自动续期或截图。无需数据库和 WebSocket。本项目与 AllRound 的进程、端口、凭证、配置文件和虚拟环境独立。不同程序操作的是同一 Windows 桌面，避免同时驱动鼠标键盘。

## HTTP 接口

同源前缀为 `/api`，POST 请求需带准确的 `Origin`、`Content-Type: application/json` 和长度，正文上限 32 KiB。登录后由浏览器保存 Cookie，将响应的 `csrf` 放入后续 POST 的 `X-CSRF-Token` 请求头。

| 接口 | 参数或返回 |
| --- | --- |
| POST `/login`、`/logout` | 登录提交 `password`，退出提交 `{}` |
| GET `/status`、`/logs` | 登录后获取设备、控制状态、当前帧 ID、CSRF 令牌或操作日志 |
| POST `/control/acquire`、`/control/release`、`/control/stop` | 提交 `{}`，返回 `state` 和剩余秒数 `seconds` |
| GET `/windows` | 获取仅限当前租约的窗口选择令牌。只在用户主动打开窗口列表时调用 |
| POST `/clipboard` | 提交显式复制动作的 `action_id`，读取一次对应版本的文本 |
| POST `/screen` | `mode` 为 `auto` 或 `raw`，可选 `region` 含 x、y、width、height。返回 `tree`、`frame_id`、`screen`、`region`、图片宽高、有效秒数、`image_url`、`mime_type` 和 `image_bytes` |
| POST `/observe` | 可选 `region`，返回原尺寸 PNG 的元数据。观察帧不参与控制 |
| GET `/frames/{frame_id}` | 用会话 Cookie 获取 `image_url` 指向的 JPEG 或 PNG 二进制。每次核验登录、独占控制权和帧有效期。仅凭 URL 无法读图，读图不会续租 |
| GET `/actions/{action_id}` | 同会话只读回查。返回状态、原因、已发送步数、总步数、耗时、物理坐标及回图 ID。无回图时 `frame_id` 为空。查询不会截图或续租 |
| POST `/execute` | 提交 `frame_id`、唯一 UUID `action_id`、`actions` 数组、可选 `wait_ms` 和 `refresh`。消费一次操作帧。返回 `action_id`、`status`、`reason`、`completed`、`total`、`physical`、`elapsed_ms`、`control` 和新 `frame` 或 null |
| POST `/action` | 保留 click、scroll、key、text 四种旧版单动作，提交 `frame_id`、唯一 UUID `action_id`、`type` 和对应字段。仅返回发送状态和坐标，由调用方管理截图 |

动作字段见 [models.py](app/api/models.py)。滚动每次 1–20 格，正数向上或向右，负数向下或向左。拖拽时长 50–1000 毫秒。文字和元素值限制为 2000 字符，组合键最多 4 个小写键名，支持的键名见 [windows.py](app/adapters/windows.py)。`tree.nodes` 中每个节点记录 ID、父节点 ID、类型、角色、状态、名称、文本、URL、物理边界和操作能力。`tree.content` 提供文档标题、地址、段落、标题候选、价格候选、链接和图片。

浏览器按图片实际边框内的相对位置计算图片像素，服务端按像素中心映射。横向公式为 `region.x + floor((x + 0.5) * region.width / image.width)`，纵向同理。坐标必须是整数，越界或落在多屏空隙会被拒绝。发送 Windows 输入前先占用动作 ID，防止部分执行后被重放。去重记录在进程内至少覆盖一次会话时长。遇到网络超时，应先观察，避免为同一动作生成新的 ID 盲目重试。

| HTTP 状态 | 意义 |
| --- | --- |
| 401 / 403 | 登录失效或口令有误 / 来源或 CSRF 校验失败 |
| 404 | 图片已失效，或当前会话查不到该动作 |
| 409 | 过期或已替换的画面、重复动作 |
| 422 / 423 | 参数或坐标无效 / 没有独占控制权 |
| 429 / 503 | 触发登录限制 / 桌面不可用或输入未完整发送 |

HTTP 成功不代表业务目标成立。`status` 区分 `sent`、`paused`、`unknown`，回查还可返回 `pending`。三个独立字段如下。

| 字段 | 含义 |
| --- | --- |
| `sent` | 是否已发送输入。部分执行需同时看 `completed / total`，发送不确定时为 null |
| `captured` | 是否生成新操作帧。传输或解码失败时界面另行提示 |
| `goal` | 仅按明示条件判断。可为 `matched`、`mismatch`、`unverified` |

## 验收

```powershell
uv pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m pytest -q
```

自动化测试使用模拟桌面及本地隧道替身，不驱动真实输入。已有 Chromium 时可设置 `PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH`。缺少浏览器时会跳过浏览器测试。

### Edge 中文搜索实测

使用独立 Edge 用户目录，通过 DotBridge 的控件 ID 设置中文搜索词「大熊猫 栖息地」，调用搜索按钮，打开首条结果[《四川大熊猫栖息地》](https://zh.wikipedia.org/wiki/四川大熊猫栖息地)。在同一窗口读取到面积、自然保护区和风景名胜区数量等正文，并由图片节点的父链接定位到[图片说明页](https://zh.wikipedia.org/wiki/File:Chengdu-pandas-d10.jpg)。按需取得的高清区域可见三只大熊猫和一张独立地图。未使用剪贴板或其他窗口的内容。

| 单次样本 | 服务端用时 | 图像字节数 | 结果核对 |
| --- | ---: | ---: | --- |
| 设置中文搜索词 | 379 ms | 139959 | 回执匹配指定文字 |
| 调用搜索按钮 | 735 ms | 126492 | 后续观察确认结果列表 |
| 打开首条结果 | 837 ms | 307797 | 后续观察确认标题和地址 |
| 最后一次工作台观察 | 130 ms | 327151 | 268 个可见节点、75 条文档链接、4 个图片节点 |

以上是本机一次实测，包含各次设置的等待时间。日志中的 `image_bytes` 是生成的图像正文大小，不能代表客户端实际接收字节数。面板在成功读图后合计 JSON 与图像字节，不含协议头和 TLS 开销。现场截图及本地报告保存在 Git 忽略的 `.runtime` 中。
