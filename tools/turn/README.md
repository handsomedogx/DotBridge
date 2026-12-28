# 回环 TURN 验证

本工具仅供独立测试。需要 Go 1.24 或更高版本、系统 Microsoft Edge 和项目开发依赖。在工作区根目录执行：

```powershell
.\.venv\Scripts\python.exe -m tools.turn.smoke
```

测试程序使用临时 Edge 配置和 aiortc，双端均设置 relay 策略。它在 DataChannel 上往返一条二进制消息，从 Edge 的 getStats 读取**实际选用**的候选对，检查两个端点均为 relay。

```python
from tools.turn import local_turn

with local_turn() as (url, username, credential):
    # 把这三个值传入测试服务与浏览器的 ICE 配置。
    # 在此作用域内运行测试，计时从编译完成后开始。
    ...
```

服务进程在临时目录构建，仅监听 127.0.0.1 的随机 UDP 端口。分配的中继套接字也绑定该地址，只允许向同一地址转发。凭据每次随机生成，通过进程管道传入。离开上下文时关闭管道，进程随即退出。不要把这组凭据发到外网或写入日志。

该测量覆盖本机真实 TURN 分配和中继。跨网 NAT、互联网延迟、丢包以及远端 TURN 服务的可达性仍须在独立外网设备上实测。
