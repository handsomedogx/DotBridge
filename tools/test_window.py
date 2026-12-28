"""Standalone, disposable full-screen target for the real DXGI tests."""

import os
import queue
import sys
import threading
import tkinter as tk


def run():
    root = tk.Tk()
    root.title("DotBridge V6 / isolated test")
    root.attributes("-fullscreen", True)
    root.attributes("-topmost", "--backdrop" not in sys.argv)
    root.bind("<Escape>", lambda _: root.destroy())
    root.after(140000, root.destroy)
    view = tk.Canvas(root, bg="#10253c", highlightthickness=0)
    view.pack(fill="both", expand=True)
    view.create_text(
        108,
        100,
        text="DotBridge   /   V6",
        anchor="w",
        fill="#67e3c1",
        font=("Segoe UI", 20),
    )
    title = view.create_text(
        108, 212, text="DXGI   01", anchor="w", fill="white", font=("Segoe UI", 62)
    )
    notice = (
        "正在比较 V4 和 V6 的画面更新速度。按 Esc 可结束测试。"
        if "--benchmark" in sys.argv
        else "正在验证 60 秒静止画面及局部更新。按 Esc 可结束测试。"
    )
    view.create_text(
        108, 316, text=notice, anchor="w", fill="#c1cbd7", font=("Microsoft YaHei", 18)
    )
    panel = view.create_rectangle(110, 405, 720, 705, fill="#134b63", outline="")

    def update(event):
        if event.char in ("1", "2"):
            view.itemconfigure(title, text="DXGI   0" + event.char)
            view.itemconfigure(
                panel, fill="#22bbaa" if event.char == "1" else "#ee8822"
            )

    root.bind("<KeyPress-1>", update)
    root.bind("<KeyPress-2>", update)
    view.bind(
        "<MouseWheel>",
        lambda _: view.create_rectangle(148, 440, 309, 510, fill="#ffcc55", outline=""),
    )
    view.bind(
        "<B1-Motion>",
        lambda e: view.create_rectangle(
            e.x - 8, e.y - 8, e.x + 8, e.y + 8, fill="#44cc77", outline=""
        ),
    )
    root.update()
    root.focus_force()
    commands = queue.Queue()

    def listen():
        for line in sys.stdin:
            commands.put(line.strip())
        commands.put("exit")

    def process():
        while not commands.empty():
            cmd = commands.get()
            if cmd == "exit":
                root.destroy()
                return
            if cmd == "timer":
                root.after(500, lambda: view.itemconfigure(title, text="DXGI   02"))
        root.after(30, process)

    threading.Thread(target=listen, daemon=True).start()
    process()
    print(os.getpid(), flush=True)
    root.mainloop()


if __name__ == "__main__":
    run()
