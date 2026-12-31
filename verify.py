"""Automated transport health checks for server.py (no phone required).

WebRTC audio verification preserves the scheduler's tone and silence
invariants: roughly 50 packets/s, a gapless RTP timeline, and matching
media/wall clocks. Raw PCM verification covers both the preferred unreliable,
unordered RTCDataChannel and the WebSocket fallback. Each check validates the
config and binary framing, then checks that active audio arrives at a steady,
fresh cadence within a bounded observation window.

Usage (with server.py already running):
    python verify.py [--port 8080] [--transport datachannel|pcm-ws|webrtc|all]

The old ``pcm`` and ``both`` selectors remain aliases for the WebSocket PCM
check and the WebSocket PCM + WebRTC checks, respectively.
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
from aiortc import RTCPeerConnection, RTCSessionDescription

PHASE_S = 4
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
            value = int(12000 * math.sin(2 * math.pi * 440 * i / 48000))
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
    pc = RTCPeerConnection()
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


def validate_pcm_config(config: object) -> tuple[int, int, float, int]:
    """Validate a raw PCM transport's config and return its framing values."""
    if not isinstance(config, dict):
        raise ValueError("config is not a JSON object")
    if config.get("type") != "config" or config.get("format") != "s16le":
        raise ValueError("config must declare type=config and format=s16le")

    sample_rate = config.get("sampleRate")
    channels = config.get("channels")
    chunk_ms = config.get("chunkMs")
    if type(sample_rate) is not int or sample_rate <= 0:
        raise ValueError("sampleRate must be a positive integer")
    if type(channels) is not int or channels not in (1, 2):
        raise ValueError("channels must be 1 or 2")
    if (
        isinstance(chunk_ms, bool)
        or not isinstance(chunk_ms, (int, float))
        or not math.isfinite(chunk_ms)
        or chunk_ms <= 0
    ):
        raise ValueError("chunkMs must be a positive finite number")

    frame_bytes_exact = sample_rate * float(chunk_ms) * channels * 2 / 1000
    frame_bytes = round(frame_bytes_exact)
    if not math.isclose(frame_bytes_exact, frame_bytes, abs_tol=1e-9):
        raise ValueError("config describes a non-integral PCM frame size")
    return sample_rate, channels, float(chunk_ms), frame_bytes


def report_pcm(
    name: str,
    arrivals: list[float],
    nonzero_frames: int,
    observation_start: float,
    observation_end: float,
    deadline: float,
    chunk_ms: float,
    protocol_error: str | None,
) -> bool:
    """Report common framing, cadence, and freshness results for raw PCM."""
    duration = min(observation_end, deadline) - observation_start
    expected_rate = 1000 / chunk_ms
    packet_rate = len(arrivals) / duration if duration > 0 else 0
    gaps = []
    if arrivals:
        gaps = [arrivals[0] - observation_start]
        gaps.extend(b - a for a, b in zip(arrivals, arrivals[1:]))
        gaps.append(min(observation_end, deadline) - arrivals[-1])
    max_gap = max(gaps, default=duration)
    stale_limit = max(0.5, chunk_ms / 1000 * 8)

    issues = []
    if protocol_error:
        issues.append(protocol_error)
    if not arrivals:
        issues.append("no active-tone PCM data")
    elif nonzero_frames == 0:
        issues.append("all active-tone PCM frames contain digital silence")
    if packet_rate < expected_rate * 0.7:
        issues.append(
            f"cadence too slow ({packet_rate:.1f} pkt/s; expected about {expected_rate:.1f})"
        )
    if packet_rate > expected_rate * 1.5:
        issues.append(
            f"cadence too fast ({packet_rate:.1f} pkt/s; expected about {expected_rate:.1f})"
        )
    if max_gap > stale_limit + 0.02:
        issues.append(f"stale gap reached {max_gap * 1000:.0f} ms")

    healthy = not issues
    print(
        f"{name}: {len(arrivals)} frames | {packet_rate:5.1f} pkt/s | "
        f"non-silent {nonzero_frames} | max gap {max_gap * 1000:.0f} ms | "
        f"{'OK' if healthy else 'FAIL'}"
    )
    for issue in issues:
        print(f"  - {issue}")
    return healthy


async def verify_datachannel(port: int, tone_path: str) -> bool:
    """Validate the preferred unreliable/unordered DataChannel PCM path."""
    pc = RTCPeerConnection()
    channel = pc.createDataChannel("pcm", ordered=False, maxRetransmits=0)
    messages: asyncio.Queue = asyncio.Queue()
    opened = asyncio.Event()

    @channel.on("open")
    def on_open():
        opened.set()

    @channel.on("message")
    def on_message(message):
        messages.put_nowait(message)

    start_tone(tone_path)
    try:
        if (
            channel.label != "pcm"
            or channel.ordered
            or channel.maxRetransmits != 0
            or channel.maxPacketLifeTime is not None
        ):
            raise ValueError(
                "local channel must use label=pcm, ordered=false, maxRetransmits=0"
            )

        await pc.setLocalDescription(await pc.createOffer())
        timeout = aiohttp.ClientTimeout(total=CONNECT_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            answer = await post_offer(
                session,
                port,
                {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type},
                endpoint="/pcm-offer",
            )
        if not isinstance(answer, dict):
            raise ValueError("/pcm-offer answer is not a JSON object")
        config = answer.get("config")
        sample_rate, channels, chunk_ms, expected_bytes = validate_pcm_config(config)
        print(
            f"DC CONFIG      : {sample_rate} Hz | {channels} ch | "
            f"{chunk_ms:g} ms | {expected_bytes} bytes -- OK"
        )
        try:
            remote_description = RTCSessionDescription(
                sdp=answer["sdp"], type=answer["type"]
            )
        except (KeyError, TypeError) as err:
            raise ValueError(f"invalid /pcm-offer session description: {err}") from err
        await pc.setRemoteDescription(remote_description)
        await asyncio.wait_for(opened.wait(), timeout=20)

        # These are the negotiated channel's exposed W3C properties. A reliable
        # or ordered channel can accumulate old audio instead of dropping it.
        if channel.readyState != "open":
            raise ValueError(f"negotiated channel state is {channel.readyState}, expected open")
        if (
            channel.ordered
            or channel.maxRetransmits != 0
            or channel.maxPacketLifeTime is not None
        ):
            raise ValueError(
                "negotiated channel is not unordered with maxRetransmits=0"
            )
        print(
            "DC CHANNEL     : label pcm | ordered false | maxRetransmits 0 -- OK"
        )

        observation_start = time.monotonic()
        deadline = observation_start + PHASE_S
        stale_limit = max(0.5, chunk_ms / 1000 * 8)
        arrivals = []
        nonzero_frames = 0
        protocol_error = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                message = await asyncio.wait_for(
                    messages.get(), timeout=min(remaining, stale_limit)
                )
            except asyncio.TimeoutError:
                if deadline - time.monotonic() > 0.01:
                    protocol_error = (
                        f"no fresh PCM frame for {stale_limit * 1000:.0f} ms"
                    )
                break
            if not isinstance(message, bytes):
                protocol_error = (
                    f"unexpected {type(message).__name__} DataChannel message; "
                    "expected binary PCM only"
                )
                break
            if len(message) != expected_bytes:
                protocol_error = (
                    f"wrong binary frame size: {len(message)} bytes, "
                    f"expected {expected_bytes}"
                )
                break
            arrivals.append(time.monotonic())
            if any(message):
                nonzero_frames += 1

        return report_pcm(
            "DC PCM TONE    ",
            arrivals,
            nonzero_frames,
            observation_start,
            time.monotonic(),
            deadline,
            chunk_ms,
            protocol_error,
        )
    finally:
        stop_tone()
        try:
            await asyncio.wait_for(pc.close(), timeout=CONNECT_TIMEOUT_S)
        except asyncio.TimeoutError:
            # Some aiortc/SCTP versions can wait indefinitely when both peers
            # close the association at the same instant. Verification must
            # still terminate after the media result is known.
            print("DC CLEANUP     : peer close timed out -- WARN")


async def verify_pcm(port: int, tone_path: str) -> bool:
    """Validate PCM framing and live cadence without waiting indefinitely."""
    timeout = aiohttp.ClientTimeout(total=None, connect=CONNECT_TIMEOUT_S)
    start_tone(tone_path)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            ws = await connect_pcm(session, port)
            async with ws:
                first = await asyncio.wait_for(ws.receive(), timeout=CONNECT_TIMEOUT_S)
                if first.type != aiohttp.WSMsgType.TEXT:
                    raise ValueError(f"first /pcm message is {first.type.name}, expected TEXT config")
                try:
                    config = json.loads(first.data)
                except (TypeError, json.JSONDecodeError) as err:
                    raise ValueError(f"config is not valid JSON: {err}") from err
                sample_rate, channels, chunk_ms, expected_bytes = validate_pcm_config(config)
                print(
                    f"PCM CONFIG     : {sample_rate} Hz | {channels} ch | "
                    f"{chunk_ms:g} ms | {expected_bytes} bytes -- OK"
                )

                observation_start = time.monotonic()
                deadline = observation_start + PHASE_S
                stale_limit = max(0.5, chunk_ms / 1000 * 8)
                arrivals = []
                nonzero_frames = 0
                protocol_error = None

                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        message = await asyncio.wait_for(
                            ws.receive(), timeout=min(remaining, stale_limit)
                        )
                    except asyncio.TimeoutError:
                        if deadline - time.monotonic() > 0.01:
                            protocol_error = f"no fresh PCM frame for {stale_limit * 1000:.0f} ms"
                        break
                    if message.type != aiohttp.WSMsgType.BINARY:
                        protocol_error = f"unexpected {message.type.name} message after config"
                        break
                    if len(message.data) != expected_bytes:
                        protocol_error = (
                            f"wrong binary frame size: {len(message.data)} bytes, "
                            f"expected {expected_bytes}"
                        )
                        break
                    arrivals.append(time.monotonic())
                    if any(message.data):
                        nonzero_frames += 1

                return report_pcm(
                    "WS PCM TONE    ",
                    arrivals,
                    nonzero_frames,
                    observation_start,
                    time.monotonic(),
                    deadline,
                    chunk_ms,
                    protocol_error,
                )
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
