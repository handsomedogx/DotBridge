"""Run python -m tools.turn.smoke before timing a local relay experiment."""

import asyncio

from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCIceTransportPolicy,
    RTCPeerConnection,
    RTCSessionDescription,
)
from playwright.async_api import async_playwright

from tools.turn import local_turn


async def run(url, username, credential):
    config = RTCConfiguration(
        iceServers=[RTCIceServer(url, username, credential)],
        iceTransportPolicy=RTCIceTransportPolicy.RELAY,
    )
    peer = RTCPeerConnection(config)

    @peer.on("datachannel")
    def echo(channel):
        @channel.on("message")
        def reflect(payload):
            channel.send(payload)

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="msedge", headless=True)
        try:
            page = await browser.new_page()
            offer = await page.evaluate(
                """async server => {
                    window.pc = new RTCPeerConnection({
                        iceServers: [server], iceTransportPolicy: 'relay'
                    });
                    const gathered = new Promise(resolve => {
                        pc.onicecandidate = e => { if (!e.candidate) resolve(); };
                    });
                    const dc = pc.createDataChannel('loopback');
                    dc.binaryType = 'arraybuffer';
                    window.roundtrip = new Promise(resolve => {
                        dc.onopen = () => dc.send(new Uint8Array([6, 0, 42]));
                        dc.onmessage = e => resolve(Array.from(new Uint8Array(e.data)));
                    });
                    await pc.setLocalDescription(await pc.createOffer());
                    await gathered;
                    return pc.localDescription.toJSON();
                }""",
                {"urls": url, "username": username, "credential": credential},
            )
            if " typ relay " not in offer["sdp"]:
                raise RuntimeError("Edge could not allocate a TURN relay")
            await peer.setRemoteDescription(RTCSessionDescription(**offer))
            await peer.setLocalDescription(await peer.createAnswer())
            if " typ relay " not in peer.localDescription.sdp:
                raise RuntimeError("aiortc could not allocate a TURN relay")
            result = await page.evaluate(
                """async answer => {
                    await pc.setRemoteDescription(answer);
                    const data = await roundtrip, stats = await pc.getStats();
                    const transport = [...stats.values()].find(s => s.selectedCandidatePairId);
                    const pair = stats.get(transport.selectedCandidatePairId);
                    return [data, stats.get(pair.localCandidateId).candidateType,
                            stats.get(pair.remoteCandidateId).candidateType];
                }""",
                {"type": "answer", "sdp": peer.localDescription.sdp},
            )
            if result != [[6, 0, 42], "relay", "relay"]:
                raise RuntimeError(
                    "DataChannel echo or selected ICE pair was incorrect"
                )
            print("Edge -> TURN -> TURN -> aiortc: binary echo OK (relay/relay)")
        finally:
            await peer.close()
            await browser.close()


if __name__ == "__main__":
    with local_turn() as params:
        asyncio.run(asyncio.wait_for(run(*params), 20))
