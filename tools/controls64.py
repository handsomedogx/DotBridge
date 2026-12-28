"""External portable EXE acceptance, strictly isolated from the regular service.

Run --prepare once, then launch dist/DotBridge.exe with LOCALAPPDATA set to
this checkout's .runtime/desk-test. Use --real only on an idle, single-screen
1080p Windows test desktop. No .env, public origin or production credentials.
"""

import argparse
import json
import secrets
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import psutil

from app.portable.store import Profile, Store, _dpapi, hash_password, verify_password

BASE = Path(__file__).resolve().parents[1]

HOME = BASE / ".runtime" / "desk-test"
CONFIG = HOME / "DotBridge"
SECRET = HOME / "test-password.dpapi"
EXE = BASE / "dist" / "DotBridge.exe"
PORT = 28765
URL = "http://127.0.0.1:28765"
WS = "ws://127.0.0.1:28765/api/live/ws"


def require(ok, why):
    if not ok:
        raise RuntimeError(why)


def verify_paths():
    for path in (HOME, CONFIG, SECRET, CONFIG / "profile.dpapi", EXE):
        require(path.resolve() == path, "Unexpected path redirection")


def listeners():
    return [
        c
        for c in psutil.net_connections(kind="tcp4")
        if c.status == psutil.CONN_LISTEN and c.laddr.port == PORT
    ]


def prepare():
    require(not listeners(), "Test port is occupied")
    require(not HOME.exists(), "Refusing to overwrite an existing test directory")
    password = secrets.token_urlsafe(36)
    profile = Profile(
        password_hash=hash_password(password),
        port=PORT,
        minimized=True,
        run_service=True,
        recover=False,
    )
    Store(CONFIG).save(profile)
    with SECRET.open("xb") as out:
        out.write(_dpapi(password.encode("ascii"), protect=True))
    require(read_password() == password, "Test profile round-trip failed")
    print("Prepared isolated profile, port 28765. No tunnel or autostart.")


def read_password():
    require(SECRET.is_file() and CONFIG.is_dir(), "Prepare the profile first")
    profile = Store(CONFIG).load()
    password = _dpapi(SECRET.read_bytes(), protect=False).decode("ascii")
    require(
        profile.port == PORT
        and profile.run_service
        and not any(
            (profile.token, profile.hostname, profile.autostart, profile.run_tunnel)
        )
        and verify_password(password, profile.password_hash),
        "Unexpected test profile",
    )
    return password


def identify():
    active = listeners()
    require(
        len(active) == 1 and active[0].laddr.ip == "127.0.0.1", "Wrong test binding"
    )
    worker = psutil.Process(active[0].pid)
    require(
        EXE.is_file() and Path(worker.exe()).resolve() == EXE, "Wrong listener binary"
    )
    require(
        Path(worker.environ().get("LOCALAPPDATA", "")).resolve() == HOME,
        "Wrong listener profile",
    )
    return worker


def run(cases):
    from playwright.sync_api import sync_playwright

    from app.portable.windows import desktop_available
    from tools import bench62, controls63, target_lab
    from tools import bench62_controls as control
    from tools.bench63 import check_input, last_input
    from tools.lab import wait

    require(__debug__, "Assertions required")
    password, worker = read_password(), identify()
    require(desktop_available(), "Interactive desktop unavailable")
    report = {
        "utc": datetime.now(UTC).isoformat(),
        "version": "6.4 Portable",
        "guard": "LabTarget on outbound requests; packaged server checks unchanged",
        "runs": [],
    }
    baseline = last_input()

    @contextmanager
    def client(pw, desktop, factory, row):
        nonlocal baseline
        check_input(baseline)
        require(identify() == worker, "Test listener changed")
        identity = desktop._window_identity(desktop.verify().hwnd)
        require(identity, "No target identity")
        sockets = []
        refused = []
        browser = pw.chromium.launch(
            channel="msedge", headless=True, args=["--no-proxy-server"]
        )
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960})
            page.set_default_timeout(12000)
            page.on("websocket", lambda ws: sockets.append(ws.url == WS))

            def gate(route):
                req = route.request
                path = urlsplit(req.url).path
                try:
                    require(req.url.startswith(URL + "/"), "Off-origin request")
                    if path == "/api/execute":
                        check_input(baseline)
                        require(
                            req.method == "POST"
                            and worker.is_running()
                            and sockets == [True]
                            and desktop_available(),
                            "Disconnected test workstation",
                        )
                        (action,) = req.post_data_json["actions"]
                        focus = desktop.verify()
                        require(
                            desktop._window_identity(focus.hwnd) == identity,
                            "Changed target identity",
                        )
                        left, top, right, bottom = focus.rect
                        require(
                            action == {"type": "key", "keys": ["5"]}
                            or (
                                action.get("type") == "element"
                                and action.get("action") == "invoke"
                            )
                            or (
                                action.get("type") == "click"
                                and left < action["x"] < right
                                and top < action["y"] < bottom
                            ),
                            "Invalid test action",
                        )
                        desktop.permit(action)
                    else:
                        require(
                            path == "/"
                            or path.startswith("/static/")
                            or path
                            in {
                                "/api/login",
                                "/api/logout",
                                "/api/status",
                                "/api/tree",
                                "/api/control/acquire",
                                "/api/control/release",
                                "/api/control/renew",
                                "/api/live/connect",
                                "/api/live/diagnostics",
                            },
                            "Unexpected request",
                        )
                except Exception:  # noqa: BLE001 - reject any unverified desktop input before dispatch
                    refused.append(True)
                    return route.abort()
                route.continue_()

            def completed(response):
                nonlocal baseline
                if response.url == URL + "/api/execute" and response.status == 200:
                    # Only the test's own confirmed input may advance this clock.
                    baseline = last_input()

            page.route("**/*", gate)
            page.on("response", completed)
            page.goto(URL)
            require(
                "V6.4 Portable" in page.title() and page.url == URL + "/",
                "Invalid version",
            )
            page.fill("#password", password)
            page.click("#login [type=submit]")
            page.locator("#acquire").wait_for()
            require(
                page.evaluate("live.portable && !live.rtcEnabled && lease==='free'"),
                "Not idle",
            )
            page.evaluate(target_lab.INSTRUMENT)
            page.evaluate(bench62.MONITOR)
            check_input(baseline)
            desktop.verify()
            page.click("#acquire")
            try:
                wait(
                    lambda: page.evaluate(
                        "live.link?.route==='WS' && valid() && live.link.confirmedFrame"
                    ),
                    20,
                )
                require(sockets == [True], "Unexpected WebSocket")
                row.update(
                    page.evaluate("""() => ({route:live.link.route,
                    first_ms:Math.round(lab.first-lab.begin), resolution:[frame.width,frame.height]})""")
                )
                yield page
                require(
                    not refused
                    and sockets == [True]
                    and page.evaluate("live.link?.route==='WS'"),
                    "Unexpected channel or blocked request",
                )
            finally:
                try:
                    if page.evaluate("mine()"):
                        page.click("#release")
                        wait(lambda: page.evaluate("!mine() && !live.link"))
                finally:
                    page.evaluate("async () => {if (csrf) await api('logout',{});}")
        finally:
            browser.close()

    output = HOME / (
        "controls-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json"
    )
    print(f"Report: {output}", flush=True)
    with (
        sync_playwright() as pw,
        patch.object(control, "digits", controls63.addition),
        patch.object(bench62, "instrumented", client),
    ):
        for case in cases:
            row = {"stage": case, "passed": False}
            try:
                check_input(baseline)
                require(
                    identify() == worker and desktop_available(), "Target unavailable"
                )
                control.run_app(SimpleNamespace(version="63"), case, pw, row, bench62)
            except Exception as exc:  # noqa: BLE001 - never include desktop context in reports
                row.update(failure=type(exc).__name__, passed=False)
                tb = exc.__traceback__
                while tb:
                    src = Path(tb.tb_frame.f_code.co_filename)
                    if src.name in (
                        "controls64.py",
                        "controls63.py",
                        "bench62_controls.py",
                        "target_lab.py",
                    ):
                        row["line"] = f"{src.name} {tb.tb_lineno}"
                    tb = tb.tb_next
            row["outbound_permits"] = row.pop("dispatches", 0)
            row["verified_actions"] = sum(
                a.get("verified") is True for a in row.get("actions", [])
            )
            row.pop("rectangles_top20", None)
            report["runs"].append(row)
            output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            print(
                case,
                row["passed"],
                row["verified_actions"],
                row.get("failure"),
                row.get("line"),
                flush=True,
            )
            if not row["passed"]:
                return 1
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", action="store_true")
    mode.add_argument("--real", action="store_true")
    parser.add_argument(
        "--cases",
        nargs="+",
        choices=("calculator", "edge"),
        default=["calculator", "edge"],
    )
    args = parser.parse_args()
    verify_paths()
    if args.prepare:
        prepare()
    else:
        sys.exit(run(args.cases))
