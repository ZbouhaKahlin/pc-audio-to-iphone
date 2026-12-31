"""
server.py — stream a Windows PC's system audio to an iPhone over WiFi.

    WASAPI loopback (pyaudiowpatch) -> LoopbackAudioTrack (aiortc) -> Opus/RTP -> mobile Safari

aiohttp serves index.html, low-latency PCM over an unreliable RTCDataChannel
(POST /pcm-offer), PCM over WebSocket (GET /pcm), and the WebRTC signaling
fallback (POST /offer). The server generates a self-signed certificate and
serves over HTTPS because AudioWorklet and Screen Wake Lock require a secure
context on the phone's LAN URL. If HTTPS is unavailable, playback still works
over WebRTC, but may have more receiver buffering and the screen cannot be kept
awake.

Usage:
    python server.py                 # capture the current default output device
    python server.py --list-devices  # show capturable loopback devices
    python server.py --device 21     # capture a specific loopback device
    python server.py --port 9000     # serve on port 9000 (default 8080)
"""

import argparse
import asyncio
import fractions
import logging
import socket
import ssl
import threading
import time
from pathlib import Path

import pyaudiowpatch as pyaudio
from aiohttp import WSCloseCode, web
from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from av import AudioFrame

ROOT = Path(__file__).parent
DEFAULT_PORT = 8080

# Capture block size. 20 ms matches aiortc's Opus packet time (ptime), which is
# hard-coded to 20 ms in aiortc (aiortc.codecs.opus, 960 samples @ 48 kHz).
CHUNK_MS = 20
CHUNK_S = CHUNK_MS / 1000

log = logging.getLogger("airpods-bridge")


# --------------------------------------------------------------------------- #
# Audio capture
# --------------------------------------------------------------------------- #
def _boost_capture_thread_priority() -> None:
    """THREAD_PRIORITY_TIME_CRITICAL for the capture thread: the 20 ms reads
    must keep their cadence even under heavy CPU load (a game running is the
    typical use case for this program)."""
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), 15)
    except Exception:
        pass


class LoopbackCapture:
    """Captures the PC's rendered output ("what you hear") via WASAPI loopback
    in a background thread and fans the PCM chunks out to per-connection
    asyncio queues.

    LATENCY KNOB (the main one): every subscriber queue has depth 1, and when
    a new chunk arrives while the previous one is still unread, the stale
    chunk is DROPPED instead of queued. Audio can therefore never pile up
    between capture and the Opus encoder — a slow consumer costs a glitch,
    never growing delay.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, device_index: int | None = None):
        self._loop = loop
        self._pa = pyaudio.PyAudio()
        self.device = self._pick_device(device_index)
        self.rate = int(self.device["defaultSampleRate"])
        # Opus is mono/stereo only; take the first 2 channels of >2ch devices.
        self.channels = min(int(self.device["maxInputChannels"]), 2)
        self.samples_per_chunk = self.rate * CHUNK_MS // 1000
        self._subscribers: set[asyncio.Queue] = set()
        self._sub_lock = threading.Lock()
        self._running = False
        self._stream = None
        self._thread: threading.Thread | None = None

    def _pick_device(self, device_index: int | None) -> dict:
        if device_index is not None:
            device = self._pa.get_device_info_by_index(device_index)
            if not device.get("isLoopbackDevice"):
                raise SystemExit(
                    f"Device {device_index} ({device['name']!r}) is not a loopback "
                    f"device. Run with --list-devices to see valid choices."
                )
            return device
        try:
            # Loopback mirror of whatever Windows currently uses as default output.
            return self._pa.get_default_wasapi_loopback()
        except (OSError, LookupError) as exc:
            raise SystemExit(
                "Could not find a default WASAPI loopback device. Make sure a "
                "playback device is enabled in Windows, or pick one explicitly "
                f"with --device (see --list-devices). Original error: {exc}"
            )

    def start(self) -> None:
        self._stream = self._pa.open(
            format=pyaudio.paInt16,  # PortAudio converts the float32 mix to s16 for us
            channels=self.channels,
            rate=self.rate,
            frames_per_buffer=self.samples_per_chunk,
            input=True,
            input_device_index=self.device["index"],
        )
        self._running = True
        self._thread = threading.Thread(target=self._run, name="wasapi-capture", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        """Blocking read loop; runs in its own thread so the event loop never waits on audio I/O."""
        _boost_capture_thread_priority()
        while self._running:
            try:
                chunk = self._stream.read(self.samples_per_chunk, exception_on_overflow=False)
            except OSError as exc:
                # Typically the captured device was removed/changed. Subscribers
                # keep the connection alive with silence; a restart re-binds.
                log.error("Capture stream failed (%s). Restart the server if you "
                          "changed the default output device.", exc)
                break
            with self._sub_lock:
                subscribers = list(self._subscribers)
            for queue in subscribers:
                self._loop.call_soon_threadsafe(self._offer_chunk, queue, chunk)

    @staticmethod
    def _offer_chunk(queue: asyncio.Queue, chunk: bytes) -> None:
        # Depth-1, drop-stale delivery (see class docstring — main latency knob).
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        queue.put_nowait(chunk)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        with self._sub_lock:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        with self._sub_lock:
            self._subscribers.discard(queue)

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=1)
        if self._stream:
            self._stream.stop_stream()
            self._stream.close()
        self._pa.terminate()


class LoopbackAudioTrack(MediaStreamTrack):
    """aiortc audio source that yields the captured system audio as PCM
    AudioFrames; aiortc's sender encodes them to Opus (resampling to 48 kHz
    stereo internally only if the device isn't already 48 kHz stereo — no
    extra buffering is added on our side)."""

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
        self._queue = capture.subscribe()
        self._layout = "stereo" if capture.channels == 2 else "mono"
        self._silence = bytes(capture.samples_per_chunk * capture.channels * 2)
        self._pts = 0
        self._start: float | None = None  # wall-clock instant where pts == 0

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

        n = self._capture.samples_per_chunk
        rate = self._capture.rate

        now = time.monotonic()
        due = now if self._start is None else self._start + self._pts / rate
        if self._start is None or now - due > self.REANCHOR_CHUNKS * CHUNK_S:
            self._start = now - self._pts / rate
            due = now

        try:
            timeout = max(0.0, due + self.GRACE_CHUNKS * CHUNK_S - now)
            pcm = await asyncio.wait_for(self._queue.get(), timeout)
        except asyncio.TimeoutError:
            pcm = self._silence  # genuinely nothing rendering: silence, on schedule

        frame = AudioFrame(format="s16", layout=self._layout, samples=n)
        frame.planes[0].update(pcm)
        frame.sample_rate = rate
        frame.pts = self._pts
        frame.time_base = fractions.Fraction(1, rate)
        self._pts += n
        return frame

    def stop(self) -> None:
        self._capture.unsubscribe(self._queue)
        super().stop()


# --------------------------------------------------------------------------- #
# HTTP: static page + signaling
# --------------------------------------------------------------------------- #
async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(ROOT / "index.html")


async def pcm_player_worklet(request: web.Request) -> web.FileResponse:
    """Serve the AudioWorklet as a module from the app's own origin."""
    return web.FileResponse(ROOT / "pcm-player-worklet.js")


async def _watch_websocket_close(ws: web.WebSocketResponse) -> None:
    """Consume control frames so a quiet capture still notices disconnects."""
    async for _message in ws:
        pass


async def pcm(request: web.Request) -> web.WebSocketResponse:
    """Stream fresh, headerless s16le capture chunks over a bounded WebSocket.

    The capture subscription itself is the only audio queue. It has depth one
    and replaces stale data, so a slow network client can glitch but can never
    build an ever-growing delay.
    """
    capture: LoopbackCapture = request.app["capture"]
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    queue = capture.subscribe()
    request.app["websockets"].add(ws)
    close_watcher = asyncio.create_task(_watch_websocket_close(ws))
    chunk_waiter: asyncio.Task | None = None
    log.info("New PCM client (%d active)", len(request.app["websockets"]))
    try:
        await ws.send_json(
            {
                "type": "config",
                "format": "s16le",
                "sampleRate": capture.rate,
                "channels": capture.channels,
                "chunkMs": CHUNK_MS,
            }
        )

        while not ws.closed:
            chunk_waiter = asyncio.create_task(queue.get())
            try:
                done, _pending = await asyncio.wait(
                    (chunk_waiter, close_watcher),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if not chunk_waiter.done():
                    chunk_waiter.cancel()
                    await asyncio.gather(chunk_waiter, return_exceptions=True)
            if close_watcher in done:
                break

            # Awaiting the send before reading the queue again is deliberate:
            # LoopbackCapture keeps replacing its sole queued chunk while a
            # slow send is in progress, so the next chunk is always fresh.
            await ws.send_bytes(chunk_waiter.result())
    except (ConnectionError, RuntimeError):
        # Normal when a phone disappears or application shutdown closes the
        # socket while a send is in progress.
        log.debug("PCM client disconnected during send", exc_info=True)
    finally:
        capture.unsubscribe(queue)
        request.app["websockets"].discard(ws)
        if not close_watcher.done():
            close_watcher.cancel()
        await asyncio.gather(close_watcher, return_exceptions=True)
        if not ws.closed:
            await ws.close()
        log.info("PCM client closed (%d active)", len(request.app["websockets"]))

    return ws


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


async def _stream_pcm_data_channel(
    app: web.Application,
    pc: RTCPeerConnection,
    channel,
) -> None:
    """Send fresh PCM over a partially reliable RTCDataChannel.

    The capture queue is depth one, and ``bufferedAmount`` is checked before
    every synchronous ``send``.  A congested SCTP association therefore loses
    current audio rather than accumulating audio which would be played late.
    """
    capture: LoopbackCapture = app["capture"]
    queue = capture.subscribe()
    closed = asyncio.Event()
    opened = asyncio.Event()
    chunk_waiter: asyncio.Task | None = None
    close_waiter = asyncio.create_task(closed.wait())
    chunk_bytes = capture.samples_per_chunk * capture.channels * 2
    # Permit at most two capture chunks in aiortc's SCTP send queue. The client
    # has its own bounded playout buffer; adding a larger server queue would
    # only turn Wi-Fi congestion into audible latency.
    max_buffered_bytes = chunk_bytes * 2
    dropped = 0
    sent = 0
    last_drop_log = 0.0
    remote_channel_closed = False

    @channel.on("open")
    def on_open() -> None:
        opened.set()

    @channel.on("close")
    def on_close() -> None:
        closed.set()

    if channel.readyState == "open":
        opened.set()
    elif channel.readyState == "closed":
        closed.set()

    try:
        open_waiter = asyncio.create_task(opened.wait())
        try:
            done, _pending = await asyncio.wait(
                (open_waiter, close_waiter), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            if not open_waiter.done():
                open_waiter.cancel()
                await asyncio.gather(open_waiter, return_exceptions=True)
        if close_waiter in done:
            remote_channel_closed = True
            return
        if channel.readyState != "open":
            return

        log.info(
            "PCM data channel open (%d Hz, %d ch, %d ms; send bound %d bytes)",
            capture.rate,
            capture.channels,
            CHUNK_MS,
            max_buffered_bytes,
        )

        while channel.readyState == "open" and not closed.is_set():
            chunk_waiter = asyncio.create_task(queue.get())
            try:
                done, _pending = await asyncio.wait(
                    (chunk_waiter, close_waiter), return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                if not chunk_waiter.done():
                    chunk_waiter.cancel()
                    await asyncio.gather(chunk_waiter, return_exceptions=True)
            if close_waiter in done:
                remote_channel_closed = True
                break

            chunk = chunk_waiter.result()
            if channel.bufferedAmount + len(chunk) > max_buffered_bytes:
                dropped += 1
                now = time.monotonic()
                if now - last_drop_log >= 1.0:
                    log.warning(
                        "PCM data channel congested: dropping fresh chunks "
                        "(buffered=%d bytes, dropped=%d)",
                        channel.bufferedAmount,
                        dropped,
                    )
                    last_drop_log = now
                continue
            channel.send(chunk)
            sent += 1
    except asyncio.CancelledError:
        raise
    except (ConnectionError, RuntimeError):
        log.debug("PCM data channel disconnected during send", exc_info=True)
    finally:
        capture.unsubscribe(queue)
        if chunk_waiter is not None and not chunk_waiter.done():
            chunk_waiter.cancel()
            await asyncio.gather(chunk_waiter, return_exceptions=True)
        if not close_waiter.done():
            close_waiter.cancel()
        await asyncio.gather(close_waiter, return_exceptions=True)
        if remote_channel_closed:
            cleanup_task = asyncio.create_task(
                _close_pcm_peer_after_remote_grace(app, pc),
                name="pcm-peer-delayed-cleanup",
            )
            _track_pcm_task(app, cleanup_task, "Delayed PCM peer cleanup")
        else:
            if channel.readyState != "closed":
                channel.close()
            if pc.connectionState != "closed":
                await pc.close()
            app["pcs"].discard(pc)
        log.info(
            "PCM data channel closed (sent=%d, congestion-dropped=%d, "
            "remote=%s, %d peers active)",
            sent,
            dropped,
            remote_channel_closed,
            len(app["pcs"]),
        )


async def pcm_offer(request: web.Request) -> web.Response:
    """Answer an offer whose browser-created ``pcm`` data channel is
    unordered and never retransmitted.

    This path carries the same lossless s16le samples as ``GET /pcm`` but uses
    SCTP partial reliability so a lost Wi-Fi packet cannot block newer audio.
    ``POST /offer`` remains the independent Opus/RTP fallback.
    """
    params = await request.json()
    remote_offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

    pc = RTCPeerConnection()
    request.app["pcs"].add(pc)
    log.info("New PCM data peer (%d active)", len(request.app["pcs"]))

    @pc.on("datachannel")
    def on_datachannel(channel) -> None:
        ordered = getattr(channel, "ordered", None)
        max_retransmits = getattr(channel, "maxRetransmits", None)
        max_lifetime = getattr(channel, "maxPacketLifeTime", None)
        if (
            channel.label != "pcm"
            or ordered is not False
            or max_retransmits != 0
            or max_lifetime is not None
        ):
            log.warning(
                "Rejecting invalid PCM data channel: label=%r ordered=%r "
                "maxRetransmits=%r maxPacketLifeTime=%r",
                channel.label,
                ordered,
                max_retransmits,
                max_lifetime,
            )
            channel.close()

            async def close_invalid_peer() -> None:
                try:
                    await pc.close()
                finally:
                    request.app["pcs"].discard(pc)

            _track_pcm_task(
                request.app,
                asyncio.create_task(close_invalid_peer()),
                "Invalid PCM peer cleanup",
            )
            return

        task = asyncio.create_task(
            _stream_pcm_data_channel(request.app, pc, channel),
            name="pcm-data-channel",
        )
        _track_pcm_task(request.app, task, "PCM data channel task")

    @pc.on("connectionstatechange")
    async def on_state_change() -> None:
        log.info("PCM data peer connection state: %s", pc.connectionState)
        if pc.connectionState == "failed":
            await pc.close()
            request.app["pcs"].discard(pc)
        elif pc.connectionState == "closed":
            request.app["pcs"].discard(pc)

    try:
        await pc.setRemoteDescription(remote_offer)
        await pc.setLocalDescription(await pc.createAnswer())
        return web.json_response(
            {
                "sdp": pc.localDescription.sdp,
                "type": pc.localDescription.type,
                "config": {
                    "type": "config",
                    "format": "s16le",
                    "sampleRate": request.app["capture"].rate,
                    "channels": request.app["capture"].channels,
                    "chunkMs": CHUNK_MS,
                },
            }
        )
    except Exception:
        log.exception("Failed to negotiate PCM data peer")
        await pc.close()
        request.app["pcs"].discard(pc)
        raise


async def offer(request: web.Request) -> web.Response:
    """Standard aiortc offer/answer exchange: the phone POSTs its SDP offer
    (candidates included, no trickle) and gets the complete answer back."""
    params = await request.json()
    remote_offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

    pc = RTCPeerConnection()
    request.app["pcs"].add(pc)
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
    """Two OS-level nudges that keep the 20 ms audio schedule honest:

    - timeBeginPeriod(1): Windows' default ~15.6 ms timer granularity is
      coarser than the scheduler's grace window (sleep overshoot would turn
      silence handling into stutter); this gives ~1 ms timers. Per-process
      since Win10 2004 — the same call OBS and Chrome make.
    - HIGH_PRIORITY_CLASS: keeps the event loop responsive while a game or
      video encoder is loading the CPU — exactly when this program is used."""
    try:
        import ctypes

        ctypes.windll.winmm.timeBeginPeriod(1)
        kernel32 = ctypes.windll.kernel32
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00000080)  # HIGH_PRIORITY_CLASS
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


def get_all_ipv4() -> list[str]:
    """All local IPv4 addresses — on multi-adapter machines (VPN, WSL, WiFi)
    the auto-detected primary IP may not be on the phone's network, so the
    banner offers the alternatives too."""
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        ips = {info[4][0] for info in infos}
    except OSError:
        ips = set()
    return sorted(ip for ip in ips if not ip.startswith("127."))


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
        import ipaddress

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
def make_on_startup(device_index: int | None):
    async def on_startup(app: web.Application) -> None:
        loop = asyncio.get_running_loop()
        capture = LoopbackCapture(loop, device_index)
        capture.start()
        app["capture"] = capture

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


def print_banner(app: web.Application, port: int, scheme: str) -> None:
    capture = app["capture"]
    primary = get_lan_ip()
    others = [ip for ip in get_all_ipv4() if ip != primary]
    print()
    print("=" * 66)
    print(f"  PC audio  : [{capture.device['index']}] {capture.device['name']}")
    print(f"              {capture.rate} Hz, {capture.channels} ch, {CHUNK_MS} ms chunks")
    print("-" * 66)
    print("  Open in Safari on your iPhone, then tap Start:")
    print(f"      {scheme}://{primary}:{port}")
    if scheme == "https":
        print("      → accept the certificate warning once (self-signed; it lets the")
        print("        page keep your iPhone's screen awake during playback)")
    else:
        print("      Plain HTTP on the phone disables low-latency AudioWorklet PCM")
        print("      and screen wake-lock; playback uses the WebRTC fallback.")
    if others:
        print("  Other network IPs, if that doesn't load:")
        for ip in others:
            print(f"      {scheme}://{ip}:{port}")
    print("=" * 66)
    print("  If Windows Firewall prompts, ALLOW Python on private networks,")
    print("  otherwise the phone cannot reach this server.")
    print(flush=True)


async def run_servers(app: web.Application, port: int, force_http: bool = False) -> None:
    """Serve the app on one port, using self-signed HTTPS by default.

    HTTPS provides the secure context that AudioWorklet PCM and Screen Wake
    Lock require on a phone's LAN URL. If certificate creation fails or --http
    is used, playback remains available through WebRTC fallback, which may
    have more receiver buffering; wake lock is also unavailable.
    """
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()  # fires on_startup -> creates the capture stream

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
    print_banner(app, port, scheme)
    try:
        await asyncio.Event().wait()  # run forever; Ctrl+C cancels this
    finally:
        await runner.cleanup()  # fires on_shutdown


def list_loopback_devices() -> None:
    pa = pyaudio.PyAudio()
    try:
        default = pa.get_default_wasapi_loopback()
    except (OSError, LookupError):
        default = None
    print("Capturable loopback devices for --device (each mirrors one output):")
    for device in pa.get_loopback_device_info_generator():
        marker = "   <- current default output" if default and device["index"] == default["index"] else ""
        print(
            f"  [{device['index']:3d}] {device['name']}  "
            f"({int(device['defaultSampleRate'])} Hz, {device['maxInputChannels']} ch){marker}"
        )
    pa.terminate()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Stream Windows system audio via low-latency PCM with WebRTC fallback."
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to serve on (HTTPS if a cert is available; default {DEFAULT_PORT})")
    parser.add_argument("--device", type=int, default=None,
                        help="loopback device index to capture (default: mirror of the default output)")
    parser.add_argument("--list-devices", action="store_true", help="list capturable loopback devices and exit")
    parser.add_argument("--http", action="store_true",
                        help="serve plain HTTP instead of HTTPS (on a phone LAN URL this disables "
                             "AudioWorklet PCM and screen wake-lock, so playback uses WebRTC fallback)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")

    if args.list_devices:
        list_loopback_devices()
        return

    tune_windows_scheduling()
    app = web.Application()
    app["pcs"] = set()
    app["websockets"] = set()
    app["pcm_data_tasks"] = set()
    app.router.add_get("/", index)
    app.router.add_get("/pcm-player-worklet.js", pcm_player_worklet)
    app.router.add_get("/pcm", pcm)
    app.router.add_post("/pcm-offer", pcm_offer)
    app.router.add_post("/offer", offer)
    app.on_startup.append(make_on_startup(args.device))
    app.on_shutdown.append(on_shutdown)
    try:
        asyncio.run(run_servers(app, args.port, args.http))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
