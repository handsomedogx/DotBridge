# V6 兼容模式验收

2026-12-28，Windows 单屏 1920 × 1080，系统 Edge 159。服务继续使用 8765 和原有 Cloudflare 命名隧道。未更换 TURN 服务商。原服务日志里可以看到两次浏览器 Offer 的各类候选计数全为零，同时桌面端分别成功分配过 UDP、TCP、TLS 中继。新版本针对这个现象在浏览器本地切换传输。

## 固定域名与真实桌面

[实测数据](compat-results.json) 来自独立无头 Edge、现有固定域名、运行在 8765 的 V6 和实际 DXGI 采集。使用全屏测试窗口，计时从点击获取控制权到首帧绘制完成。故障由测试端注入，不改变设备网络设置。

| 受限条件 | 实际路径 | 首帧 | RTT 样本 | 首帧后定时改字 |
| --- | --- | ---: | ---: | ---: |
| 本机，浏览器零候选 | WS | 2,731 ms | 3 ms | 950 B |
| 固定域名，浏览器零候选 | WSS | 3,941 ms | 312 ms | 950 B |
| 固定域名，浏览器零候选并禁止 WebSocket | HTTPS | 3,411 ms | 317 ms | 950 B |

- 三次均收到 25,897 B 的完整 1080p 测试窗口 PNG。静止观察 2.3 秒无新增图像。本机定时修改文字后，Canvas 只更新原点 (412,187) 的 37 × 59 像素。首帧和更新后均用独立读取的 680 × 640 区域逐像素核对。没有发送桌面输入，测试结束已释放控制权。
- WSS 收到 20 条二进制消息。双重限制下收到 8 个二进制 HTTP 响应。RTT 为状态栏单次读数，HTTPS 已扣除服务端等待时间。两种路径只各测一次，不能据此比较速度。
- 首轮临时 Quick Tunnel 在页面加载和登录阶段失败，另一次准备临时入口未成功。固定入口的首轮登录也曾超时。改用本机已有的回环 HTTPS 代理后，固定入口的 WSS 与 HTTPS 均完成上述测试。状态日志里的 CSP 拒绝和释放时取消未完成请求均未阻止画面校验。未调整系统代理或放宽 CSP。
- 公网请求实际经过固定 Cloudflare 入口，但浏览器和 Windows 服务仍位于同一台电脑。用户的真实云浏览器需要刷新页面复验。兼容模式的画面数据与鉴权和控制共用 Cloudflare HTTPS 入口。

## 受限浏览器回环测试

[六组结果](compat-local.json)。使用 1920 × 1080 合成桌面，首帧 PNG 407,679 B，覆盖 WebSocket 多分片。每次首帧和更新后检查完整 Canvas 的 RGBA 摘要，计数器补丁为 184 × 32 像素、1,557 B。

| 入口或限制 | 收到画面的通道 | 首帧 ms |
| --- | --- | ---: |
| 手动兼容 | WS | 67 |
| 仅 HTTP 差分 | HTTP | 33 |
| 无 WebRTC 接口 | WS | 153 |
| 本地 ICE 候选数为零 | WS | 868 |
| 禁止 WebSocket | HTTP | 137 |
| 零候选并禁止 WebSocket | HTTP | 396 |

所有组均检测定时更新、旧帧 HTTP 409、采集暂停且网络仍响应、恢复全帧、单次模拟点击及回执、断线恢复、无旧命令重放和急停。采集暂停约 1.62–2.00 秒后界面显示过期。没有主动调用主截图、高清观察、控件树或 TURN 预分配。

另在两种模式下分别运行 60 秒。WS 轮询采集器 1,483 次，HTTP 轮询采集器 1,482 次，首帧后均为 0 图像字节和 0 新版本。健康信息占用的二进制应用数据分别为 39,866 B、25,471 B，不含 HTTP、WebSocket 或 TLS 的封装开销。这里的采集器轮询次数不是 HTTP 请求次数。

全量回归 250 项通过，包括同源与授权、握手中途失权、票据重放、重复在途轮询、过期禁用和急停测试。第一次全量执行时浏览器拒绝了测试机随机分配的 6666 端口，夹具已改用未占用的高端口，随后完整重跑通过。

## 本地复现

```powershell
uv pip install -r requirements-dev.txt
$env:PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
.\.venv\Scripts\python.exe -X utf8 -m pytest -q -ra
.\.venv\Scripts\python.exe -X utf8 -m tools.check_compat
.\.venv\Scripts\python.exe -X utf8 -m tools.check_compat --cases compat https --still 60
```

以上命令只使用合成桌面。运行 `tools.check_compat` 时加 `--tunnel` 可为合成服务单独创建临时入口。不要将测试密码、短期票据、Cookie 或桌面内容存入测试报告。
