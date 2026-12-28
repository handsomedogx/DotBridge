"""Opaque disposable static surface, optionally with a hole for the real tray clock."""

import ctypes as ct
import sys
import threading
import tkinter as tk
from ctypes import wintypes as wt


def main(clock):
    user = ct.windll.user32
    user.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
    width, height = user.GetSystemMetrics(0), user.GetSystemMetrics(1)
    if (width, height) != (1920, 1080):
        raise RuntimeError("Expected one 1080p primary display")
    root = tk.Tk()
    root.title("DotBridge / WSS lab")
    root.configure(bg="#172b43")
    root.overrideredirect(True)
    hole = (width - 114, height - 44, width - 15, height - 21)
    # Do not use a fullscreen exclusive window for the clock case, as this can
    # hide Shell_TrayWnd. Cover the area above the bar and only mask other icons.
    left, top, right, bottom = hole
    task = wt.RECT()
    if clock:
        user.FindWindowW.restype = wt.HWND
        tray = user.FindWindowW("Shell_TrayWnd", None)
        if (
            not tray
            or not user.GetWindowRect(wt.HWND(tray), ct.byref(task))
            or not (height - 96 <= task.top < top and task.bottom == height)
        ):
            raise RuntimeError("Expected a visible bottom taskbar at 100% scaling")
    h = task.top if clock else height
    root.geometry(f"{width}x{h}+0+0")
    root.attributes("-topmost", True)
    label = "仅显示系统任务栏时钟" if clock else "静止画面"
    tk.Label(
        root,
        text="DotBridge  /  WSS",
        bg="#172b43",
        fg="#6edcc6",
        font=("Segoe UI", 28),
    ).place(x=96, y=96)
    tk.Label(
        root, text=label, bg="#172b43", fg="white", font=("Microsoft YaHei", 44)
    ).place(x=96, y=186)
    tk.Label(
        root,
        text="正在测量传输量。按 Esc 可中止。",
        bg="#172b43",
        fg="#b3c3dd",
        font=("Microsoft YaHei", 18),
    ).place(x=96, y=308)
    if clock:
        for x, y, w, h in (
            (0, task.top, left, height - task.top),
            (right, task.top, width - right, height - task.top),
            (left, task.top, right - left, top - task.top),
            (left, bottom, right - left, height - bottom),
        ):
            mask = tk.Toplevel(root)
            mask.overrideredirect(True)
            mask.geometry(f"{w}x{h}+{x}+{y}")
            mask.configure(bg="#172b43")
            mask.attributes("-topmost", True)
    root.update()
    root.focus_force()
    root.bind_all("<Escape>", lambda _: root.destroy())
    root.after(180000, root.destroy)
    done = threading.Event()

    def listen():
        sys.stdin.readline()
        done.set()

    def check():
        if done.is_set():
            root.destroy()
        else:
            root.after(80, check)

    threading.Thread(target=listen, daemon=True).start()
    check()
    print("ready", flush=True)
    root.mainloop()


if __name__ == "__main__":
    main("--clock" in sys.argv)
