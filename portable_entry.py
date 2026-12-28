"""Windows x64 executable entry point. Start multiprocessing before importing Tk."""

import multiprocessing
import os
from pathlib import Path


def main():
    import ctypes

    from app.portable.windows import Activation, session_id

    if not session_id():
        return 1
    activation = Activation()
    try:
        if not activation.primary:
            return 0
        import tkinter as tk

        from app.portable.controller import Controller
        from app.portable.ui import Window

        ctypes.windll.user32.SetProcessDpiAwarenessContext(-4)
        root = tk.Tk()
        root.withdraw()
        controller = Controller(Path(os.environ["LOCALAPPDATA"]) / "DotBridge")
        try:
            window = Window(root, controller)

            def check_activation():
                if not window.closing:
                    if activation.requested():
                        window.show()
                    root.after(250, check_activation)

            check_activation()
            root.mainloop()
            return 0
        finally:
            controller.close()
    except Exception:  # noqa: BLE001 - windowed startup must not expose local configuration details
        ctypes.windll.user32.MessageBoxW(
            None,
            "启动失败。请检查当前 Windows 用户的本地配置、文件权限和临时目录。"
            "\n已保留原有配置。",
            "DotBridge V6.4 Portable",
            0x10,
        )
        return 1
    finally:
        activation.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
