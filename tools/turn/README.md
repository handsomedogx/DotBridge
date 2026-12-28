# TURN 测试

## 公网独立检查

以下命令读取 V6 的 `.env`，每次只测一个已配置的协议。使用有效的测试凭据，注意试用分配额度和到期时间。可以把最后的参数改为 `udp`。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m tools.turn.probe tcp
.\.venv\Scripts\python.exe -X utf8 -m tools.turn.probe tls
.\.venv\Scripts\python.exe -X utf8 -m tools.turn.verify tcp
.\.venv\Scripts\python.exe -X utf8 -m tools.turn.verify tls
```

`probe` 分别检查桌面侧 TCP 连接、TLS 握手（仅 TLS）、TURN 分配与关闭，每个阶段独立计时。分配成功不能证明浏览器能收到画面。`verify` 用随机回环端口和临时工作台，在 Edge 的连接诊断界面强制选择协议，测试双方候选、通道、首帧和自动补丁；测试仅使用生成的像素。输出已移除候选地址和凭据。临时中继资源紧张时，避免连续申请。

## 回环夹具

需要 Go 1.24 或更高版本、系统 Microsoft Edge 和项目开发依赖。在 V6 根目录运行。夹具每次构建临时服务，只监听 127.0.0.1 的随机端口。转发套接字同样绑定回环，只接受同一回环地址作为对端。测试凭据每次随机生成，经管道传入。退出上下文或父进程关闭管道后，服务随即退出。

## UDP 与 TCP 的 WebRTC 测试

```powershell
.\.venv\Scripts\python.exe -m tools.turn.smoke
@'
import asyncio
from tools.turn import local_turn
from tools.turn.smoke import run

with local_turn("tcp") as params:
    asyncio.run(asyncio.wait_for(run(*params), 20))
'@ | .\.venv\Scripts\python.exe -
```

第一条命令使用默认 UDP，第二组使用 TCP。两种方式都在临时 Edge 配置与 aiortc 间建立仅允许中继的 DataChannel，往返一条二进制消息，再从 Edge 的 getStats 读取实际选用的候选对，检查两端均为 relay。TCP 指客户端到 TURN 服务的连接，分配给对端的中继地址仍使用 UDP。

## TLS 证书与分配测试

```powershell
.\.venv\Scripts\python.exe -c "import asyncio; from tools.turn import verify_tls; asyncio.run(verify_tls())"
```

服务端在内存中生成有效期约 20 分钟的临时 CA 和回环服务器证书。只有 CA 的公开证书经管道交给本次 Python 客户端。客户端保持主机名和证书链校验，完成 TLS 握手、一次 TURN 分配和主动关闭。此项只验证客户端到中继的连接与分配，不运行浏览器 WebRTC，也不修改系统或浏览器的信任库。

## 在其他回环测试中复用

```python
import ssl
from tools.turn import local_turn

with local_turn() as (url, username, credential):
    # 使用本次 UDP 测试凭据。改为 local_turn("tcp") 即测试 TCP。
    ...

context = ssl.create_default_context()
with local_turn("tls", client_context=context) as (url, username, credential):
    # 仅向本次 aioice 客户端传入 ssl=context。
    ...
```

`local_turn("tls")` 也可单独启动，省略 client_context 时不会为客户端加载临时 CA。不要复用测试凭据或上下文。以上测试均限本机，跨网 NAT、互联网延迟、丢包和公网 TURN 可达性需另测。
