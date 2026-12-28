"""GUI-owned state machine. A probe result belongs to exactly one service/connector."""

import ctypes
import logging
import platform
import sys
import threading
import time
from dataclasses import replace
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.portable import autostart, network
from app.portable.service import DESKTOP, ERROR, LEASE, READY, REMOTE, RUN, Service
from app.portable.store import Store, hash_password
from app.portable.windows import session_id
from app.tunnel import normalize_hostname

EXE = Path(sys.executable)
RETRIES = (1, 2, 4, 8, 16)


class Controller:
    def __init__(self, directory):
        self.store = Store(directory)
        self.profile = self.store.load()
        self.lock = threading.RLock()
        self.quit = threading.Event()
        self.wake = threading.Event()
        self.logfile = Path(directory) / "portable.log"
        self.logger = logging.getLogger(f"portable.{id(self)}")
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)
        self.handler = RotatingFileHandler(
            self.logfile, maxBytes=131072, backupCount=2, encoding="utf-8"
        )
        self.handler.setFormatter(
            logging.Formatter("%(asctime)s  %(message)s", "%m-%d %H:%M:%S")
        )
        self.logger.addHandler(self.handler)
        self.worker = self.connector = self.pending = None
        self.service = self.tunnel = "已停止"
        self.message = ""
        self.up = False
        self._reset()
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self._note(
            "准备就绪"
            if self.profile.password_hash
            else "请先设置访问密码，或导入旧版配置"
        )
        if self.profile.autostart and getattr(sys, "frozen", False):
            try:
                if not autostart.is_enabled(EXE):
                    autostart.set_autostart(True, EXE)
            except Exception:  # noqa: BLE001 - scheduler COM failure must not prevent interactive startup
                self._note("登录启动任务不可用，请检查任务计划程序")
        self.thread.start()

    def _note(self, text):
        # Only fixed status labels are passed here. Never log exceptions or inputs.
        self.message = text
        self.logger.info(text)

    def logs(self):
        try:
            return self.logfile.read_text(encoding="utf-8")[-16000:]
        except OSError:
            return "日志暂不可用"

    def _reset(self):
        self.failures = {"service": 0, "tunnel": 0}
        self.after = {"service": 0, "tunnel": 0}
        self.next_probe = 0
        self.pending = None
        self.bad_probes = 0

    def _retry(self, component, reason, permanent=False):
        count = self.failures[component]
        if permanent or not self.profile.recover or count >= len(RETRIES):
            self.after[component] = float("inf")
            setattr(self, component, "启动失败")
            self._note(reason + "，请手动重试")
        else:
            delay = RETRIES[count]
            self.failures[component] += 1
            self.after[component] = time.monotonic() + delay
            setattr(self, component, "等待重试")
            self._note(f"{reason}，{delay} 秒后重试")

    def snapshot(self):
        with self.lock:
            p, worker = self.profile, self.worker
            running = bool(worker and self.up and worker.words[RUN])
            elapsed = int(time.monotonic() - worker.started) if running else 0
            user = ctypes.windll.user32
            size = f"{user.GetSystemMetrics(78)} × {user.GetSystemMetrics(79)}"
            control = "未运行"
            if running:
                control = "已占用" if worker.words[LEASE] else "空闲"
                if not worker.words[DESKTOP]:
                    control = "桌面不可用"
            return {
                "device": platform.node(),
                "session": f"会话 {session_id()}",
                "resolution": size,
                "uptime": f"{elapsed // 3600:02}:{elapsed // 60 % 60:02}:{elapsed % 60:02}",
                "port": p.port,
                "service": self.service,
                "running": running,
                "tunnel": self.tunnel,
                "online": bool(running and worker.words[REMOTE]),
                "tunnel_active": p.run_tunnel and self.after["tunnel"] != float("inf"),
                "hostname": p.hostname,
                "has_token": bool(p.token),
                "has_password": bool(p.password_hash),
                "control": control,
                "autostart": p.autostart,
                "minimized": p.minimized,
                "recover": p.recover,
                "default_mode": p.default_mode,
                "lease_ttl": p.lease_ttl,
                "message": self.message,
            }

    def _save(self, new, *, cycle=False, stopping=False):
        with self.lock:
            try:
                self.store.save(new)
            except (OSError, ValueError) as exc:
                if not stopping:
                    if isinstance(exc, ValueError):
                        raise
                    raise ValueError("无法保存本机配置，请检查目录权限") from None
                self._note("已停止，但无法将停止状态写入磁盘")
            self.profile = new
            if self.worker and (cycle or not new.run_service):
                self.worker.disable()
                self.up = False
            if cycle or stopping:
                self._reset()
            self.wake.set()

    def save_password(self, password):
        with self.lock:
            self._save(
                replace(self.profile, password_hash=hash_password(password)), cycle=True
            )
            self._note("密码已更新，原会话已撤销")

    def save_tunnel(self, hostname, token):
        try:
            host = normalize_hostname(
                hostname.strip().removeprefix("https://").rstrip("/")
            )
        except ValueError:
            raise ValueError("请填写有效的固定域名，不含路径或端口") from None
        with self.lock:
            self._save(
                replace(
                    self.profile,
                    hostname=host,
                    token=token.strip() or self.profile.token,
                ),
                cycle=True,
            )
            self._note("已保存固定隧道配置")

    def save_settings(
        self, autostart_enabled, minimized, recover, default_mode, lease_ttl
    ):
        with self.lock:
            p = self.profile
            changed = p.autostart != autostart_enabled
            if changed:
                if not getattr(sys, "frozen", False):
                    raise ValueError("请从打包后的 EXE 设置登录启动")
                try:
                    autostart.set_autostart(autostart_enabled, EXE)
                except Exception:  # noqa: BLE001 - COM messages may contain account details
                    raise ValueError(
                        "未能更新登录启动，请检查任务计划程序和权限"
                    ) from None
            try:
                self._save(
                    replace(
                        p,
                        autostart=autostart_enabled,
                        minimized=minimized,
                        recover=recover,
                        default_mode=default_mode,
                        lease_ttl=lease_ttl,
                    ),
                    cycle=(p.default_mode, p.recover, p.lease_ttl)
                    != (default_mode, recover, lease_ttl),
                )
            except Exception:
                if changed:
                    autostart.set_autostart(p.autostart, EXE)
                raise
            self._note("运行设置已保存")

    def import_env(self, path):
        try:
            imported = self.store.import_env(Path(path))
        except OSError:
            raise ValueError("无法读取所选配置文件") from None
        with self.lock:
            self._save(replace(imported, autostart=self.profile.autostart), cycle=True)
            self._note("已导入密码、端口和可用的固定隧道配置，请确认后启动")

    def _start(self, *, restart=False, tunnel_only=False):
        with self.lock:
            p = self.profile
            if not p.password_hash:
                self._note("请先保存访问密码")
                return
            if tunnel_only and not p.token:
                self._note("请先保存域名和隧道令牌")
                return
            try:
                self._save(
                    replace(p, run_service=True, run_tunnel=bool(p.token)),
                    cycle=restart,
                )
            except ValueError:
                self._note("无法保存启动状态，请检查本地配置和写入权限")
                return
            self._reset()
            self._note("正在检查本机服务")

    def start(self):
        self._start()

    def restart(self):
        self._start(restart=True)

    def start_tunnel(self):
        self._start(tunnel_only=True)

    def stop_tunnel(self):
        with self.lock:
            if self.worker:
                self.worker.words[REMOTE] = 0
                self.worker.release()
            self._note("已停止固定隧道，保留本机服务")
            self._save(replace(self.profile, run_tunnel=False), stopping=True)

    def stop(self):
        with self.lock:
            self._note("手动停止，等待下次启动")
            self._save(
                replace(self.profile, run_service=False, run_tunnel=False),
                stopping=True,
            )

    def emergency(self):
        with self.lock:
            if self.worker:
                self.worker.disable()
            self._note("紧急停止，已撤销控制及访问")
            self._save(
                replace(self.profile, run_service=False, run_tunnel=False),
                stopping=True,
            )

    def release(self):
        with self.lock:
            if self.worker:
                self.worker.release()
                self._note("已释放控制，远端需重新登录")

    def diagnose(self):
        with self.lock:
            if not self.profile.run_tunnel:
                self._note("固定隧道未启用")
                return
            self.next_probe = self.after["tunnel"] = 0
            self._note("正在核对公网连接与本机身份")
            self.wake.set()

    def _drop_tunnel(self):
        self.pending = None
        self.tunnel = "已停止"
        if self.worker and self.worker.words[REMOTE]:
            self.worker.words[REMOTE] = 0
            self.worker.release()
        if self.connector:
            self.connector.close()
            self.connector = None
        self.bad_probes = 0

    def _drop_service(self):
        self._drop_tunnel()
        self.up = False
        self.service = "已停止"
        if self.worker:
            self.worker.close()
            self.worker = None

    def _probe(self, fn, *args):
        # A completed result from a stopped worker cannot re-enable its successor.
        result = []
        self.pending = result

        def run():
            try:
                result.append(fn(*args))
            except Exception:  # noqa: BLE001 - a probe failure must never enable public access
                result.append(None)
            self.wake.set()

        threading.Thread(target=run, daemon=True).start()

    def _tick(self):
        p = self.profile
        now = time.monotonic()
        if self.worker and not self.worker.words[RUN]:
            self._drop_service()
        if not p.run_service or not p.password_hash:
            self._drop_service()
            return
        if not self.worker:
            if now < self.after["service"]:
                return
            self.service = "启动中"
            try:
                self.worker = Service(p)
            except Exception:  # noqa: BLE001 - process creation errors can include system paths
                self._retry("service", "服务进程创建失败")
            return
        w = self.worker
        if not w.alive():
            occupied = w.words[ERROR] == 1
            self._drop_service()
            self._retry(
                "service",
                "端口已被占用，未停止其他程序" if occupied else "服务异常退出",
                occupied,
            )
            return
        if not self.up:
            if not w.words[READY]:
                return
            if self.pending is None:
                self._probe(network.local_ok, w.port, w.key)
                return
            if not self.pending:
                return
            if self.pending[0] is not True:
                self._drop_service()
                self._retry("service", "本机健康检查失败")
                return
            self.up = True
            self.pending = None
            self.service = "运行中"
            self._note("本机服务正常")
        if now - w.started > 60:
            self.failures["service"] = 0
        if not p.run_tunnel or not p.token:
            self._drop_tunnel()
            return
        if now < self.after["tunnel"]:
            return
        if self.connector and not self.connector.alive():
            self._drop_tunnel()
            self._retry("tunnel", "连接器退出，请检查令牌和网络")
            return
        if self.pending is None:
            if self.connector and now < self.next_probe:
                return
            if not w.words[REMOTE]:
                self.tunnel = "验证中" if self.connector else "检查域名"
            self._probe(
                network.check_public, w.origin, w.key if self.connector else None
            )
            return
        if not self.pending:
            return
        status = self.pending[0]
        self.pending = None
        if status == "conflict":
            self._drop_tunnel()
            self._retry("tunnel", "域名指向其他工作台，请先停止旧连接", True)
        elif not self.connector:
            if status != "offline":
                self._retry("tunnel", "无法确认旧入口已下线，请检查域名和访问策略")
                return
            try:
                self.connector = network.Connector(p.token)
            except Exception:  # noqa: BLE001 - do not surface connector arguments
                self._retry("tunnel", "连接器启动失败")
                return
            self.tunnel = "连接中"
            self.connected_at = now
            self.next_probe = now + 2
        elif status == "online":
            if not w.words[REMOTE] or self.message.startswith("正在核对"):
                self._note("公网 HTTPS 已连通，已核对本机身份")
            w.words[REMOTE] = 1
            self.tunnel = "已连接"
            self.failures["tunnel"] = self.bad_probes = 0
            self.next_probe = now + 30
        else:
            self.bad_probes += 1
            self.next_probe = now + min(2**self.bad_probes, 8)
            if w.words[REMOTE]:
                w.words[REMOTE] = 0
                w.release()
                self._note("公网验证中断，已撤销远程控制")
            self.tunnel = "验证中"
            if self.bad_probes >= 4 and now - self.connected_at >= 20:
                self._drop_tunnel()
                reason = (
                    "公网访问受限，请检查访问策略"
                    if status == "denied"
                    else "公网未连通，请核对域名、网络和目标端口"
                )
                self._retry("tunnel", reason)

    def _watch(self):
        try:
            while not self.quit.is_set():
                with self.lock:
                    try:
                        self._tick()
                    except Exception:  # noqa: BLE001 - supervision boundary, always fail closed
                        self._drop_service()
                        self._retry("service", "服务管理异常")
                self.wake.wait(0.25)
                self.wake.clear()
        finally:
            with self.lock:
                self._drop_service()

    def close(self):
        if self.quit.is_set():
            return
        self.quit.set()
        self.wake.set()
        self.thread.join(10)
        self.logger.removeHandler(self.handler)
        self.handler.close()
