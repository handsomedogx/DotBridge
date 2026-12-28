# DotBridge V6.4 Portable · Windows x64

**便携版只需 `DotBridge.exe`。** 首次打开后生成、复制并保存访问密码。填写已有的固定域名和 Cloudflare Tunnel Token，保存后点击「启动服务」。已有 V6.3 的用户可选择「导入 .env」。退出程序后原位替换 EXE 即可更新，本机设置独立保存在当前 Windows 用户目录。

[便携版使用指南](docs/v64/README.md) · [旧版导入与换机](docs/v64/migration.md) · [验收报告与限制](docs/v64/acceptance.md)

[静止首帧、租约与升级实测](docs/v64/first-frame.md)

默认使用 WSS 传输二进制画面差分，HTTPS 长轮询备用。不需要配置中继。登录启动、最小化到托盘和断线恢复都在 GUI 中设置。关闭窗口会保留托盘，点击「退出」才会结束本实例和子进程。

## 从源码构建单文件

在 Windows x64 上准备 Python 3.13、uv 和经核验的 cloudflared 2026.12.2 x64。构建脚本校验连接器 SHA256，只向包中添加前端资源和指定的可执行依赖。建议在干净的 Git 工作树构建。构建机上的 Python 和构建工具无需复制给用户。

```powershell
uv venv --python 3.13
uv pip install -r requirements-portable.txt
.\Build-Portable.ps1
Get-FileHash -Algorithm SHA256 .\dist\DotBridge.exe
```

输出为 `dist\DotBridge.exe` 及单独的 SHA256 文本。开发测试还需执行 `uv pip install -r requirements-dev.txt`。启动源码 GUI 可运行 `.\.venv\Scripts\python.exe portable_entry.py`，与 EXE 共用用户配置。登录启动任务只能由 EXE 设置。

## V6.3 架构与源码工作台

以下章节介绍从 `986e360` 延续的核心能力及独立的 Python 启动方式。PowerShell 旧入口继续使用 .env 和原有 WebRTC 选项。使用便携版时无需执行下列安装步骤。

Windows 通过 DXGI 捕获物理桌面，经 WebRTC、WSS 或 HTTPS 发送变化的像素。浏览器直接在 Canvas 上还原。UI Automation 按需提供控件树、目标和焦点校验。无需浏览器扩展。

[V6.3 画面一致性、实机验收与回退](docs/v63/acceptance.md) · [V6.2 历史对照](docs/v62/acceptance.md)

## 启动源码工作台

在已登录、未锁屏的 Windows 桌面上，打开普通用户 PowerShell，进入仓库根目录。已配置固定 Cloudflare 隧道时，直接运行以下命令即可同时启用本机和固定域名访问。

```powershell
.\Start-DotBridge.ps1
```

只在本机使用时运行 `.\Start-DotBridge.ps1 -LocalOnly`。需要临时公网入口时运行 `.\Start-DotBridge.ps1 -Tunnel`。旧命令中的 `-NamedTunnel` 仍然有效。

### 首次安装

首次安装需要 [uv](https://docs.astral.sh/uv/) 和 Python 3.13。以下命令会安装依赖并生成含随机登录口令的本机配置。已有 `.env` 时跳过 `--init`，初始化不会覆盖已有文件。

```powershell
uv venv --python 3.13
uv pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m app.main --init
```

默认启动需要安装 `cloudflared`，并在 `.env` 中设置 `DOTBRIDGE_CF_HOSTNAME` 和 `DOTBRIDGE_CF_TUNNEL_TOKEN`。尚未配置隧道时，可先用 `.\Start-DotBridge.ps1 -LocalOnly` 启动。详见[网络和权限](#网络和权限)。

打开终端显示的地址，用 `.env` 中的 `DOTBRIDGE_PASSWORD` 登录。新配置默认使用 [127.0.0.1:18765](http://127.0.0.1:18765/)，已有配置沿用 `DOTBRIDGE_PORT`，环境变量优先。

在运行窗口按 Ctrl+C，或在同一安装目录执行 `.\Stop-DotBridge.ps1`。停止脚本会核验端口和虚拟环境。相同端口或固定隧道只能运行一个实例，切换目录或版本前请先释放控制并停止原实例。

只提交不含凭据的配置模板 [`.env.example`](.env.example)。请勿将登录口令、隧道令牌和 TURN 密钥写入命令、文档或 Git。如需留存运行日志、截图或录像，请放在本机的 `.runtime/` 目录。

## 回退到 V4

标签 `v4` 固定在合并前的 `4739c35`。先保存本地修改并停止服务，再执行以下命令。V4 没有启动脚本，可以使用 V6.3 的虚拟环境直接运行。

```powershell
git switch --detach v4
.\.venv\Scripts\python.exe -X utf8 -m app.main
```

按 Ctrl+C 停止 V4 后，执行 `git switch main` 和 `.\Start-DotBridge.ps1` 恢复 V6.3。

## 同步最新画面

获取控制权后即可点击 **同步最新画面**，无需等待首帧。首次连接、重连和手动同步均重新采集完整桌面。DXGI 短时等待后仍没有有效图像时，用当前解锁会话的 MSS 截图初始化完整基线，再切回 DXGI 差分。失步时可重建画面通道。完整帧绘制成功、服务端收到 ACK 并回复确认后才恢复坐标操作。同步期间可释放或紧急停止。上次基于旧画面的选点、控件及命令需重新核对。**高清观察** 单独读取区域原始 PNG，适合看小字，不切换实时画面基准。

静止且已同步时无需操作。画面正在更新时可继续查看，实际执行前会校验目标。过期或失步恢复中暂停依赖画面的输入。如果操作结果未知，按原动作 ID 查询回执并核对画面。同步和重连均不会重放命令。

## 画面模式

登录后在工具栏选择画面模式。切换时会重新协商画面并建立新基准，已提交的操作不会重放。服务端在 [PROFILES](app/core/adaptive.py) 设置目标值，实际速率随链路、图像和解码负载变化。

| 模式 | 目标帧率 | 目标上传预算 |
| --- | ---: | ---: |
| AI 节流（默认） | 8 FPS | 2 Mbps |
| 平衡 | 15 FPS | 4 Mbps |
| 流畅 | 30 FPS | 8 Mbps |

大范围持续运动且没有输入时，背景更新最多约 2 FPS。输入后优先发送最新结果。小字和小变化优先无损 PNG，连续大画面在双方支持时可使用独立 H.264 关键帧，其他浏览器可用 WebP 或 PNG。运动产生的有损增量在停止后按块补清。仅建立首帧后一直静止时不再重复传图。需要立刻核对小字时可框选高清观察。

连接诊断分别记录完整帧的捕获来源、编码、发送、接收、解码、绘制和 ACK。静止时画面年龄可以持续增加，捕获仍须持续推进。目标窗口、实际命中、目标原始像素、屏幕布局和映射版本都在本机校验。

[目标校验与实测](docs/target-validation.md) · [兼容模式实测](docs/compatibility.md) · [两阶段实测报告](docs/acceptance.md) · [画面协议](docs/protocol.md) · [参数模板](.env.example)

## 云浏览器快速连接

刷新工作台并登录，点击工具栏 **兼容模式** 再获取控制权。已在控制中时直接点击会重新同步画面。外网优先使用当前域名下的 WSS，WebSocket 不可用时自动改用 HTTPS 二进制差分。如果只允许 HTTPS，可在 **连接诊断 → 画面连接** 中选择 **仅 HTTPS 差分** 并应用。手动选择兼容模式无需 ICE、STUN 或 TURN。

默认自动模式优先尝试 WebRTC。浏览器缺少 WebRTC 或收集到零个 ICE 候选时会转入兼容模式。WebRTC 和可用中继都失败时也可转入兼容模式。手动强制 TURN 仍只测所选协议，便于独立验收。状态栏显示实际的传输路径。兼容模式下，远程画面和控制请求都经过现有 Cloudflare Tunnel，连接本机回环地址时显示 WS 或 HTTP。

## 小豆的操作顺序

1. 登录后核对设备和显示器信息，点击 **获取控制权**。已有本人租约时，刷新页面会重新建立流。第一张图是完整桌面，以后由本机变化驱动。静止时帧率降为零是正常现象。状态栏同时给出采集状态、已绘制版本、路线、每秒图像更新次数、画面通道上传速率和探测往返时间。
2. 默认 AI 模式可在画面上单击、右击、拖拽或滚动，Shift 辅助横向滚动。人工模式先选物理像素坐标，再核对并执行。双击通过人工按钮或 `count:2` 明确发送。显示缩放会换算到原始像素。命令和选点保留最初观察的版本，时钟、壁纸等无关更新不会清空输入。服务器在执行前检查目标。被拦截时查看原因与高亮区域，核实后重新确认或重新选择。
3. 点击 **读取控件树** 可查看当前前台窗口的可见节点、正文、标题、价格候选、链接和图片。树带采集时间与窗口标识，默认有效 30 秒。跨帧会标为采集快照，焦点或窗口改变后失效。执行元素动作前按运行时身份、位置、名称等重新查找，并校验状态、值、链接及允许动作。拒绝失效或被遮挡的点击。密码控件不提供内容和操作。UIA 只读可见内容，最多 600 个节点，可能不完整。
4. **框选放大** 或 **高清观察** 按需获取独立的原始像素 PNG。观察图只读。**窗口列表** 按需生成短期窗口令牌，选中后核对命令再切换。没有隐式启动程序、任意命令执行、网页重建或后台剪贴板轮询。
5. 回执与画面独立到达。发送成功后查看画面，或用 `expect` 校验可见文字和窗口标题。网络异常时保留动作 ID，使用 **查询动作状态** 核对结果。回查只读，断线重连接收新基帧，不能根据回执丢失推断输入未发生。结果不确定时先核对画面再恢复操作。
6. 点击 **停止控制** 可撤销当前租约，终止画面和后续输入。已送达 Windows 的动作无法撤回。独占租约默认 5 分钟，登录默认 1 小时。便携版「运行设置」可选 1.5、5、10 或 30 分钟。源码版已有的 DOTBRIDGE_LEASE_TTL 配置优先。主动续期、正常操作、读树和高清观察可续租。工作台可见、已确认画面且有新输入活动时，每 15 秒检查一次是否续租。仅画面变化、健康探测、移动指针或查询状态不续期。断线后不再续租，原租约按剩余时间到期。使用完毕请释放控制并退出。

## 通用 JSON

面板自动添加操作依据帧 ID 和唯一动作 UUID。每行是独立示例，坐标从虚拟桌面左上角算起，全为整数。使用真实的当前目标替换示例。

```jsonl
{"type":"click","x":80,"y":60,"count":2}
{"type":"click","x":80,"y":60,"button":"right"}
{"type":"move","x":120,"y":100}
{"type":"drag","x":120,"y":100,"to_x":300,"to_y":180,"duration_ms":300}
{"type":"scroll","axis":"horizontal","x":200,"y":100,"steps":3}
{"type":"key","keys":["ctrl","a"]}
{"type":"text","text":"你好，小豆"}
{"type":"window","window_id":"本次窗口列表中的ID"}
{"type":"element","element_id":"当前输入框ID","action":"set_value","value":"示例文字","expect":{"text":"示例文字"}}
{"type":"element","element_id":"当前按钮ID","action":"invoke"}
[{"type":"key","keys":["ctrl","a"]},{"type":"text","text":"测试内容"}]
```

- 允许 1–8 步。先验证整批参数，再逐步确认目标、布局和捕获健康。后续坐标操作仍以观察时的目标为准。目标变化、键盘焦点漂移或校验依据失效时暂停剩余步骤，不重放已完成的输入。窗口切换必须单独执行。另见 [命令模型](app/api/models.py) 和 [按键表](app/adapters/windows.py)。
- 滚动 1–20 格，拖拽 50–1000 毫秒，组合键最多 4 个小写键名，文本最长 2000 字符。可用的元素动作以节点声明为准。批量间隔和预期校验等待为 0–1000 毫秒，默认 150。单步普通操作无需等待截图。
- 仅在明确执行 Ctrl+C、剪贴板版本变化且前台一致时可读取本次复制。授权限本次动作与版本，最多 15 秒，一次性读取最多 65536 个 UTF-16 单元。新动作、释放或停止使授权失效。

## 网络和权限

### Cloudflare Realtime TURN

从 [Realtime → TURN Server](https://dash.cloudflare.com/?to=/:account/realtime/turn) 为 V6 创建 TURN Key。将 Key ID（uid）填入 `DOTBRIDGE_CF_TURN_KEY_ID`，将仅在创建时显示的 Secret 填入 `DOTBRIDGE_CF_TURN_KEY_API_TOKEN`。两者只写入当前工作区的 `.env`，不要误用隧道令牌、账户 API Token 或旧的 `DOTBRIDGE_TURN_CREDENTIAL`。保留原有端口、隧道设置和 `DOTBRIDGE_ICE_POLICY=all`。配置后重启 V6 才生效。

设置这两个字段后，静态试用中继配置和旧到期时间会被忽略。获得独占控制后，服务器使用[官方短期凭据接口](https://developers.cloudflare.com/realtime/turn/generate-credentials/)签发凭据，缓存到本次控制结束，重新协商时检查剩余时长。签发时长为登录会话上限加 300 秒。浏览器只能取得短期 ICE 用户名及密码。自动模式下签发失败仍能直连，强制中继模式会显示错误。按当前测试网络的实际传图结果，优先从 Cloudflare 返回的地址中选取 UDP 3478、TCP 80、TLS 5349。

### 工作台入口与静态中继

本机使用回环 HTTP。外网工作台、登录、信令、控件和输入走 Cloudflare Tunnel HTTPS。PowerShell 启动脚本默认向 `python -m app.main` 传入 `--named-tunnel`。直接调用 Python 时，省略参数只启用本机访问，`--tunnel` 创建临时入口。共用固定入口时只启动一个版本。仅需验证公网信令时可运行报告中的合成工具，它不会读取 Windows 桌面。

WebRTC 独立协商。配置 `DOTBRIDGE_STUN_URL` 可发现公网映射地址，TURN 使用 `DOTBRIDGE_TURN_URL`、`DOTBRIDGE_TURN_USER`、`DOTBRIDGE_TURN_CREDENTIAL`。服务商支持时可加入 `DOTBRIDGE_TURN_TCP_URL`（turn:、transport=tcp）和 `DOTBRIDGE_TURN_TLS_URL`（turns:、transport=tcp），使用服务商给出的主机、端口和同组凭据。临时凭据可另填 `DOTBRIDGE_TURN_EXPIRES_AT`（Unix 秒）。过期后不再发放旧凭据，默认模式仍可直连。更换凭据后需重启该测试进程。TURN 凭据只发给独占控制者的浏览器。

`DOTBRIDGE_ICE_POLICY=all` 时工作台先直连，本机地址只收集 host，远程使用 STUN。如果通道中断，或应答后 6 秒仍未连通，客户端重新协商并尝试 TURN。显式配置 `relay` 时始终强制双方使用中继。工作台按已选 ICE 候选对显示路径和协议，另显示数据通道 RTT、帧率、桌面上行速率和本次连接累计字节。悬停可查看候选类型、ICE RTT、统计口径与中继到期时间。没有选中候选对时不推测路径。

在独立临时工作台中验证回退，可执行 `python -m tools.check_ice`。加 `--public` 使用本工作区的公网 TURN，默认使用回环测试中继。流程会在初次直连后主动断开数据通道，核对自动恢复的全帧和后续补丁。若要模拟首次直连就不可用，可加 `--blocked`，它会从首次信令中移除直连候选。只传输合成画面，不抢占正在运行的工作台租约。

POST 仅接受同源 JSON，正文上限 32 KiB。登录外需要会话 Cookie 及 `X-CSRF-Token`。外网 Cookie 使用 Secure、HttpOnly、SameSite=Strict。登录失败 60 秒内达 8 次会限流。使用者拥有当前 Windows 用户的桌面操作能力，只授权可信的人。锁屏、安全桌面、旋转输出、受保护图像或高权限窗口可能无法捕获或操作。同一浏览器只开一个控制标签页，避免相互替换连接。其他桌面工具也可能改变前台和鼠标位置。

### 跨网连接诊断

1. 刷新页面并登录，点工具栏的 **连接诊断**。可在接管前选择 **强制 TURN · TCP** 或其他协议，点 **应用设置**，关闭弹窗再获取控制权。已有控制权时点 **应用并重连**。切换不续租，断线不重发输入。
2. 强制模式只尝试所选中继，失败后保留记录。检查双方是否取得 relay 候选、IPv4/IPv6 能否配对、ICE 是否收到应答，然后核对 DTLS、DataChannel、第一片图像、首帧绘制和确认。若提示未提供 RTCPeerConnection，可改用兼容模式。0 B 或 HTTP 登录成功都不足以判定具体原因。
3. 保持控制时也能用弹窗中的 **停止控制** 急停。可在释放控制后重新打开弹窗，点 **复制诊断记录**，退出登录前保存本轮结果。记录只保留最近 120 条，未包含候选 IP、SDP、口令、屏幕内容或命令文本。桌面侧日志使用独立的短追踪编号。
4. 恢复日常使用时选择 **自动** 并应用。中继协议指客户端到 TURN 的连接，ICE 候选本身仍可能标作 UDP。协议已配置不代表实际可达。

[独立 TURN 探测与工作台验收](tools/turn/README.md) · [诊断与跨网复测记录](docs/ice-diagnostics.md)

## HTTP 接口

下表路径以 `/api` 为前缀。

| 接口 | 用途 |
| --- | --- |
| POST `/login`、`/logout` | 口令登录，退出销毁会话 |
| GET `/status`、`/logs` | 设备、租约、已确认帧、CSRF 或最近 80 条操作日志 |
| POST `/control/acquire`、`/control/release`、`/control/stop` | 申请、手动续期、释放或紧急停止 |
| POST `/control/renew` | 使用当前健康画面通道已确认的 `frame_id` 延长本人的有效租约，不能重新申请 |
| POST `/live/config`、`/live/offer` | 获取 ICE 配置，用 `{sdp}` 交换 WebRTC 应答与流会话标识 |
| POST `/live/prepare`、`/live/cancel` | 在桌面端预分配指定协议的 TURN 候选，或放弃尚未使用的预留 |
| GET `/live/diagnostics` | 仅控制者读取自己最近一次协商的桌面端记录，读取不续租 |
| POST `/live/connect` | 提交 `transport` 为 ws 或 http，取得画面会话标识。WebSocket 另发一次性票据 |
| WebSocket `/live/ws` | 校验同源、Cookie、独占控制权和票据后推送二进制图像及健康信息 |
| POST `/live/poll` | 发送绘制确认和健康探测，在二进制响应中返回健康信息及可选的新画面 |
| POST `/tree` | 提交 `frame_id`，返回当前控件、窗口标识、时间和有效期 |
| POST `/observe`、GET `/frames/{frame_id}` | 提交可选物理 `region`，经再次鉴权取只读 PNG |
| GET `/windows`、POST `/clipboard` | 按需列出窗口或凭显式复制动作 ID 读取一次对应版本 |
| POST `/execute` | 提交 `frame_id`、`action_id`、`actions` 和可选 `wait_ms`。流模式忽略 `refresh`，返回回执 |
| GET `/actions/{action_id}` | 仅登录会话内回查发送状态、原因、完成步数、物理坐标和操作依据 |

`sent`、`paused`、`unknown` 分别表示已发送、已暂停、结果不确定，回查还可见 `pending`。目标字段 `goal` 独立报告 `matched`、`mismatch` 或 `unverified`。V6 默认不允许通过旧版 `/screen`、`/action` 绕开流校验。V4 的单次截图回归用例通过进程内显式开关运行，该开关不对网络和 CLI 开放。
