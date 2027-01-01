"""
Checks the phone's page in a real browser against the real server, with made-up
sound: no phone, no sound card, and nothing to hear.

    pip install playwright        # once; it uses the Edge that Windows already has
    python verify_page.py              # everything, or name some of the groups in main()

What only Safari does (its hidden delay, Bluetooth) still needs an iPhone.
"""

import ctypes
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

LOST = "Connection lost"
PLAYING = "Playing. Keep this page open."


# --------------------------------------------------------------------------- #
# The real server, with a sound that needs no sound card
# --------------------------------------------------------------------------- #
class MadeUpSound:
    """Stands in for LoopbackStream: an unhearable square wave, 128 frames at a time."""

    def __init__(self, on_packet, _device_id=None, _fast=True):
        self._stop = threading.Event()
        threading.Thread(target=self._run, args=(on_packet,), daemon=True).start()

    def _run(self, on_packet) -> None:
        pcm = (b"\x01\x00" * 128 + b"\xff\xff" * 128)
        due = time.perf_counter()
        while not self._stop.is_set():
            due += 128 / 48000
            time.sleep(max(0.0, due - time.perf_counter()))
            on_packet(pcm, time.perf_counter(), 0.0)

    def close(self) -> None:
        self._stop.set()


def serve(arguments: list[str]) -> None:
    import server

    server.LoopbackStream = MadeUpSound
    server.set_queue = lambda *_args, **_kwargs: None
    server.choose_device = lambda _index: (None, "made-up sound")
    server.firewall.ask = lambda *_args: None
    server.hears_before_volume = lambda _id: False
    sys.argv = ["server.py", *arguments]
    server.main()


class Server:
    def __init__(self, port: int, *more: str):
        self._command = [sys.executable, __file__, "--serve", "--port", str(port), *more]
        self.port = port
        self.start()

    def start(self) -> None:
        self._process = subprocess.Popen(self._command, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, text=True, errors="replace")
        self.output = []
        up = threading.Event()

        def read(process) -> None:
            for line in process.stdout:
                self.output.append(line)
                if "Firewall asks" in line:
                    up.set()
            up.set()

        threading.Thread(target=read, args=(self._process,), daemon=True).start()
        if not up.wait(20) or self._process.poll() is not None:
            raise RuntimeError("the server did not start:\n" + "".join(self.output))

    def stop(self) -> None:
        """Gone without a goodbye, as when the PC loses its network or its power."""
        self._process.kill()
        self._process.wait(5)

    def freeze(self, on: bool) -> None:
        ntdll = ctypes.WinDLL("ntdll")
        call = ntdll.NtSuspendProcess if on else ntdll.NtResumeProcess
        call(ctypes.c_void_p(int(self._process._handle)))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #
failed = False


def check(name: str, ok: bool, detail: object = "") -> None:
    global failed
    failed |= not ok
    print(f"{'OK  ' if ok else 'FAIL'} {name}{'' if ok else f'   ({detail})'}", flush=True)


class Page:
    def __init__(self, browser, url: str, before: str = ""):
        self._context = browser.new_context(ignore_https_errors=True)
        self.page = self._context.new_page()
        self.page.set_default_timeout(15000)
        self.errors: list[str] = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        # How often each kind of connection was opened.
        self.page.add_init_script("""
            window.opened = [];
            for (const name of ["RTCPeerConnection", "WebSocket"]) {
              const Real = window[name];
              window[name] = class extends Real {
                constructor(...a) { super(...a); window.opened.push(name); }
              };
            }""" + before)
        self.response = self.page.goto(url)

    def status(self) -> str:
        return self.page.inner_text("#status")

    def button(self) -> str:
        return self.page.inner_text("#start")

    def wait(self, condition: str) -> None:
        self.page.wait_for_function(condition)

    def shows(self, label: str) -> bool:
        """Does the big button come to say this?"""
        try:
            self.page.wait_for_function("label => startBtn.textContent === label", arg=label, timeout=4000)
            return True
        except Exception as error:
            if "Timeout" not in type(error).__name__:
                raise
            return False

    def press(self) -> None:
        self.page.click("#start")

    def until(self, text: str, seconds: float = 15) -> bool:
        try:
            self.page.wait_for_function(
                "text => document.getElementById('status').textContent.startsWith(text)",
                arg=text, timeout=seconds * 1000)
            return True
        except Exception as error:
            if "Timeout" not in type(error).__name__:
                raise
            return False

    def stats(self) -> str:
        self.page.wait_for_function("document.getElementById('stats').textContent !== ''")
        return self.page.inner_text("#stats")

    def close(self) -> None:
        self._context.close()


def check_listening(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/")
    page.press()
    check("plays over the data channel", page.until(PLAYING) and page.stats().startswith("UDP"),
          page.status())
    check("the button says STOP", page.button() == "STOP", page.button())

    server.stop()
    check("notices that the PC's program is gone", page.until(LOST, 30), page.status())
    check("can be stopped meanwhile", page.button() == "STOP", page.button())
    server.start()
    check("plays again by itself", page.until(PLAYING), page.status())
    check("and still over the data channel", page.stats().startswith("UDP"), page.stats())
    check("without trying a slower way",
          "WebSocket" not in page.page.evaluate("window.opened"), page.page.evaluate("window.opened"))

    server.freeze(True)
    started = time.monotonic()
    noticed = page.until(LOST, 10)
    check("notices within 7 s that nothing comes any more",
          noticed and time.monotonic() - started < 7, f"{time.monotonic() - started:.1f} s")
    time.sleep(2)
    server.freeze(False)
    check("plays again once the PC is back", page.until(PLAYING), page.status())

    page.press()
    check("STOP stops", page.status().startswith("Stopped") and page.button() == "START", page.status())
    time.sleep(1.5)
    check("and stays stopped", page.status().startswith("Stopped"), page.status())
    page.press()
    check("START plays again after STOP", page.until(PLAYING), page.status())
    check("no script errors", not page.errors, page.errors)
    page.close()


def check_websocket(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/",
                before="delete window.RTCPeerConnection; window.RTCPeerConnection = undefined;")
    page.press()
    check("without WebRTC: plays over the WebSocket",
          page.until(PLAYING) and page.stats().startswith("TCP"), page.status())
    server.stop()
    check("without WebRTC: notices the loss", page.until(LOST), page.status())
    server.start()
    check("without WebRTC: plays again by itself", page.until(PLAYING), page.status())
    page.page.evaluate("output.context.suspend()")
    server.stop()
    server.start()
    page.page.wait_for_function("link && link.ready && !link.played")
    server.freeze(True)
    check("without WebRTC: notices a loss before the first sound too",
          page.until("Paused", 1) and bool(page.page.wait_for_function("lost && !link", timeout=9000)))
    server.freeze(False)
    check("without WebRTC: no script errors", not page.errors, page.errors)
    page.close()


def check_fallback(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/",
                before="delete window.AudioWorkletNode; window.AudioWorkletNode = undefined;")
    playing = "Playing on the slower fallback"
    page.press()
    check("without AudioWorklet: plays over WebRTC audio", page.until(playing), page.status())
    server.stop()
    check("without AudioWorklet: notices the loss", page.until(LOST, 40), page.status())
    server.start()
    check("without AudioWorklet: plays again by itself", page.until(playing, 20), page.status())
    page.press()
    check("without AudioWorklet: STOP stops", page.status().startswith("Stopped"), page.status())
    check("without AudioWorklet: no script errors", not page.errors, page.errors)
    page.close()


# In these three, the page's own variables stand in for what only an iPhone would do:
# pausing the sound for a call, or an output that is stuck.
IPHONE = """Object.defineProperty(navigator, "vendor", { value: "Apple Computer, Inc." });"""
TAP_TWICE = """() => { startBtn.click(); return new Promise((done) =>
    setTimeout(() => { startBtn.click(); done(); }, 200)); }"""


def check_double_taps(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/", before=IPHONE)
    run = page.page.evaluate
    run(TAP_TWICE)
    check("a double tap on START plays", page.until(PLAYING), page.status())
    page.wait("spare")
    run("output.repairRefused = true; output.stuckMs = 100; window.old = output; showOutputState()")
    check("stuck: the button says FIX DELAY", page.shows("FIX DELAY"), page.button())
    run(TAP_TWICE)
    page.page.wait_for_timeout(1500)
    check("a double tap on FIX DELAY repairs, and does not stop",
          run("sessionActive && output !== window.old") and page.until(PLAYING, 3), page.status())
    run("output.context.suspend()")
    check("paused by the phone: the button says RESUME", page.shows("RESUME"), page.button())
    run(TAP_TWICE)
    check("a double tap on RESUME does not stop",
          page.shows("STOP") and page.until(PLAYING, 3), page.status())
    page.page.wait_for_timeout(900)   # a new double tap, not more of the last one
    run(TAP_TWICE)
    check("a double tap on STOP does not start again",
          page.button() == "START" and page.status().startswith("Stopped"), page.status())
    check("double taps: no script errors", not page.errors, page.errors)
    page.close()


def check_paused_while_lost(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/", before=IPHONE)
    run = page.page.evaluate
    page.press()
    page.until(PLAYING)
    run("output.context.suspend()")
    page.shows("RESUME")
    server.stop()
    page.wait("lost && !link")
    check("lost while paused: still says RESUME", page.button() == "RESUME", page.button())
    run("new Promise((done) => { const t = setInterval(() => { if (lost && !link) "
        "{ clearInterval(t); startBtn.click(); done(); } }, 5); })")
    page.page.wait_for_timeout(300)
    check("a tap between two attempts resumes, and does not stop", run("sessionActive"), page.status())
    if not run("sessionActive"):
        return
    run("output.context.suspend()")
    check("paused while lost: RESUME appears", page.shows("RESUME"), page.button())
    run("lost.at -= 6 * 60000; lost.since -= 6 * 60000")
    page.page.wait_for_timeout(2500)
    check("locked for 6 minutes: does not give up", run("sessionActive"), page.status())
    server.start()
    page.wait("link && link.ready")
    check("back while paused: still asks for the tap",
          page.shows("RESUME") and page.status().startswith("Paused"), f"{page.button()}, {page.status()}")
    page.press()
    check("and then plays", page.until(PLAYING), page.status())
    check("paused while lost: no script errors", not page.errors, page.errors)
    page.close()


def check_stuck_while_lost(browser, server: Server) -> None:
    page = Page(browser, f"https://127.0.0.1:{server.port}/", before=IPHONE)
    run = page.page.evaluate
    page.press()
    page.until(PLAYING)
    page.wait("spare")
    # The output reports that it is stuck just before the PC has answered.
    page.page.route("**/pcm-offer", lambda route: (time.sleep(1), route.continue_()))
    run("window.old = output; failLink('test')")
    page.wait("link && !link.configured")
    run("handlePlayerMessage(output, { type: 'output', stallMs: 100, burstMs: 5 })")
    page.until(PLAYING)
    page.page.wait_for_timeout(1500)
    check("a stuck output is replaced during a reconnect too",
          run("output !== window.old && !incoming") and page.until(PLAYING, 3),
          run("({ swapped: output !== window.old, pending: Boolean(incoming) })"))
    # The same with the old output silent, so that the new one is surely the first to play.
    page.wait("spare")
    run("output.node.port.onmessage = null; failLink('test')")
    page.wait("link && !link.configured")
    run("handlePlayerMessage(output, { type: 'output', stallMs: 100, burstMs: 5 })")
    check("and when the new output plays first, the page says so", page.until(PLAYING, 6), page.status())
    run("""spare = null; preparing = true; output.repairRefused = true; output.stuckMs = 100;
           showOutputState(); preparing = false; prepareSpare()""")
    check("FIX DELAY appears as soon as it can work", page.shows("FIX DELAY"), page.button())
    check("stuck while lost: no script errors", not page.errors, page.errors)
    page.close()


def check_modes(browser, server: Server) -> None:
    """The switch measure_ear.py uses, with a stand-in for the part only iOS has."""
    import json
    import ssl
    import urllib.error
    import urllib.request

    def ask(kind: str) -> object:
        request = urllib.request.Request(
            f"https://127.0.0.1:{server.port}/audio-session", json.dumps({"type": kind}).encode())
        try:
            with urllib.request.urlopen(request, context=ssl._create_unverified_context()) as answer:
                return json.load(answer)["audioSession"]
        except urllib.error.HTTPError as error:
            return error.code

    page = Page(browser, f"https://127.0.0.1:{server.port}/", before="""
        Object.defineProperty(navigator, "audioSession", { value: { type: "auto" } });
        Object.defineProperty(navigator, "maxTouchPoints", { value: 5 });""")
    kind = lambda: page.page.evaluate("navigator.audioSession.type")
    check("AirPods get full sound unless asked otherwise", kind() == "playback", kind())
    check("no mode test while nobody listens", ask("playback") == 409)
    page.press()
    page.until(PLAYING)
    answers = [ask("play-and-record"), ask("own")]
    check("the PC can ask without changing anything", ask("report") == kind() == "playback", kind())
    check("the PC can switch the mode and back", answers == ["play-and-record", "playback"], answers)
    gaps = lambda n: page.page.evaluate("""(n) => { handlePlayerMessage(output, { type: "metrics",
        streamId: link.streamId, gaps: n, playingCapturedMs: null, bufferedMs: 9, targetMs: 9 });
        return modeBtn.textContent; }""", n)
    label = [gaps(4), gaps(5)]
    check("the mode button says what it is for when the WiFi is rough",
          label == ["Mode: lowest delay", "Rough WiFi? Tap for fewer gaps"], label)
    page.page.click("#mode")
    label = gaps(9)
    check("and not any more once it was tapped", label == "Mode: fewer gaps", label)
    page.page.click("#bluetooth")
    check("the button switches it too", kind() == "play-and-record", kind())
    page.page.reload()
    check("and it is remembered", kind() == "play-and-record", kind())
    page.close()


def check_access(browser, port: int) -> None:
    server = Server(port, "--private")
    try:
        base = f"https://127.0.0.1:{port}"
        link = next(line.strip() for line in server.output if "?key=" in line)
        page = Page(browser, base + "/")
        check("private: the plain address is refused", page.response.status == 403, page.response.status)
        page.close()
        page = Page(browser, base + "/?key=wrong")
        check("private: a wrong key is refused", page.response.status == 403, page.response.status)
        page.close()
        page = Page(browser, base + "/?key=" + link.split("?key=")[1])
        page.press()
        check("private: the link plays", page.until(PLAYING), page.status())
        again = page.page.goto(base + "/")
        check("private: afterwards the plain address works on that phone", again.status == 200, again.status)
        page.close()
    finally:
        server.stop()


def check_strangers(_browser, server: Server) -> None:
    """Another website, opened on a phone that already trusts our certificate. Asked
    for directly: Edge refuses this by itself, which would hide a mistake here."""
    import http.client
    import ssl

    def status(method: str, path: str, headers: dict, body: str | None = None,
               plain: int = 0) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", plain, timeout=5) if plain else (
            http.client.HTTPSConnection(
                "127.0.0.1", server.port, timeout=5, context=ssl._create_unverified_context()))
        try:
            connection.request(method, path, body, headers)
            return connection.getresponse().status
        finally:
            connection.close()

    own, other = f"https://127.0.0.1:{server.port}", "https://elsewhere.test"
    upgrade = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
               "Sec-WebSocket-Key": "AAAAAAAAAAAAAAAAAAAAAA=="}
    check("our own page may listen", status("GET", "/pcm", {**upgrade, "Origin": own}) == 101)
    for name, origin in (("another website", other), ("a hidden origin", "null")):
        got = status("GET", "/pcm", {**upgrade, "Origin": origin})
        check(f"{name} may not listen", got == 403, got)
        got = status("POST", "/pcm-offer", {"Origin": origin}, "{}")
        check(f"{name} may not connect", got == 403, got)

    # Without HTTPS, a website could give this PC its own name.
    http_server = Server(free_port(), "--http")
    try:
        for host, wanted in (("evil.test", 403), ("127.0.0.1", 101), ("my-pc", 101), ("my-pc.local", 101)):
            name = f"{host}:{http_server.port}"
            got = status("GET", "/pcm", {**upgrade, "Host": name, "Origin": f"http://{name}"},
                         plain=http_server.port)
            check(f"--http: as {host} {'refused' if wanted == 403 else 'accepted'}", got == wanted, got)
    finally:
        http_server.stop()


def main() -> int:
    from playwright.sync_api import sync_playwright

    groups = {
        "listening": check_listening, "websocket": check_websocket, "fallback": check_fallback,
        "taps": check_double_taps, "paused": check_paused_while_lost, "stuck": check_stuck_while_lost,
        "modes": check_modes, "access": check_access, "strangers": check_strangers,
    }
    wanted = sys.argv[1:]
    if not wanted:  # all of them, a few side by side: each has its own server and browser
        with ThreadPoolExecutor(3) as pool:
            runs = list(pool.map(
                lambda name: subprocess.run(
                    [sys.executable, "-X", "utf8", __file__, name], capture_output=True, encoding="utf-8"),
                groups))
        for name, run in zip(groups, runs):
            print(f"{name}\n{run.stdout}{run.stderr}")
        print("FAILED" if any(run.returncode for run in runs) else "EVERYTHING OK")
        return int(any(run.returncode for run in runs))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="msedge", args=["--mute-audio", "--autoplay-policy=document-user-activation-required"])
        for name in wanted:
            port = free_port()
            if name == "access":
                groups[name](browser, port)
                continue
            server = Server(port)
            try:
                groups[name](browser, server)
            except Exception as error:
                check(f"{name}: could finish", False, str(error).splitlines()[0])
            finally:
                server.stop()
        browser.close()
    print("FAILED" if failed else "ALL OK")
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--serve"]:
        serve(sys.argv[2:])
    else:
        raise SystemExit(main())
