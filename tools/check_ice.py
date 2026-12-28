"""Verify automatic fallback using generated pixels and the V6 test TURN settings."""

import argparse
import ipaddress
import json
import secrets
import socket
import time
from contextlib import nullcontext
from datetime import UTC, datetime

from app.core.config import Settings
from app.main import create_app
from tools.lab import browser, serve, wait
from tools.synthetic import Capture, Desktop, verify_pixels
from tools.turn import local_turn


def selected(page):
    # Never write candidate addresses, SDP or credentials to the report.
    stats = page.evaluate("""async () => {
      const link = live.link, s = await link.pc.getStats();
      const transport = [...s.values()].find(t => t.selectedCandidatePairId);
      const pair = s.get(transport.selectedCandidatePairId);
      const candidates = [s.get(pair.localCandidateId),s.get(pair.remoteCandidateId)];
      return {
        route:$('streamRoute').textContent, candidates:candidates.map(c => c.candidateType),
        relay_protocol:candidates[0].relayProtocol || null,
        relay_ips:candidates.filter(c => c.candidateType === 'relay').map(c => c.address),
        rtt_ms: link.rtt, ice_rtt_ms:link.iceRtt, bytes:link.totalBytes,
        display:['streamDelay','streamRate','streamTotal'].map(k => $(k).textContent)
      };
    }""")
    ips = stats.pop("relay_ips")
    stats["public_relays"] = sum(
        bool(ip and ipaddress.ip_address(ip).is_global) for ip in ips
    )
    return stats


def without_host_candidates(route):
    """Simulate no reachable direct pairs on this disposable test socket."""

    def remove_candidates(sdp):
        return "".join(
            line
            for line in sdp.splitlines(keepends=True)
            if not line.startswith("a=candidate:")
        )

    payload = route.request.post_data_json
    assert payload["route"] == "host"
    payload["sdp"] = remove_candidates(payload["sdp"])
    response = route.fetch(post_data=payload)
    assert response.ok
    answer = response.json()
    answer["sdp"] = remove_candidates(answer["sdp"])
    route.fulfill(response=response, json=answer)


def run(local=None, blocked=False, reject_udp=False):
    source = (
        Settings(
            password=secrets.token_urlsafe(32),
            turn_url=local[0],
            turn_user=local[1],
            turn_credential=local[2],
        )
        if local
        else Settings.load()
    )
    if source.ice_policy != "all" or (
        not source.cf_turn_key_id and not source.ice_plan("relay")[0]
    ):
        raise RuntimeError("Check V6 test TURN credentials and policy")
    desktop = Desktop()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        settings = Settings(
            password=secrets.token_urlsafe(32),
            port=sock.getsockname()[1],
            cf_turn_key_id=source.cf_turn_key_id,
            cf_turn_key_api_token=source.cf_turn_key_api_token,
            stun_url=source.stun_url,
            turn_url=source.turn_url,
            turn_tcp_url=source.turn_tcp_url,
            turn_tls_url=source.turn_tls_url,
            turn_user=source.turn_user,
            turn_credential=source.turn_credential,
            turn_expires_at=source.turn_expires_at,
        )
        app = create_app(
            settings, adapter=desktop, capture_factory=lambda d: Capture(desktop, d)
        )
        with serve(app, sock), browser() as page:
            report = {
                "utc": datetime.now(UTC).isoformat(),
                "target": "generated pixels only",
                "turn": "loopback" if local else "public",
                "trigger": "no direct candidates"
                if blocked
                else "direct channel closed",
            }
            offers = []
            preparations = []
            if reject_udp:
                report["simulated_udp_failure"] = True

                def reject_first(route):
                    assert route.request.post_data_json["transport"] == "udp"
                    route.fulfill(status=200, json={"reservation": None})

                page.route("**/api/live/prepare", reject_first, times=1)

            def record_prepare(req):
                if req.url.endswith("/api/live/prepare"):
                    preparations.append(req.post_data_json["transport"])

            page.on("request", record_prepare)
            answer_counts = []

            def record_answer(res):
                if res.url.endswith("/api/live/offer") and res.ok:
                    sdp = res.json()["sdp"]
                    answer_counts.append(
                        {
                            key: sdp.count(f" typ {key}")
                            for key in ("host", "srflx", "relay")
                        }
                    )

            page.on("response", record_answer)
            page.on(
                "request",
                lambda req: (
                    offers.append(req.post_data_json["route"])
                    if req.url.endswith("/api/live/offer")
                    else None
                ),
            )
            page.goto(f"http://127.0.0.1:{settings.port}/")
            page.fill("#password", settings.password)
            page.click("#login [type=submit]")
            start = time.monotonic()
            if blocked:
                page.route("**/api/live/offer", without_host_candidates, times=1)
            page.click("#acquire")
            if not blocked:
                wait(
                    lambda: page.evaluate(
                        "valid() && live.link.route==='直连' && live.link.bps>0"
                    )
                )
                page.wait_for_timeout(300)
                verify_pixels(page, desktop)
                report["direct"] = selected(page)
                assert report["direct"]["candidates"] == ["host", "host"]
                # Leave signaling and lease intact.
                start = time.monotonic()
                page.evaluate("live.link.channel.close()")
            try:
                wait(
                    lambda: page.evaluate(
                        "valid() && live.link.route==='TURN' && live.link.bps>0"
                    ),
                    75,
                )
            except TimeoutError:
                print(
                    json.dumps(
                        {
                            "offers": offers,
                            "preparations": preparations,
                            "answers": answer_counts,
                            "events": page.evaluate("live.events"),
                            "fallback": "timeout",
                        }
                    )
                )
                raise
            report["recovery_ms"] = round(1000 * (time.monotonic() - start))
            assert page.evaluate("frame.base_frame_id === null")
            verify_pixels(page, desktop)
            old = page.evaluate("frame.frame_id")
            desktop.value += 1
            wait(
                lambda: page.evaluate("id => valid() && frame.base_frame_id===id", old)
            )
            verify_pixels(page, desktop)
            page.wait_for_timeout(500)
            report["relay"] = selected(page)
            candidates = report["relay"]["candidates"]
            assert candidates[0] == "relay" and all(candidates)
            assert report["relay"]["public_relays"] == (
                0 if local else candidates.count("relay")
            ), report
            assert offers[0] == "host" and "relay" in offers and not desktop.clicks
            assert preparations[-1] == report["relay"]["relay_protocol"]
            if reject_udp:
                assert preparations[0] == "udp" and preparations[-1] in ("tcp", "tls")
            report["preparations"] = preparations
            report["offers"] = offers
            report["answers"] = answer_counts
            report["verified_canvas"] = ([] if blocked else ["direct"]) + [
                "recovered full",
                "automatic patch",
            ]
            page.click("#release")
            wait(lambda: not desktop.open)
            return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--public",
        action="store_true",
        help="Use configured public TURN instead of a temporary loopback relay",
    )
    parser.add_argument(
        "--blocked",
        action="store_true",
        help="Remove direct candidates from the initial test exchange",
    )
    parser.add_argument(
        "--reject-udp",
        action="store_true",
        help="Simulate a failed UDP reservation in the disposable test server",
    )
    args = parser.parse_args()
    if args.reject_udp and not args.public:
        parser.error("--reject-udp needs public relay alternatives")
    with nullcontext() if args.public else local_turn() as endpoint:
        print(
            json.dumps(
                run(endpoint, args.blocked, args.reject_udp),
                ensure_ascii=False,
                indent=2,
            )
        )
