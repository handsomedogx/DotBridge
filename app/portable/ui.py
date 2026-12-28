"""Portable controller surface. Only the Tk thread touches widgets."""

import queue
import secrets
import threading
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox

from PIL import ImageTk

from .icon import icon
from .store import LEASE_OPTIONS

BG, PANEL, LINE, INPUT = "#0c131b", "#141f2b", "#2a3948", "#0e1721"
TEXT, MUTED, MINT, GOLD = "#edf4f8", "#a4b6c8", "#73e5bd", "#f9c27c"
BUTTONS = {
    "normal": ("#243546", TEXT, "#30465a"),
    "primary": (MINT, "#08291e", "#99f0d2"),
    "danger": ("#652b38", "#ffd4d8", "#883443"),
    "link": (PANEL, MINT, "#1d3841"),
}
MODES = {"ai": "AI · 2 Mbps", "balanced": "平衡 · 4 Mbps", "smooth": "流畅 · 8 Mbps"}
TITLE = "DotBridge V6.4 Portable"


class Window:
    def __init__(self, root, controller):
        self.root = root
        self.controller = controller
        self.scale = max(1.0, root.winfo_fpixels("1i") / 96)
        self.closing = False
        self.commands = queue.SimpleQueue()
        self.tray = None
        self.tray_ready = False
        self.log_window = None
        self.status = {}
        self.badges = {}
        self.readouts = {}
        self.root.title(TITLE)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        self.root.bind("<Control-q>", lambda _event: self.close())
        self.logo = ImageTk.PhotoImage(icon(self.px(35)), master=root)
        self.root.iconphoto(True, self.logo)
        state = controller.snapshot()
        self._header()
        self._footer()
        self._body()
        self._service()
        self._tunnel(state)
        self._security()
        self._settings(state)
        self._render(state)
        self._layout(2)
        self.root.update_idletasks()
        width = min(self.px(960), root.winfo_screenwidth() - self.px(36))
        height = min(
            root.winfo_screenheight() - self.px(98),
            self.body.winfo_reqheight()
            + self.header.winfo_reqheight()
            + self.footer.winfo_reqheight()
            + self.px(8),
        )
        self.root.minsize(min(width, self.px(510)), min(height, self.px(380)))
        self.root.geometry(
            f"{width}x{height}+{(root.winfo_screenwidth() - width) // 2}"
            f"+{(root.winfo_screenheight() - height) // 3}"
        )
        self._tray()
        if not state["minimized"] or not state["has_password"]:
            self.show()
        else:
            self.root.after(2500, self._check_tray)
        self.timer = self.root.after(200, self._poll)

    def px(self, amount):
        return round(amount * self.scale)

    def font(self, size, bold=False):
        return ("Microsoft YaHei UI", -self.px(size), "bold" if bold else "normal")

    def frame(self, parent, bg=PANEL, **options):
        return tk.Frame(parent, bg=bg, bd=0, **options)

    def label(self, parent, text, size=13, fg=TEXT, bold=False, **options):
        return tk.Label(
            parent,
            text=text,
            font=self.font(size, bold),
            bg=parent["bg"],
            fg=fg,
            bd=0,
            padx=0,
            pady=0,
            **options,
        )

    def button(self, parent, text, command, style="normal"):
        bg, fg, active = BUTTONS[style]
        return tk.Button(
            parent,
            text=text,
            command=command,
            font=self.font(13, True),
            bg=bg,
            fg=fg,
            bd=0,
            activebackground=active,
            activeforeground=fg,
            relief="flat",
            cursor="hand2",
            padx=self.px(12),
            pady=self.px(6),
            highlightthickness=0,
            disabledforeground="#365d5c" if style == "primary" else "#6e8499",
        )

    def _header(self):
        self.header = bar = self.frame(
            self.root, BG, padx=self.px(22), pady=self.px(16)
        )
        bar.pack(fill="x")
        self.label(bar, "", image=self.logo).pack(side="left")
        self.label(bar, "DotBridge", 22, TEXT, True).pack(side="left", padx=self.px(10))
        self.version = self.label(bar, "V6.4  Portable", 13, MINT, True)
        self.version.pack(side="left")
        for name, fn in (
            ("退出", self.close),
            ("运行日志", self.logs),
            ("导入 .env", self.import_env),
        ):
            self.button(bar, name, fn).pack(side="right", padx=(self.px(7), 0))

    def _footer(self):
        self.footer = bar = self.frame(
            self.root, BG, padx=self.px(22), pady=self.px(14)
        )
        bar.pack(fill="x", side="bottom")
        self.button(bar, "紧急停止", self.controller.emergency, "danger").pack(
            side="right"
        )
        self.button(bar, "最小化到托盘", self.hide).pack(side="right", padx=self.px(9))
        self.notice = self.label(bar, "", 13, MUTED, justify="left", anchor="w")
        self.notice.pack(side="left", fill="x", expand=True)
        self.notice.bind(
            "<Configure>", lambda e: self.notice.configure(wraplength=e.width)
        )

    def _body(self):
        self.viewport = tk.Canvas(self.root, bg=BG, bd=0, highlightthickness=0)
        self.scroll = tk.Scrollbar(self.root, command=self.viewport.yview)
        self.viewport.configure(yscrollcommand=self.scroll.set)
        self.viewport.pack(fill="both", expand=True)
        self.body = self.frame(self.viewport, BG, padx=self.px(15))
        self.window = self.viewport.create_window(0, 0, anchor="nw", window=self.body)
        self.panels = []
        self.columns = None
        self.viewport.bind("<Configure>", self._resize)
        self.body.bind("<Configure>", self._resize)
        self.root.bind("<MouseWheel>", self._wheel)

    def _wheel(self, event):
        if self.viewport.winfo_height() < self.body.winfo_reqheight():
            self.viewport.yview_scroll(-int(event.delta / 120), "units")

    def _layout(self, columns):
        if columns == self.columns:
            return
        self.columns = columns
        for i in range(2):
            self.body.columnconfigure(
                i, weight=int(i < columns), uniform="cards" if i < columns else ""
            )
        for i, panel in enumerate(self.panels):
            panel.grid(
                row=i // columns,
                column=i % columns,
                sticky="nsew",
                padx=self.px(7),
                pady=self.px(6),
            )

    def _resize(self, _event):
        width = self.viewport.winfo_width()
        if width < 2:
            return
        self._layout(2 if width >= self.px(895) else 1)
        if width < self.px(630):
            self.version.pack_forget()
        elif not self.version.winfo_manager():
            self.version.pack(side="left")
        self.viewport.itemconfigure(self.window, width=width)
        self.viewport.configure(scrollregion=self.viewport.bbox("all"))
        if self.viewport.winfo_height() < self.body.winfo_reqheight():
            if not self.scroll.winfo_manager():
                self.scroll.pack(side="right", fill="y", before=self.viewport)
        else:
            self.scroll.pack_forget()
            self.viewport.yview_moveto(0)

    def _panel(self, name, title):
        area = self.frame(
            self.body,
            highlightbackground=LINE,
            highlightthickness=1,
            padx=self.px(19),
            pady=self.px(16),
        )
        self.panels.append(area)
        top = self.frame(area)
        top.pack(fill="x", pady=(0, self.px(13)))
        self.frame(top, MINT, width=self.px(3), height=self.px(15)).pack(side="left")
        self.label(top, title, 17, TEXT, True).pack(side="left", padx=self.px(9))
        self.badges[name] = self.label(top, "", 12, MUTED, True)
        self.badges[name].pack(side="right")
        return area

    def _service(self):
        area = self._panel("service", "服务状态")
        data = self.frame(area)
        data.pack(fill="both", expand=True)
        for column in (0, 1):
            data.columnconfigure(column, weight=1, uniform="facts")
        for i, (key, text) in enumerate(
            (
                ("device", "设备名称"),
                ("session", "Windows 会话"),
                ("resolution", "桌面分辨率"),
                ("uptime", "运行时长"),
                ("port", "本机端口"),
                ("transport", "画面通道"),
            )
        ):
            cell = self.frame(data)
            cell.grid(row=i // 2, column=i % 2, sticky="ew", pady=(0, self.px(8)))
            self.label(cell, text, 12, MUTED).pack(anchor="w")
            self.readouts[key] = self.label(
                cell, "", 14, TEXT, True, anchor="w", width=1
            )
            self.readouts[key].pack(fill="x")
        self.readouts["transport"].configure(text="WSS  /  HTTPS")
        row = self.frame(area)
        row.pack(side="bottom", fill="x", pady=(self.px(6), 0))
        self.start = self.button(row, "启动服务", self.controller.start, "primary")
        self.start.pack(side="left")
        self.stop = self.button(row, "停止", self.controller.stop)
        self.stop.pack(side="left", padx=self.px(8))
        self.button(row, "重启", self.controller.restart).pack(side="left")
        self.workbench = self.button(row, "本机工作台 ↗", self.open_local, "link")
        self.workbench.pack(side="right")

    def _entry(self, row, secret=False):
        return tk.Entry(
            row,
            bg=INPUT,
            fg=TEXT,
            font=self.font(14),
            relief="flat",
            bd=0,
            highlightthickness=1,
            highlightbackground=LINE,
            highlightcolor=MINT,
            insertbackground=MINT,
            selectbackground="#236652",
            width=8,
            exportselection=False,
            show="●" if secret else "",
        )

    def _tunnel(self, state):
        area = self._panel("tunnel", "固定隧道")
        self.hostname = self.token = None
        for text, secret in [("公网域名", False), ("隧道令牌", True)]:
            row = self.frame(area)
            row.pack(fill="x", pady=(0, self.px(8)))
            self.label(row, text, 13, MUTED).pack(side="left", padx=(0, self.px(12)))
            entry = self._entry(row, secret)
            entry.pack(fill="x", expand=True, ipady=self.px(6))
            if secret:
                self.token = entry
            else:
                self.hostname = entry
                self.hostname.insert(0, state["hostname"])
        self.token_hint = self.label(area, "", 12, MUTED)
        self.token_hint.pack(anchor="w")
        self.address = self.button(area, "", self.open_public, "link")
        self.address.configure(width=1, anchor="w", padx=0)
        self.address.pack(fill="x", pady=self.px(3))
        row = self.frame(area)
        row.pack(side="bottom", fill="x")
        self.button(row, "保存隧道", self.save_tunnel).pack(side="left")
        self.connect = self.button(row, "启动", self.controller.start_tunnel)
        self.connect.pack(side="left", padx=self.px(7))
        self.disconnect = self.button(row, "停止", self.controller.stop_tunnel)
        self.disconnect.pack(side="left")
        self.button(row, "连接诊断", self.controller.diagnose, "link").pack(
            side="right"
        )

    def _security(self):
        area = self._panel("password", "访问安全")
        self.label(
            area, "新登录密码  ·  24–256 个字符，保存后无法查看", 13, MUTED
        ).pack(anchor="w")
        row = self.frame(area)
        row.pack(fill="x", pady=(self.px(7), self.px(10)))
        self.reveal = self.button(row, "显示", self.toggle)
        self.reveal.pack(side="right", padx=(self.px(7), 0))
        self.password = self._entry(row, True)
        self.password.pack(fill="x", expand=True, ipady=self.px(6))
        row = self.frame(area)
        row.pack(fill="x")
        self.button(row, "随机生成", self.generate).pack(side="left")
        self.button(row, "复制新密码", self.copy).pack(side="left", padx=self.px(8))
        self.button(row, "保存密码", self.save_password, "primary").pack(side="right")
        row = self.frame(area)
        row.pack(side="bottom", fill="x")
        self.button(row, "释放控制", self.controller.release).pack(side="right")
        self.control = self.label(row, "", 13, TEXT)
        self.control.pack(side="left")
        self.frame(area, LINE, height=1).pack(fill="x", pady=self.px(14))

    def _settings(self, state):
        area = self._panel("settings", "运行设置")
        self.badges["settings"].configure(text="登录用户会话")
        self.flags = {}
        for key, text in [
            ("autostart", "登录 Windows 后自动启动"),
            ("minimized", "启动后最小化到系统托盘"),
            ("recover", "网络断开后自动恢复连接"),
        ]:
            flag = tk.BooleanVar(self.root, state[key])
            self.flags[key] = flag
            tk.Checkbutton(
                area,
                variable=flag,
                text=text,
                bd=0,
                highlightthickness=0,
                font=self.font(13),
                bg=PANEL,
                fg=TEXT,
                selectcolor="#286653",
                activeforeground=MINT,
                activebackground=PANEL,
                cursor="hand2",
            ).pack(anchor="w", pady=self.px(1))
        self.mode = tk.StringVar(self.root, state["default_mode"])
        self.label(area, "默认画面码率", 12, MUTED).pack(
            anchor="w", pady=(self.px(8), self.px(5))
        )
        row = self.frame(area)
        row.pack(fill="x")
        self._choices(row, self.mode, MODES.items())
        row = self.frame(area)
        row.pack(side="bottom", fill="x", pady=(self.px(11), 0))
        self.label(row, "控制租约", 13, TEXT).pack(side="left")
        self.lease_ttl = tk.IntVar(self.root, state["lease_ttl"])
        options = self.frame(row)
        options.pack(side="left", fill="x", expand=True, padx=self.px(10))
        self._choices(
            options, self.lease_ttl, [(n, f"{n / 60:g} 分") for n in LEASE_OPTIONS]
        )
        self.button(row, "保存设置", self.save_settings).pack(side="right")

    def _choices(self, row, variable, items):
        for i, (key, text) in enumerate(items):
            row.columnconfigure(i, weight=1, uniform="choice")
            tk.Radiobutton(
                row,
                text=text,
                value=key,
                variable=variable,
                indicatoron=False,
                font=self.font(12, True),
                bg=INPUT,
                fg=TEXT,
                activeforeground=MINT,
                activebackground="#30465a",
                selectcolor="#226052",
                bd=0,
                highlightthickness=0,
                relief="flat",
                cursor="hand2",
                padx=0,
                pady=self.px(6),
            ).grid(row=0, column=i, sticky="ew", padx=1)

    def _render(self, status):
        old = self.status
        self.status = status
        for key in ("device", "session", "resolution", "uptime", "port"):
            if status[key] != old.get(key):
                self.readouts[key].configure(text=status[key] or "—")
        if status["hostname"] != old.get("hostname") and old:
            self.hostname.delete(0, "end")
            self.hostname.insert(0, status["hostname"])
        has_password = status["has_password"]
        self.badges["password"].configure(
            text="密码已设置" if has_password else "请先设置密码",
            fg=MINT if has_password else GOLD,
        )
        running, online = status["running"], status["online"]
        self.badges["service"].configure(
            text="●  " + status["service"], fg=MINT if running else MUTED
        )
        self.badges["tunnel"].configure(
            text="●  " + status["tunnel"], fg=MINT if online else MUTED
        )
        self.control.configure(text=f"控制权    {status['control']}")
        self.token_hint.configure(
            text="令牌已保存 · 留空保留，输入新令牌可替换"
            if status["has_token"]
            else "请填写域名与 Cloudflare Tunnel Token"
        )
        self.address.configure(
            text="https://" + status["hostname"] + " ↗"
            if online
            else "切换设备前，请先停止旧设备上的隧道。",
            state="normal" if online else "disabled",
            disabledforeground=MUTED,
        )
        for button, enabled in (
            (self.start, not running),
            (self.stop, True),
            (self.workbench, running),
            (self.connect, not status["tunnel_active"]),
            (self.disconnect, True),
        ):
            button.configure(state="normal" if enabled else "disabled")
        if old.get("message") != status["message"] or not old:
            self._notice(
                status["message"]
                or "关闭窗口后服务仍在托盘运行，选择「退出」结束程序。"
            )

    def _notice(self, message):
        self.notice.configure(text=message)

    def _save(self, method, *args):
        try:
            method(*args)
        except ValueError as exc:
            messagebox.showerror("未能保存", str(exc), parent=self.root)
        except (OSError, RuntimeError):
            messagebox.showerror(
                "未能保存", "请检查配置及当前用户的写入权限。", parent=self.root
            )
        else:
            self._render(self.controller.snapshot())
            return True
        return False

    def save_tunnel(self):
        hostname = self.hostname.get().strip()
        token = self.token.get().strip()
        if self._save(self.controller.save_tunnel, hostname, token):
            self.token.delete(0, "end")

    def save_settings(self):
        self._save(
            self.controller.save_settings,
            self.flags["autostart"].get(),
            self.flags["minimized"].get(),
            self.flags["recover"].get(),
            self.mode.get(),
            self.lease_ttl.get(),
        )

    def toggle(self):
        visible = bool(self.password["show"])
        self.password.configure(show="" if visible else "●")
        self.reveal.configure(text="隐藏" if visible else "显示")

    def _clear_password(self):
        self.password.delete(0, "end")
        if not self.password["show"]:
            self.toggle()

    def generate(self):
        self._clear_password()
        self.password.insert(0, secrets.token_urlsafe(24))
        self._notice("已生成随机密码。请先复制并妥善保管，再点击「保存密码」。")

    def copy(self):
        if not self.password.get():
            self._notice("请填写或随机生成新密码。已保存的密码无法取回。")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(self.password.get())
        except tk.TclError:
            self._notice("剪贴板暂时不可用，请重试。")
            return
        self._notice("新密码已复制。请妥善保管，使用后清空剪贴板。")

    def save_password(self):
        value = self.password.get()
        if not 24 <= len(value.strip()) <= 256:
            self._notice("请填写 24–256 个字符，或使用「随机生成」。")
            return
        if messagebox.askokcancel(
            "确认保存登录密码",
            "保存后无法查看原文，所有远程会话和控制权都会被撤销。\n"
            "请确认已妥善记录新密码。",
            parent=self.root,
        ) and self._save(self.controller.save_password, value):
            self._clear_password()

    def import_env(self):
        path = filedialog.askopenfilename(
            title="导入旧版配置",
            parent=self.root,
            filetypes=[("DotBridge 配置", ".env"), ("全部文件", "*.*")],
        )
        if (
            path
            and messagebox.askokcancel(
                "导入旧版配置",
                "导入将替换现有的登录密码和隧道配置。原文件会保留。\n"
                "启用新设备前请先停止旧设备上的隧道。",
                parent=self.root,
            )
            and self._save(self.controller.import_env, path)
        ):
            self.hostname.delete(0, "end")
            self.hostname.insert(0, self.status["hostname"])
            self.token.delete(0, "end")
            self._clear_password()
            for key, flag in self.flags.items():
                flag.set(self.status[key])
            self.mode.set(self.status["default_mode"])
            self.lease_ttl.set(self.status["lease_ttl"])

    def open_public(self):
        status = self.controller.snapshot()
        if status["online"]:
            webbrowser.open("https://" + status["hostname"])

    def open_local(self):
        status = self.controller.snapshot()
        if status["running"]:
            webbrowser.open(f"http://127.0.0.1:{int(status['port'])}/")

    def logs(self):
        if self.log_window and self.log_window.winfo_exists():
            self.log_window.lift()
            return
        window = self.log_window = tk.Toplevel(self.root, bg=BG)
        window.title("DotBridge · 本地运行日志")
        window.transient(self.root)
        window.geometry(f"{self.px(680)}x{self.px(420)}")
        text = tk.Text(
            window,
            bg=INPUT,
            fg=TEXT,
            font=self.font(13),
            wrap="word",
            bd=0,
            padx=self.px(12),
            pady=self.px(10),
        )
        scroll = tk.Scrollbar(window, command=text.yview)
        text.configure(yscrollcommand=scroll.set)

        def refresh():
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("1.0", self.controller.logs() or "暂无日志")
            text.see("end")
            text.configure(state="disabled")

        self.button(window, "刷新日志", refresh).pack(side="bottom", pady=self.px(10))
        scroll.pack(side="right", fill="y")
        text.pack(fill="both", expand=True)
        refresh()

    def _tray(self):
        import pystray

        def item(title, callback, default=False):
            return pystray.MenuItem(
                title, lambda: self.commands.put(callback), default=default
            )

        menu = pystray.Menu(
            item("打开 DotBridge", self.show, True),
            pystray.Menu.SEPARATOR,
            item("启动服务", self.controller.start),
            item("停止服务", self.controller.stop),
            item("重启服务", self.controller.restart),
            item("紧急停止", self.controller.emergency),
            pystray.Menu.SEPARATOR,
            item("退出 DotBridge", self.close),
        )
        self.tray = pystray.Icon("DotBridge", icon(64), TITLE, menu)

        def setup(tray):
            if self.closing:
                tray.stop()
                return
            tray.visible = True
            self.tray_ready = True

        def run():
            try:
                self.tray.run(setup)
            finally:
                self.tray_ready = False
                self.commands.put(self._check_tray)

        # pystray and its Win32 loop must not call Tk from a second thread.
        threading.Thread(target=run, name="DotBridge-Tray", daemon=True).start()

    def _check_tray(self):
        if not self.tray_ready and not self.closing:
            self.show()
            self._notice("系统托盘暂不可用，窗口将最小化到任务栏。")

    def _poll(self):
        try:
            while not self.commands.empty() and not self.closing:
                self.commands.get_nowait()()
            if not self.closing:
                state = self.controller.snapshot()
                if state != self.status:
                    self._render(state)
        finally:
            if not self.closing:
                self.timer = self.root.after(250, self._poll)

    def hide(self):
        if not self.password["show"]:
            self.toggle()
        if self.log_window and self.log_window.winfo_exists():
            self.log_window.destroy()
        if self.tray_ready:
            self.root.withdraw()
        else:
            self.root.iconify()

    def show(self):
        if not self.closing:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.root.after_cancel(self.timer)
        try:
            if self.tray:
                self.tray.stop()
        finally:
            try:
                self.controller.close()
            finally:
                self.root.destroy()
