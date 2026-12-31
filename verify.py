"""Automated transport health checks for server.py (no phone required).

PCM (data channel and WebSocket): config and packet framing, an unbroken stream
position, a steady cadence, real sound, and the delay from capture to arrival.
WebRTC audio: the scheduler's invariants during tone and silence, that is about
50 packets/s, a gapless RTP timeline, and matching media and wall clocks.

The test tone is almost inaudible (-50 dB). It plays on the default output, so
the server must be capturing that one, unmuted.

Usage (with server.py already running):
    python verify.py [--port 8080] [--transport datachannel|pcm-ws|webrtc|all]
"""

import argparse
import asyncio
import json
import math
import os
import ssl
import struct
import tempfile
import time
import wave
import winsound

import aiohttp
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

PHASE_S = 4
PACKET_HEADER = struct.Struct("<ddI")  # stream position, capture time in ms, repeated frames
MAX_PACKET_BYTES = 1200  # more than this and SCTP cuts it in pieces
MAX_MEDIAN_DELAY_MS = 15  # a Windows packet (2.7 to 10 ms), plus sending it
CONNECT_TIMEOUT_S = 5


def insecure_ssl_context() -> ssl.SSLContext:
    """Return a context suitable only for this localhost self-signed server."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


async def post_offer(
    session: aiohttp.ClientSession, port: int, payload: dict, endpoint: str = "/offer"
) -> dict:
    """Post an offer over self-signed HTTPS, falling back to plain HTTP."""
    insecure = insecure_ssl_context()
    last_err: Exception | None = None
    for scheme in ("https", "http"):
        try:
            async with session.post(
                f"{scheme}://127.0.0.1:{port}{endpoint}",
                json=payload,
                ssl=insecure if scheme == "https" else None,
            ) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ssl.SSLError, RuntimeError) as err:
            last_err = err
    raise RuntimeError(f"could not reach {endpoint} on port {port}: {last_err}")


async def connect_pcm(session: aiohttp.ClientSession, port: int) -> aiohttp.ClientWebSocketResponse:
    """Connect to /pcm over self-signed WSS, falling back to plain WS."""
    insecure = insecure_ssl_context()
    last_err: Exception | None = None
    for scheme in ("wss", "ws"):
        try:
            return await asyncio.wait_for(
                session.ws_connect(
                    f"{scheme}://127.0.0.1:{port}/pcm",
                    ssl=insecure if scheme == "wss" else None,
                ),
                timeout=CONNECT_TIMEOUT_S,
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, ssl.SSLError) as err:
            last_err = err
    raise RuntimeError(f"could not reach /pcm on port {port}: {last_err}")


def make_tone_wav(path: str) -> None:
    """Create 2 s of 440 Hz stereo sine at 48 kHz for looped playback."""
    with wave.open(path, "w") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(48000)
        data = bytearray()
        for i in range(48000 * 2):
            value = int(100 * math.sin(2 * math.pi * 440 * i / 48000))
            data += struct.pack("<hh", value, value)
        wav.writeframes(bytes(data))


def start_tone(path: str) -> None:
    winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_LOOP)


def stop_tone() -> None:
    winsound.PlaySound(None, winsound.SND_PURGE)


def report_webrtc(name: str, rows: list) -> bool:
    if len(rows) < 10:
        print(f"{name}: too few frames ({len(rows)}) -- FAIL")
        return False
    wall = rows[-1][0] - rows[0][0]
    if wall <= 0:
        print(f"{name}: invalid wall-clock span -- FAIL")
        return False
    rate = rows[-1][3]
    media = (rows[-1][1] - rows[0][1]) / rate
    gaps = sum(1 for a, b in zip(rows, rows[1:]) if b[1] - a[1] != a[2])
    inter_arrivals = sorted(b[0] - a[0] for a, b in zip(rows, rows[1:]))
    healthy = gaps == 0 and abs(wall - media) < 0.25 and len(rows) / wall > 45
    print(
        f"{name}: {len(rows)} frames | {len(rows) / wall:5.1f} pkt/s | "
        f"wall {wall:.2f}s vs media {media:.2f}s | pts gaps: {gaps} | "
        f"inter-arrival p95 {inter_arrivals[int(len(inter_arrivals) * 0.95)] * 1000:.0f} ms, "
        f"max {inter_arrivals[-1] * 1000:.0f} ms | {'OK' if healthy else 'FAIL'}"
    )
    return healthy


async def verify_webrtc(port: int, tone_path: str) -> bool:
    """Check both active-tone and scheduled-silence WebRTC invariants."""
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    pc.addTransceiver("audio", direction="recvonly")
    frames = []
    started = asyncio.Event()
    closing = False

    @pc.on("track")
    def on_track(track):
        async def consume():
            started.set()
            while not closing:
                try:
                    frame = await track.recv()
                except Exception:
                    return
                frames.append((time.monotonic(), frame.pts, frame.samples, frame.sample_rate))

        asyncio.ensure_future(consume())

    try:
        await pc.setLocalDescription(await pc.createOffer())
        timeout = aiohttp.ClientTimeout(total=CONNECT_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            answer = await post_offer(
                session,
                port,
                {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type},
            )
        await pc.setRemoteDescription(RTCSessionDescription(**answer))
        await asyncio.wait_for(started.wait(), timeout=20)
        await asyncio.sleep(1)

        start_tone(tone_path)
        tone_start = time.monotonic()
        await asyncio.sleep(PHASE_S)
        split = time.monotonic()
        stop_tone()
        await asyncio.sleep(PHASE_S)
        end = time.monotonic()

        snapshot = list(frames)
        tone_ok = report_webrtc(
            "WEBRTC TONE   ",
            [row for row in snapshot if tone_start + 0.5 <= row[0] < split - 0.1],
        )
        silence_ok = report_webrtc(
            "WEBRTC SILENCE",
            [row for row in snapshot if split + 0.5 <= row[0] < end - 0.1],
        )
        return tone_ok and silence_ok
    finally:
        closing = True
        stop_tone()
        await pc.close()


def validate_pcm_config(config: object) -> tuple[int, int]:
    """(sample rate, bytes per frame) of a raw PCM stream."""
    if not isinstance(config, dict):
        raise ValueError("config is not a JSON object")
    if config.get("type") != "config" or config.get("format") != "s16le":
        raise ValueError("config must declare type=config and format=s16le")
    if config.get("headerBytes") != PACKET_HEADER.size:
        raise ValueError(f"headerBytes must be {PACKET_HEADER.size}")
    rate, channels = config.get("sampleRate"), config.get("channels")
    if type(rate) is not int or rate <= 0 or channels not in (1, 2):
        raise ValueError(f"bad stream shape: {config}")
    return rate, channels * 2


class PcmCheck:
    """Collects PCM packets from either transport and judges them."""

    def __init__(self, config: object):
        self.rate, self.frame_bytes = validate_pcm_config(config)
        self.arrivals: list[float] = []
        self.delays: list[float] = []
        self.packets: list[tuple[float, int]] = []  # stream position, frames
        self.with_sound = 0
        self.repeats = 0
        self.previous: tuple[float, bytes] = (0.0, b"")  # end position, samples
        self.problems: list[str] = []
        self.answered_ping = False

    def add(self, message: object) -> None:
        now = time.perf_counter()
        if isinstance(message, str):
            self.answered_ping |= "pong" in message
            return
        position, captured_ms, repeated = PACKET_HEADER.unpack_from(message)
        new = PACKET_HEADER.size + repeated * self.frame_bytes
        frames, rest = divmod(len(message) - new, self.frame_bytes)
        if frames <= 0 or rest or len(message) > MAX_PACKET_BYTES:
            self.problems.append(f"packet of {len(message)} bytes, {repeated} frames repeated")
            return
        end, samples = self.previous
        if repeated and end == position:
            self.repeats += 1
            if message[PACKET_HEADER.size:new] != samples:
                self.problems.append("a repeated packet differs from the original")
        self.previous = (position + frames, message[new:])
        self.arrivals.append(now)
        self.packets.append((position, frames))
        # Server and verifier share this PC's clock, so this is the true delay.
        self.delays.append(now * 1000 - captured_ms)
        self.with_sound += any(message[new:])

    def report(self, name: str) -> bool:
        problems = self.problems[:3]
        if len(self.arrivals) < 10:
            print(f"{name}: only {len(self.arrivals)} packets -- FAIL")
            return False
        seconds = self.arrivals[-1] - self.arrivals[0]
        cadence = (len(self.arrivals) - 1) / seconds
        ordered = sorted(self.packets)
        received = sum(frames for _position, frames in ordered)
        length = ordered[-1][0] + ordered[-1][1] - ordered[0][0]
        missing = (length - received) / length
        speed = length / self.rate / seconds
        delays = sorted(self.delays)
        median, p99 = delays[len(delays) // 2], delays[int(len(delays) * 0.99)]
        longest = max(b - a for a, b in zip(self.arrivals, self.arrivals[1:])) * 1000
        if abs(speed - 1) > 0.05:
            problems.append(f"the stream runs at {speed:.2f} times real time")
        if abs(missing) > 0.01:
            problems.append(f"{missing:.1%} of the sound is missing")
        if median > MAX_MEDIAN_DELAY_MS:
            problems.append(f"median delay above {MAX_MEDIAN_DELAY_MS} ms")
        if not self.with_sound:
            problems.append("only digital silence arrived")
        if not self.answered_ping:
            problems.append("the server did not answer a ping")
        print(
            f"{name}: {cadence:.0f} packets/s of {received / len(ordered) / self.rate * 1000:.1f} ms | "
            f"{missing:.1%} missing, {self.repeats / len(ordered):.0%} sent twice | "
            f"capture to arrival median {median:.1f} ms, p99 {p99:.1f} ms | "
            f"longest gap {longest:.0f} ms | {'FAIL' if problems else 'OK'}"
        )
        for problem in problems:
            print(f"  - {problem}")
        return not problems


async def verify_datachannel(port: int, tone_path: str) -> bool:
    """The preferred path: an unordered data channel without retransmission."""
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    channel = pc.createDataChannel("pcm", ordered=False, maxRetransmits=0)
    opened = asyncio.Event()

    @channel.on("open")
    def on_open():
        opened.set()

    @channel.on("message")
    def on_message(message):
        check.add(message)

    check: PcmCheck | None = None
    start_tone(tone_path)
    try:
        await pc.setLocalDescription(await pc.createOffer())
        timeout = aiohttp.ClientTimeout(total=CONNECT_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            answer = await post_offer(
                session,
                port,
                {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type},
                endpoint="/pcm-offer",
            )
        check = PcmCheck(answer.get("config"))
        await pc.setRemoteDescription(RTCSessionDescription(answer["sdp"], answer["type"]))
        await asyncio.wait_for(opened.wait(), timeout=20)
        channel.send(json.dumps({"ping": 1}))
        await asyncio.sleep(PHASE_S)
        return check.report("DATA CHANNEL  ")
    finally:
        stop_tone()
        try:
            await asyncio.wait_for(pc.close(), timeout=1)
        except asyncio.TimeoutError:
            print("DATA CHANNEL  : closing timed out -- WARN")


async def verify_pcm(port: int, tone_path: str) -> bool:
    """The WebSocket fallback."""
    timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S)
    start_tone(tone_path)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with await connect_pcm(session, port) as ws:
                first = await asyncio.wait_for(ws.receive(), timeout=CONNECT_TIMEOUT_S)
                if first.type != aiohttp.WSMsgType.TEXT:
                    raise ValueError(f"first message is {first.type.name}, expected the config")
                check = PcmCheck(json.loads(first.data))
                await ws.send_str(json.dumps({"ping": 1}))
                deadline = time.monotonic() + PHASE_S
                while (left := deadline - time.monotonic()) > 0:
                    try:
                        message = await asyncio.wait_for(ws.receive(), timeout=left)
                    except asyncio.TimeoutError:
                        break
                    if message.type not in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.TEXT):
                        raise ValueError(f"unexpected {message.type.name} message")
                    check.add(message.data)
                return check.report("WEBSOCKET     ")
    finally:
        stop_tone()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--transport",
        choices=("datachannel", "dc", "pcm-ws", "pcm", "webrtc", "all", "both"),
        default="all",
        help=(
            "transport checks to run; pcm is an alias for pcm-ws, both keeps "
            "its old pcm-ws+webrtc meaning (default: all)"
        ),
    )
    args = parser.parse_args()

    tone_path = os.path.join(tempfile.gettempdir(), "verify_tone.wav")
    make_tone_wav(tone_path)
    results = []
    try:
        if args.transport in ("datachannel", "dc", "all"):
            try:
                results.append(await verify_datachannel(args.port, tone_path))
            except Exception as err:
                print(f"DATA CHANNEL: {type(err).__name__}: {err} -- FAIL")
                results.append(False)
        if args.transport in ("webrtc", "both", "all"):
            try:
                results.append(await verify_webrtc(args.port, tone_path))
            except Exception as err:
                print(f"WEBRTC: {type(err).__name__}: {err} -- FAIL")
                results.append(False)
        if args.transport in ("pcm-ws", "pcm", "both", "all"):
            try:
                results.append(await verify_pcm(args.port, tone_path))
            except Exception as err:
                print(f"PCM: {type(err).__name__}: {err} -- FAIL")
                results.append(False)
    finally:
        stop_tone()
        try:
            os.remove(tone_path)
        except FileNotFoundError:
            pass

    return 0 if results and all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
