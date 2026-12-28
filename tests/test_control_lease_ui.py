"""Observe renewals over real WS and HTTP in a synthetic, headless console."""

import pytest
from test_api import PASSWORD

pytest.importorskip("playwright.sync_api")
pytest_plugins = ["test_console"]


@pytest.mark.parametrize("mode", ["compat", "https"])
def test_renew_only_on_live_activity_and_never_reacquire(page, console, mode):
    origin, desktop = console
    calls = []
    page.on(
        "request",
        lambda req: (
            calls.append(req.url.split("/")[-1]) if "/api/control/" in req.url else None
        ),
    )
    page.add_init_script("""const interval=window.setInterval.bind(window);
        window.setInterval=(fn,delay,...args)=>{
            if (fn.name==="renewActiveLease" && delay===15000) {
                window.taskTick=fn;
                return 0;
            }
            return interval(fn,delay,...args);
        };""")
    page.goto(origin)
    page.fill("#password", PASSWORD)
    page.click("#login [type=submit]")
    page.locator("#acquire").wait_for()
    page.evaluate("mode => live.setMode(mode)", mode)
    page.click("#acquire")
    page.wait_for_function("() => valid() && live.link.confirmedFrame===frame.frame_id")
    assert page.evaluate("remaining(leaseEnd)") > 280
    page.evaluate("taskTick()")
    assert calls == ["acquire"]
    page.fill("#command", "[]")
    page.evaluate("taskTick()")
    assert calls == ["acquire", "renew"]
    page.evaluate("taskTick()")
    assert calls == ["acquire", "renew"]
    page.fill("#command", "{}")
    page.evaluate("() => {live.stop();return taskTick()}")
    assert calls == ["acquire", "renew"]
    page.click("#release")
    page.wait_for_function("()=>lease==='free'")
    page.evaluate("taskTick()")
    assert calls == ["acquire", "renew", "release"]
    assert not desktop.events
