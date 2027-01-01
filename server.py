"""
server.py — stream a Windows PC's system audio to an iPhone over WiFi.

    WASAPI loopback (wasapi_loopback.py) -> small PCM packets -> phone browser

aiohttp serves the page, the PCM packets over an unreliable RTCDataChannel
(POST /pcm-offer) or a WebSocket (GET /pcm), and an Opus/WebRTC fallback
(POST /offer). It makes its own certificate and serves HTTPS, because
AudioWorklet and Screen Wake Lock require a secure context on the phone. Over
plain HTTP only the WebRTC fallback works, with more delay.

Usage:
    python server.py                 # capture the default output, and follow it
    python server.py --list-devices  # show the output devices
    python server.py --device 1      # always capture this one
    python server.py --port 9000     # serve on port 9000 (default 8080)
    python server.py --normal-engine # if the PC's own sound crackles while streaming
    python server.py --private       # only who has the link of this PC can listen
    python server.py --autostart on  # start together with Windows from now on, or: off
"""

import argparse
import asyncio
import contextvars
import fractions
import hmac
import ipaddress
import json
import logging
import re
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import aioice.ice
import ifaddr
from aiohttp import WSCloseCode, WSMsgType, web
from aiortc import (
    MediaStreamTrack,
    RTCConfiguration,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from av import AudioFrame

import autostart
import firewall
import qr
from wasapi_loopback import (
    CHANNELS, FRAME_BYTES, RATE, LoopbackStream, describe_device, hears_before_volume, list_devices,
)
from windows_queue import set_queue

ROOT = Path(__file__).parent
KEY_FILE = ROOT / ".link-key"
KEY_COOKIE = "airpods-bridge-key"  # cookies are shared by all ports of this PC
DEFAULT_PORT = 8080
NOBODY_CAME_S = 60  # then say what usually keeps a phone away
NOT_READY_S = 180  # right after signing in, network and sound may take this long

# One wire packet: a 20-byte header, then interleaved s16le samples.
#   float64  position of its first new sample in the stream, counted in frames
#   float64  when that sample was captured, in ms of this PC's clock (pc_clock_ms)
#   uint32   how many frames of the packet before are repeated ahead of the new ones
# A packet is what Windows hands over at once (2.7 ms on a typical driver), cut to
# at most 5 ms. That is 980 bytes, which fits one WiFi packet: a 20 ms chunk in
# four pieces was lost whole with any one of them.
MAX_PACKET_FRAMES = RATE * 5 // 1000
BYTES_PER_MS = RATE * FRAME_BYTES // 1000
PACKET_HEADER = struct.Struct("<ddI")
MAX_PACKET_BYTES = 1200  # SCTP cuts anything longer in pieces
PCM_CONFIG = {
    "type": "config",
    "format": "s16le",
    "sampleRate": RATE,
    "channels": CHANNELS,
    "headerBytes": PACKET_HEADER.size,
}

# The WebRTC fallback works in 20 ms frames: aiortc's Opus packet time.
CHUNK_MS = 20
CHUNK_S = CHUNK_MS / 1000
CHUNK_FRAMES = RATE * CHUNK_MS // 1000

log = logging.getLogger("airpods-bridge")


def pc_clock_ms() -> float:
    return time.perf_counter() * 1000


# --------------------------------------------------------------------------- #
# Audio capture
# --------------------------------------------------------------------------- #
class LoopbackCapture:
    """Cuts the captured audio into wire packets and hands each one to every
    subscriber, on the event loop, the moment it exists.

    There is deliberately no queue here. The player on the phone knows the
    network's jitter and decides what is too late; a queue on this side could
    only add delay, or throw away sound the phone still had time to play.

    Nothing is captured while nobody listens, so an idle server uses no CPU
    and does not keep the PC awake.
    """

    def __init__(
        self, loop: asyncio.AbstractEventLoop, device_id: str | None = None, fast: bool = True
    ):
        self._loop = loop
        self._device_id = device_id
        self._fast = fast
        self._subscribers: set[Callable[[bytes], None]] = set()
        self._stream: LoopbackStream | None = None
        self._frame = 0

    def _on_packet(self, pcm: bytes, arrived: float, lost: float) -> None:
        """Runs on the capture thread."""
        frames = len(pcm) // FRAME_BYTES
        started = arrived - frames / RATE
        # Sound that never came (device switch, held-up thread) still took time.
        # Skipping its positions keeps the stream equal to real time.
        self._frame += round(lost * RATE)

        packets = []
        for offset in range(0, frames, MAX_PACKET_FRAMES):
            header = PACKET_HEADER.pack(self._frame + offset, (started + offset / RATE) * 1000, 0)
            packets.append(
                header + pcm[offset * FRAME_BYTES:(offset + MAX_PACKET_FRAMES) * FRAME_BYTES]
            )
        self._frame += frames
        try:
            self._loop.call_soon_threadsafe(self._deliver, packets)
        except RuntimeError:
            pass  # the event loop closed while we were shutting down

    def _deliver(self, packets: list[bytes]) -> None:
        for subscriber in tuple(self._subscribers):
            for packet in packets:
                subscriber(packet)

    def subscribe(self, subscriber: Callable[[bytes], None]) -> None:
        self._subscribers.add(subscriber)
        if self._stream is None:
            self._stream = LoopbackStream(self._on_packet, self._device_id, self._fast)

    def unsubscribe(self, subscriber: Callable[[bytes], None]) -> None:
        self._subscribers.discard(subscriber)
        if not self._subscribers:
            self.stop()

    def stop(self) -> None:
        stream, self._stream = self._stream, None
        if stream:
            stream.close()


class LoopbackAudioTrack(MediaStreamTrack):
    """aiortc audio source that yields the captured system audio as PCM
    AudioFrames; aiortc's sender encodes them to Opus."""

    kind = "audio"

    # Scheduling constants for recv() below, in units of one chunk (20 ms):
    # grace: how long past a frame's due time we keep waiting for REAL audio
    # before emitting silence instead. Must comfortably exceed asyncio timer
    # jitter (~1 ms once fine timers are enabled) so a merely-late capture
    # chunk is never displaced by silence mid-music — displacement is audible
    # as stutter. The resulting offset is constant, so it adds NO latency.
    GRACE_CHUNKS = 2
    # re-anchor: if we fall further than this behind schedule (event-loop
    # stall), slide the whole schedule forward instead of machine-gunning
    # catch-up frames. Must exceed grace, or steady silence re-anchors forever.
    REANCHOR_CHUNKS = 3

    def __init__(self, capture: LoopbackCapture):
        super().__init__()
        self._capture = capture
        # Depth 1, replacing a chunk nobody took yet: audio never piles up here.
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=1)
        self._partial = bytearray()
        self._silence = bytes(CHUNK_FRAMES * FRAME_BYTES)
        self._pts = 0
        self._start: float | None = None  # wall-clock instant where pts == 0
        capture.subscribe(self._on_packet)

    def _on_packet(self, packet: bytes) -> None:
        self._partial += packet[PACKET_HEADER.size:]
        if len(self._partial) < len(self._silence):
            return
        chunk = bytes(self._partial[:len(self._silence)])
        del self._partial[:len(self._silence)]
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(chunk)

    async def recv(self) -> AudioFrame:
        """One 20 ms frame per call, on a hybrid schedule.

        LATENCY + STABILITY CORE — two invariants, both mandatory:

        1. The RTP timeline is GAPLESS: pts advances by exactly one chunk per
           frame, every frame. Timeline gaps force the receiver to conceal
           missing audio, which is audible as stutter.
        2. The media clock runs at wall-clock RATE even when the PC is silent.
           WASAPI loopback delivers NOTHING while nothing is rendering; if
           frames were only emitted when data arrived, the RTP clock would
           stall during every quiet moment, and Safari would read the stall
           as network jitter and permanently inflate its playout buffer
           (observed: ~1 s of extra delay that never drained).

        While audio flows, capture chunks are forwarded the moment they
        arrive (event-driven — no pacing delay added). When capture starves,
        silence frames are emitted on the absolute 20 ms schedule, keeping a
        steady ~50 packets/s. Only the RATE matters to the receiver; the
        schedule's absolute offset is irrelevant, which is why falling badly
        behind is handled by sliding the schedule, never by catching up.
        """
        if self.readyState != "live":
            raise MediaStreamError

        now = time.monotonic()
        due = now if self._start is None else self._start + self._pts / RATE
        if self._start is None or now - due > self.REANCHOR_CHUNKS * CHUNK_S:
            self._start = now - self._pts / RATE
            due = now

        try:
            timeout = max(0.0, due + self.GRACE_CHUNKS * CHUNK_S - now)
            pcm = await asyncio.wait_for(self._queue.get(), timeout)
        except asyncio.TimeoutError:
            pcm = self._silence  # genuinely nothing rendering: silence, on schedule

        frame = AudioFrame(format="s16", layout="stereo", samples=CHUNK_FRAMES)
        frame.planes[0].update(pcm)
        frame.sample_rate = RATE
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, RATE)
        self._pts += CHUNK_FRAMES
        return frame

    def stop(self) -> None:
        self._capture.unsubscribe(self._on_packet)
        super().stop()


# --------------------------------------------------------------------------- #
# HTTP: static page + signaling
# --------------------------------------------------------------------------- #
def _static(name: str) -> web.FileResponse:
    # no-cache = "ask me first": a phone must never run last month's player.
    return web.FileResponse(ROOT / name, headers={"Cache-Control": "no-cache"})


async def index(request: web.Request) -> web.FileResponse:
    response = _static("index.html")
    if key := request.app["key"]:
        # From here on the phone brings the key along by itself, with every request.
        response.set_cookie(KEY_COOKIE, key, max_age=400 * 86400, httponly=True,
                            samesite="Lax", secure=request.secure)
    return response


async def pcm_player_worklet(request: web.Request) -> web.FileResponse:
    return _static("pcm-player-worklet.js")


def _is_home_name(host: str) -> bool:
    """An address, or a name that only a home network can have given."""
    try:
        return bool(ipaddress.ip_address(host))
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".home", ".home.arpa", ".internal"))


@web.middleware
async def guard(request: web.Request, handler) -> web.StreamResponse:
    """Only our own page may connect. A phone that has accepted our certificate would
    otherwise let any website it visits listen to this PC."""
    if request.remote not in request.app["own_addresses"]:
        request.app["visited"].set()
    origin = request.headers.get("Origin")
    foreign = origin and urlsplit(origin).netloc != request.host
    # A website can also point its own name at this PC. With HTTPS our certificate
    # does not fit that name, so this matters for --http only.
    if foreign or not (request.secure or _is_home_name(request.url.host or "")):
        raise web.HTTPForbidden(text="Only this PC's own page can connect.")
    key = request.app["key"]
    given = request.query.get("key") or request.cookies.get(KEY_COOKIE, "")
    if key and not hmac.compare_digest(given.encode(), key.encode()):
        raise web.HTTPForbidden(
            text="<!doctype html><meta name=viewport content='width=device-width'>"
                 "<body style='background:#000;color:#fff;font:18px system-ui;padding:2em'>"
                 "This PC only lets in who has its link. Scan the code in its window.",
            content_type="text/html")
    return await handler(request)


def _answer(app: web.Application, text: str) -> str | None:
    """What to send back for a client's message: our clock for a ping, so that it can
    work out the real delay. Its other message is the result of /audio-session."""
    try:
        message = json.loads(text)
        if "audioSession" in message:
            if app["session_report"] and not app["session_report"].done():
                app["session_report"].set_result(message)
            return None
        sent_at = message["ping"]
    except (ValueError, KeyError, TypeError):
        return None
    return json.dumps({"pong": sent_at, "now": pc_clock_ms()})


async def audio_session(request: web.Request) -> web.Response:
    """For measure_ear.py: switch how the phone sends sound to the AirPods, and say
    what the phone made of it. See BLUETOOTH MODES in index.html."""
    app = request.app
    if request.remote not in app["own_addresses"]:
        raise web.HTTPForbidden(text="Only from this PC.")
    wanted = str((await request.json())["type"])
    if len(app["pages"]) != 1:
        raise web.HTTPConflict(text=(
            f"{len(app['pages'])} phones are listening, it must be one. A phone that lost its "
            "connection still counts for about 40 seconds."))
    if app["session_report"]:
        raise web.HTTPConflict(text="Another measurement is running.")
    app["session_report"] = asyncio.get_running_loop().create_future()
    try:
        next(iter(app["pages"]))(json.dumps({"audioSession": wanted}))
        return web.json_response(await asyncio.wait_for(app["session_report"], 8))
    except asyncio.TimeoutError:
        raise web.HTTPGatewayTimeout(text="The phone did not answer.")
    finally:
        app["session_report"] = None


async def pcm(request: web.Request) -> web.WebSocketResponse:
    """The packets over a WebSocket, for browsers without a data channel.

    TCP delivers everything in order, so waiting data must stay small or it all
    arrives late: at most 40 ms here and small socket buffers below."""
    capture: LoopbackCapture = request.app["capture"]
    ws = web.WebSocketResponse(compress=False, writer_limit=1024)
    await ws.prepare(request)
    request.transport.set_write_buffer_limits(high=4096)
    raw_socket = request.transport.get_extra_info("socket")
    if raw_socket is not None:
        raw_socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16384)

    waiting: deque[bytes] = deque()
    orders: deque[str] = deque()
    wake = asyncio.Event()

    def tell(text: str) -> None:
        orders.append(text)
        wake.set()

    def on_packet(packet: bytes) -> None:
        waiting.append(packet)
        while len(waiting) * len(packet) > 40 * BYTES_PER_MS:
            waiting.popleft()
        wake.set()

    async def send_audio() -> None:
        while True:
            await wake.wait()
            wake.clear()
            while orders:
                await ws.send_str(orders.popleft())
            while waiting:
                await ws.send_bytes(waiting.popleft())

    request.app["websockets"].add(ws)
    log.info("New WebSocket client (%d active)", len(request.app["websockets"]))
    sender = None
    try:
        await ws.send_json(PCM_CONFIG)
        capture.subscribe(on_packet)
        request.app["pages"].add(tell)
        sender = asyncio.create_task(send_audio())
        async for message in ws:
            if message.type == WSMsgType.TEXT and (answer := _answer(request.app, message.data)):
                await ws.send_str(answer)
    except (ConnectionError, RuntimeError):
        log.debug("WebSocket client disconnected during send", exc_info=True)
    finally:
        capture.unsubscribe(on_packet)
        request.app["pages"].discard(tell)
        request.app["websockets"].discard(ws)
        if sender:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        if not ws.closed:
            await ws.close()
        log.info("WebSocket client closed (%d active)", len(request.app["websockets"]))
    return ws


# --------------------------------------------------------------------------- #
# WebRTC: data channel PCM and the Opus fallback
# --------------------------------------------------------------------------- #
# Which address this PC should be reached at, per connection being set up.
_ice_address: contextvars.ContextVar[str | None] = contextvars.ContextVar("ice", default=None)
_all_ice_addresses = aioice.ice.get_host_addresses


def _ice_addresses(use_ipv4: bool, use_ipv6: bool) -> list[str]:
    address = _ice_address.get()
    return [address] if address else _all_ice_addresses(use_ipv4, use_ipv6)


aioice.ice.get_host_addresses = _ice_addresses


async def _read_offer(request: web.Request) -> RTCSessionDescription:
    """The client's offer, narrowed to the network path already known to work:
    the one this very request came in on. Otherwise VPN and virtual adapters are
    tried too, and each hidden ".local" phone address costs a lookup of up to 1 s."""
    params = await request.json()
    sdp = params["sdp"]
    local = request.transport.get_extra_info("sockname")
    if local and request.remote and "." in local[0] and not local[0].startswith("127."):
        _ice_address.set(local[0])
        sdp = re.sub(r"[0-9a-fA-F-]{36}\.local", request.remote, sdp)
    return RTCSessionDescription(sdp=sdp, type=params["type"])


def _new_peer(app: web.Application) -> RTCPeerConnection:
    # No STUN server: aiortc's default would ask Google for our public address.
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    app["pcs"].add(pc)
    return pc


# aiortc's congestion window starts at 3600 bytes and stays near 4800, so audio
# waits for acknowledgements as soon as the round trip exceeds 25 ms, and falls
# to one packet per round trip after an outage. Our stream is a constant
# 3.2 Mbit/s on a private LAN: there is nothing to back off from. aiortc drops
# unacknowledged packets after about 1 s (400 KB), so this is never reached.
SCTP_WINDOW_BYTES = 512 * 1024
# Only an unreachable phone fills this. More would arrive too late to play.
MAX_BUFFERED_BYTES = 120 * BYTES_PER_MS  # 60 ms, everything being sent twice


def _hold_window_open(pc: RTCPeerConnection) -> None:
    # Private field of the pinned aiortc 1.14.0; losses and timeouts shrink it.
    if pc.sctp._cwnd < SCTP_WINDOW_BYTES:
        pc.sctp._cwnd = SCTP_WINDOW_BYTES


def _track_pcm_task(
    app: web.Application, task: asyncio.Task, description: str
) -> None:
    """Keep PCM lifecycle tasks visible to shutdown and consume failures."""
    app["pcm_data_tasks"].add(task)

    def task_done(done_task: asyncio.Task) -> None:
        app["pcm_data_tasks"].discard(done_task)
        if done_task.cancelled():
            return
        error = done_task.exception()
        if error is not None:
            log.error(
                "%s failed",
                description,
                exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(task_done)


async def _close_pcm_peer_after_remote_grace(
    app: web.Application, pc: RTCPeerConnection
) -> None:
    """Close a peer left open after its remote data channel disappears.

    Closing both aiortc peers in the same data-channel ``close`` callback can
    deadlock UDP transport teardown. Give the initiating peer time to finish
    first, then close our side only if it did not transition to closed itself.
    """
    # aiortc may take several seconds to drain SCTP/DTLS and close every UDP
    # candidate on Windows.  Starting our own close inside that window races
    # its transport shutdown, so keep the grace comfortably above it.
    await asyncio.sleep(10.0)
    try:
        if pc.connectionState != "closed":
            await pc.close()
    finally:
        app["pcs"].discard(pc)


async def _stream_pcm_data_channel(app: web.Application, pc: RTCPeerConnection, channel) -> None:
    """Send every packet straight into the data channel until it closes."""
    capture: LoopbackCapture = app["capture"]
    closed = asyncio.Event()
    sent = dropped = 0
    before = (0.0, b"")  # where the last packet ended, and its samples

    def on_packet(packet: bytes) -> None:
        nonlocal sent, dropped, before
        # Nothing is ever sent again here, so each packet brings the one before it
        # along: a lost packet is made good 2.7 ms later, without any waiting.
        position, captured, _repeated = PACKET_HEADER.unpack_from(packet)
        samples = packet[PACKET_HEADER.size:]
        end, earlier = before
        before = (position + len(samples) // FRAME_BYTES, samples)
        if end == position and len(packet) + len(earlier) <= MAX_PACKET_BYTES:
            packet = PACKET_HEADER.pack(position, captured, len(earlier) // FRAME_BYTES) + earlier + samples
        if channel.readyState != "open":
            return
        if channel.bufferedAmount > MAX_BUFFERED_BYTES:
            dropped += 1
            return
        _hold_window_open(pc)
        channel.send(packet)
        sent += 1

    @channel.on("message")
    def on_message(message) -> None:
        if isinstance(message, str) and (answer := _answer(app, message)):
            tell(answer)

    def tell(text: str) -> None:
        if channel.readyState == "open":
            channel.send(text)

    @channel.on("close")
    def on_close() -> None:
        closed.set()

    remote_closed = False
    try:
        # aiortc announces a remote channel only once it is open.
        if channel.readyState == "open":
            log.info("Data channel open")
            capture.subscribe(on_packet)
            app["pages"].add(tell)
            await closed.wait()
            remote_closed = True
    finally:
        capture.unsubscribe(on_packet)
        app["pages"].discard(tell)
        if remote_closed:
            cleanup = asyncio.create_task(_close_pcm_peer_after_remote_grace(app, pc))
            _track_pcm_task(app, cleanup, "Delayed PCM peer cleanup")
        else:
            if pc.connectionState != "closed":
                await pc.close()
            app["pcs"].discard(pc)
        log.info("Data channel closed (%d packets sent, %d dropped)", sent, dropped)


async def pcm_offer(request: web.Request) -> web.Response:
    """Answer an offer for a data channel named ``pcm`` that is unordered and
    never retransmits, so a lost packet cannot hold back newer sound."""
    remote_offer = await _read_offer(request)
    pc = _new_peer(request.app)
    log.info("New data channel client (%d active)", len(request.app["pcs"]))

    @pc.on("datachannel")
    def on_datachannel(channel) -> None:
        if (
            channel.label != "pcm"
            or channel.ordered
            or channel.maxRetransmits != 0
            or channel.maxPacketLifeTime is not None
        ):
            log.warning("Rejecting data channel %r: it must be unordered with "
                        "maxRetransmits 0", channel.label)

            async def close_invalid_peer() -> None:
                await pc.close()
                request.app["pcs"].discard(pc)

            _track_pcm_task(request.app, asyncio.create_task(close_invalid_peer()),
                            "Invalid PCM peer cleanup")
            return
        _track_pcm_task(
            request.app,
            asyncio.create_task(_stream_pcm_data_channel(request.app, pc, channel)),
            "PCM data channel task",
        )

    @pc.on("connectionstatechange")
    async def on_state_change() -> None:
        log.info("Data channel client: %s", pc.connectionState)
        if pc.connectionState == "failed":
            await pc.close()
        if pc.connectionState == "closed":
            request.app["pcs"].discard(pc)

    try:
        await pc.setRemoteDescription(remote_offer)
        await pc.setLocalDescription(await pc.createAnswer())
        return web.json_response(
            {
                "sdp": pc.localDescription.sdp,
                "type": pc.localDescription.type,
                "config": PCM_CONFIG,
            }
        )
    except Exception:
        log.exception("Failed to negotiate the data channel")
        await pc.close()
        request.app["pcs"].discard(pc)
        raise


async def offer(request: web.Request) -> web.Response:
    """Standard aiortc offer/answer exchange: the phone POSTs its SDP offer
    (candidates included, no trickle) and gets the complete answer back."""
    remote_offer = await _read_offer(request)
    pc = _new_peer(request.app)
    track = LoopbackAudioTrack(request.app["capture"])
    pc.addTrack(track)
    log.info("New peer (%d active)", len(request.app["pcs"]))

    @pc.on("connectionstatechange")
    async def on_state_change() -> None:
        log.info("Peer connection state: %s", pc.connectionState)
        if pc.connectionState in ("failed", "closed"):
            track.stop()
            await pc.close()
            request.app["pcs"].discard(pc)

    try:
        await pc.setRemoteDescription(remote_offer)
        await pc.setLocalDescription(await pc.createAnswer())
        return web.json_response(
            {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}
        )
    except Exception:
        log.exception("Failed to negotiate WebRTC audio peer")
        track.stop()
        await asyncio.gather(pc.close(), return_exceptions=True)
        request.app["pcs"].discard(pc)
        raise


def tune_windows_scheduling() -> None:
    """Three nudges that keep the 20 ms audio schedule honest:

    - timeBeginPeriod(1): Windows' default ~15.6 ms timer granularity is
      coarser than the scheduler's grace window (sleep overshoot would turn
      silence handling into stutter); this gives ~1 ms timers. Per-process
      since Win10 2004 — the same call OBS and Chrome make.
    - HIGH_PRIORITY_CLASS: keeps the event loop responsive while a game or
      video encoder is loading the CPU — exactly when this program is used."""
    try:
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        # Without these types the handle loses its upper half and the call fails.
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        if not kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x80):  # HIGH_PRIORITY_CLASS
            log.warning("Could not raise the process priority (error %d)", ctypes.get_last_error())
        # A busy Python thread may hold up the capture thread this long. The
        # default of 5 ms made captured audio up to 15 ms late.
        sys.setswitchinterval(0.0005)
    except Exception:  # non-Windows or restricted environment
        log.warning("Could not tune OS scheduling; audio pacing may be coarser.")


def get_lan_ip() -> str:
    """Find the LAN-facing IP without sending any traffic (UDP connect only
    selects the outbound interface, no packet leaves the machine)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return socket.gethostbyname(socket.gethostname())
    finally:
        probe.close()


# Adapters a phone on the WiFi can never reach this PC through.
VIRTUAL_ADAPTERS = ("vpn", "nord", "wireguard", "wintun", "tap-", "tailscale", "zerotier",
                    "hyper-v", "virtualbox", "vmware", "loopback", "bluetooth")


def get_all_ipv4() -> list[str]:
    """This PC's IPv4 addresses, the one the phone most likely needs first. A
    connected VPN takes over the default route, so real adapters go before it."""
    default = get_lan_ip()
    return [ip for _virtual, _other, ip in ranked_ipv4(default)] or [default]


def ranked_ipv4(default: str) -> list[tuple[bool, bool, str]]:
    """(belongs to a virtual adapter, is not the default, address), best first."""
    ranked = []
    for adapter in ifaddr.get_adapters():
        virtual = any(word in adapter.nice_name.lower() for word in VIRTUAL_ADAPTERS)
        for ip in adapter.ips:
            if isinstance(ip.ip, str) and not ip.ip.startswith(("127.", "169.254.")):
                ranked.append((virtual, ip.ip != default, ip.ip))
    return sorted(ranked)


def ensure_self_signed_cert() -> tuple[Path, Path] | None:
    """HTTPS gives the phone page the secure context required by AudioWorklet
    and Screen Wake Lock. We self-sign a long-lived cert once and cache it next
    to server.py; the phone shows a one-time "not trusted" warning the user taps
    through. Returns None if signing is impossible; plain-HTTP phone clients
    then use the WebRTC fallback and cannot hold a screen wake lock."""
    cert_path = ROOT / ".mic-cert.pem"
    key_path = ROOT / ".mic-key.pem"
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path
    try:
        import datetime

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        log.warning("cryptography unavailable; cannot self-sign a cert. Phone clients "
                    "will use WebRTC fallback and cannot hold a screen wake lock.")
        return None

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "airpods-bridge")])
    sans: list[x509.GeneralName] = [x509.DNSName("localhost")]
    for ip in [*get_all_ipv4(), "127.0.0.1"]:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    log.info("Generated self-signed cert (%s).", cert_path.name)
    return cert_path, key_path


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #
def make_on_startup(device_id: str | None, fast: bool):
    async def on_startup(app: web.Application) -> None:
        app["capture"] = LoopbackCapture(asyncio.get_running_loop(), device_id, fast)

    return on_startup


async def on_shutdown(app: web.Application) -> None:
    await asyncio.gather(
        *(
            ws.close(code=WSCloseCode.GOING_AWAY, message=b"Server shutdown")
            for ws in tuple(app["websockets"])
        ),
        return_exceptions=True,
    )
    app["websockets"].clear()
    await asyncio.gather(*(pc.close() for pc in app["pcs"]), return_exceptions=True)
    app["pcs"].clear()
    tasks = tuple(app["pcm_data_tasks"])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    app["pcm_data_tasks"].clear()
    if "capture" in app:
        app["capture"].stop()


def link_key() -> str:
    """The secret part of this PC's private link. Kept, so that a saved link stays good."""
    try:
        if key := KEY_FILE.read_text().strip():
            return key
    except OSError:
        pass
    # No letters that look alike: somebody may have to type it.
    key = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(10))
    KEY_FILE.write_text(key)
    return key


def print_banner(device_name: str, port: int, scheme: str, key: str | None, volume_free: bool) -> None:
    primary, *others = get_all_ipv4()
    end = f":{port}" + (f"/?key={key}" if key else "")
    print()
    print("=" * 66)
    print(f"  PC audio  : {device_name}")
    print("-" * 66)
    if sys.stdout.isatty():
        print("  Point your iPhone's camera at this code and tap the link:")
        print()
        print("\n".join("      " + line for line in qr.console(f"{scheme}://{primary}{end}").split("\n")))
        print()
        print("  Or open this address in Safari. Then tap Start:")
    else:
        print("  Open in Safari on your iPhone, then tap Start:")
    print(f"      {scheme}://{primary}{end}")
    if scheme == "https":
        print("      → accept the certificate warning once (self-signed; it lets the")
        print("        page keep your iPhone's screen awake during playback)")
    else:
        print("      Plain HTTP on the phone disables low-latency AudioWorklet PCM")
        print("      and screen wake-lock; playback uses the WebRTC fallback.")
    if others:
        print("  Other network IPs, if that doesn't load:")
        for ip in others:
            print(f"      {scheme}://{ip}{end}")
    print("=" * 66)
    print("  If the Windows Firewall asks, click ALLOW, otherwise the phone cannot")
    print("  reach this PC.")
    if volume_free:
        print("  To silence this PC's own speakers, turn its volume down to 0. The phone still")
        print("  gets the full sound.")
    if key:
        print("  Private: only who has this link can listen.")
    print(flush=True)


async def explain_when_nobody_comes(visited: asyncio.Event, port: int) -> None:
    """Without this, a phone that cannot get through leaves no trace on this side."""
    def show(text: str, first: str = "  ") -> None:
        print(first + text.replace("\n", "\n" + " " * len(first)))

    says = await asyncio.to_thread(firewall.ask, port)
    if says and set(says.values()) <= {"blocked", "all blocked"}:  # then it will not ask either
        show(firewall.advice(says)[1])
        print(flush=True)
    try:
        await asyncio.wait_for(visited.wait(), NOBODY_CAME_S)
        return
    except asyncio.TimeoutError:
        pass
    certain, cause = firewall.advice(await asyncio.to_thread(firewall.ask, port))
    print("  No phone has opened the page yet. If yours cannot load it:")
    show(cause, "   - ")
    if not certain:
        show("Is the phone on the same network as this PC, with its VPN and mobile data off?", "   - ")
        show("Try the other addresses above, if there are any.", "   - ")
        show("Some routers keep WiFi devices apart (\"AP isolation\" or a guest network): turn that\n"
             "off.", "   - ")
    print(flush=True)


async def run_servers(app: web.Application, port: int, device_name: str, force_http: bool = False) -> None:
    """Serve the app on one port, using self-signed HTTPS by default.

    HTTPS provides the secure context that AudioWorklet PCM and Screen Wake
    Lock require on a phone's LAN URL. If certificate creation fails or --http
    is used, playback remains available through WebRTC fallback, which may
    have more receiver buffering; wake lock is also unavailable.
    """
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()  # fires on_startup

    scheme = "http"
    ssl_ctx = None
    cert = None if force_http else ensure_self_signed_cert()
    if cert is not None:
        try:
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_ctx.load_cert_chain(certfile=str(cert[0]), keyfile=str(cert[1]))
            scheme = "https"
        except Exception as exc:  # bad/corrupt cert
            log.warning("Could not load cert (%s); phone clients will use WebRTC fallback "
                        "without screen wake-lock.", exc)
            ssl_ctx = None

    await web.TCPSite(runner, "0.0.0.0", port, ssl_context=ssl_ctx).start()
    print_banner(device_name, port, scheme, app["key"], app["volume_free"])
    hint = asyncio.create_task(explain_when_nobody_comes(app["visited"], port))
    try:
        while True:  # until Ctrl+C, which Windows only notices when we wake up
            await asyncio.sleep(0.5)
    finally:
        hint.cancel()
        await runner.cleanup()  # fires on_shutdown


def print_devices() -> None:
    default = describe_device()[0]
    print("Output devices for --device:")
    for index, (device_id, name) in enumerate(list_devices()):
        print(f"  [{index}] {name}{'   <- current default' if device_id == default else ''}")


def choose_device(index: int | None, device_id: str | None = None) -> tuple[str | None, str]:
    """(device id, name to show). The id is None to follow the default output."""
    try:
        if device_id is not None:
            return next(each for each in list_devices() if each[0] == device_id)
        if index is None:
            return None, f"{describe_device()[1]} (follows your default output)"
        return list_devices()[index]
    except (IndexError, StopIteration):
        raise SystemExit(f"There is no device {device_id if index is None else index}. See --list-devices.")
    except OSError as error:
        raise SystemExit(f"Windows has no usable output device. Enable one first. ({error})")


def check_port(port: int) -> None:
    """Before anything else touches the PC's sound."""
    with socket.socket() as probe:
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            raise SystemExit(
                f"Port {port} is taken. Most likely this program already runs in another window: "
                f"use that one, or close it. To run a second one, add --port {port + 1}.")


def set_autostart(on: bool, arguments: list[str]) -> None:
    if not on:
        print("It no longer starts with Windows. If it is running now, close its window."
              if autostart.turn_off()
              else "It did not start with Windows, so nothing changed.")
        return
    place = autostart.turn_on(
        ROOT / "start.cmd", subprocess.list2cmdline([*arguments, "--after-sign-in"]))
    print("From now on it starts with Windows, in a minimized window in the taskbar.")
    print("Only who has the link in its QR code can listen, because this PC may also join other")
    print("networks. Scan the code once more with each phone.")
    print(f"To undo that: .\\start.cmd --autostart off   (or delete {place})")
    print("Do that before you move or delete this folder.")


def wait_until_ready(device_id: str | None) -> None:
    """Windows starts us before the WiFi is connected and sometimes before the sound is up.
    Without a network we go on after a while, but without the sound device we cannot."""
    until = time.monotonic() + NOT_READY_S

    def missing() -> str | None:
        try:
            if device_id not in (None, *(each for each, _name in list_devices())):
                return "sound device"
            describe_device(device_id)
        except OSError:
            return "sound device"
        # The adapter of a VPN or a virtual machine is there at once, and no help.
        online = any(not virtual for virtual, _other, _ip in ranked_ipv4(""))
        return None if online or time.monotonic() > until else "network"

    said = None
    while what := missing():
        if what != said:
            print(f"Waiting for the {what}...", flush=True)
            said = what
        time.sleep(1)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stream Windows system audio via low-latency PCM with WebRTC fallback."
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to serve on (HTTPS if a cert is available; default {DEFAULT_PORT})")
    parser.add_argument("--device", type=int, default=None,
                        help="output device to capture, see --list-devices (default: follow the default output)")
    parser.add_argument("--list-devices", action="store_true", help="list output devices and exit")
    parser.add_argument("--normal-engine", action="store_true",
                        help="leave Windows' audio engine and its sound queue as they usually are: adds "
                             "10 to 15 ms of delay, for a PC whose own sound crackles")
    parser.add_argument("--http", action="store_true",
                        help="serve plain HTTP instead of HTTPS (on a phone LAN URL this disables "
                             "AudioWorklet PCM and screen wake-lock, so playback uses WebRTC fallback)")
    parser.add_argument("--private", action="store_true",
                        help="let in only who has this PC's link, which then holds a secret key")
    parser.add_argument("--autostart", choices=("on", "off"),
                        help="from now on, start together with Windows, with the other options given "
                             "here and --private (on), or no longer (off)")
    # Only for the shortcut. The numbers of --list-devices change when a device is added.
    parser.add_argument("--after-sign-in", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--device-id", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not 0 < args.port < 65536:
        parser.error("the port must be between 1 and 65535")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")  # a log file may not know every character

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # It reports every address pair it tries, which pushes the QR code out of the window.
    logging.getLogger("aioice").setLevel(logging.WARNING)

    if args.list_devices:
        print_devices()
        return
    if args.autostart:
        rest = ["--private"]
        rest += ["--normal-engine"] if args.normal_engine else []
        rest += ["--http"] if args.http else []
        rest += ["--port", str(args.port)] if args.port != DEFAULT_PORT else []
        if args.device is not None and args.autostart == "on":
            rest += ["--device-id", choose_device(args.device)[0]]
        set_autostart(args.autostart == "on", rest)
        return
    if args.after_sign_in:
        wait_until_ready(args.device_id)

    check_port(args.port)
    device_id, device_name = choose_device(args.device, args.device_id)
    set_queue(device_id, short=not args.normal_engine)
    tune_windows_scheduling()
    app = web.Application(middlewares=[guard])
    app["key"] = link_key() if args.private else None
    app["volume_free"] = hears_before_volume(device_id)
    app["own_addresses"] = {"127.0.0.1", *get_all_ipv4()}
    app["visited"] = asyncio.Event()
    app["pages"] = set()  # how to send text to each page that is listening
    app["session_report"] = None
    app["pcs"] = set()
    app["websockets"] = set()
    app["pcm_data_tasks"] = set()
    app.router.add_get("/", index)
    app.router.add_get("/pcm-player-worklet.js", pcm_player_worklet)
    app.router.add_get("/pcm", pcm)
    app.router.add_post("/pcm-offer", pcm_offer)
    app.router.add_post("/offer", offer)
    app.router.add_post("/audio-session", audio_session)
    app.on_startup.append(make_on_startup(device_id, not args.normal_engine))
    app.on_shutdown.append(on_shutdown)
    # Windows' default loop never reports a UDP socket as closed when a send was
    # under way, so a phone that lost its WiFi would stay "connected" for good.
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(run_servers(app, args.port, device_name, args.http))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
