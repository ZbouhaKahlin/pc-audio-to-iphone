"""
measure_ear.py — how long the PC's sound really takes to reach your ear.

Everything else here measures up to the phone. This goes all the way, Bluetooth
included: it plays short chirps on the PC and listens for them with the PC's
microphone.

    1. Start server.py, open the page on the iPhone, tap START.
    2. Hold one AirPod against the PC's microphone.
    3. python measure_ear.py            (about 20 seconds)

    python measure_ear.py --game        # does iOS' Game Mode make it faster (2 minutes)
    python measure_ear.py --compare     # which Bluetooth mode is fastest (80 seconds)
    python measure_ear.py --list-mics   # names of the microphones
    python measure_ear.py --mic 1       # use another one than Windows' default

The time starts when the program hands a chirp to Windows, as a game would, and
ends when the microphone hears it. The recording stays in memory and is thrown
away. Nothing is saved or sent.
"""

import argparse
import array
import ctypes as C
import json
import math
import random
import ssl
import statistics
import threading
import time
import urllib.error
import urllib.request
from operator import mul
from pathlib import Path

import wasapi_loopback as wasapi
import windows_queue
from wasapi_loopback import _PTR, _U32, _method, _release

CHIRPS = 20
PAUSE_S = (0.75, 0.95)          # random, so that nothing regular can line up with it
LONGEST_S = 0.6                 # later than this is not looked for
SPEAKERS_UNTIL_S = 0.05         # sooner than this is the PC's own speakers
ECHO_S = 0.025                  # an echo comes this soon after something louder
RATE = wasapi.RATE // 3         # for the comparison: plenty for 1.5 to 6 kHz
# The ways a page can ask iOS for sound, see BLUETOOTH MODES in index.html. There and
# back again, so that a delay that slowly drifts by itself favours none of them.
MODES = {
    "playback": "full sound (as always)",
    "play-and-record": "call mode",
    "ambient": "full sound, other iOS path",
}
ROUNDS = [*MODES, *reversed(MODES)]
ROUND_CHIRPS = 10
GAME_CHIRPS = 6
GAME_ROUNDS = 14                # how long to wait for Game Mode, about 90 seconds
GAME_SURE_MS = 15               # this much faster, three rounds in a row, is no accident
_RECORDING = 1
_RAW = 1                        # AUDCLNT_STREAMOPTIONS_RAW


def chirp(rate: int, level: float = 1.0) -> list[float]:
    """10 ms from 1.5 to 6 kHz: easy to find again, even in a noisy room."""
    count = rate // 100
    return [
        level * math.sin(math.pi * i / count) ** 2
        * math.sin(2 * math.pi * (1500 * i / rate + 2250 * (i / rate) ** 2 * 100))
        for i in range(count)
    ]


def play(times: list[float], level: float = 0.25, count: int = CHIRPS) -> None:
    """Plays the chirps on the default output. Adds the moment of each to `times`."""
    wasapi._init_com()
    wasapi._avrt.AvSetMmThreadCharacteristicsW("Pro Audio", C.byref(_U32()))
    pcm = array.array("h", (
        round(v * 32767) for v in chirp(wasapi.RATE, level) for _ in range(wasapi.CHANNELS)
    )).tobytes()
    device = wasapi._open_device(None)
    client = wasapi._open_client(device, wasapi._EVENT_CALLBACK, 0)
    event = wasapi._kernel32.CreateEventW(None, 0, 0, None)
    render, size = _PTR(), _U32()
    try:
        _method(client, 13, _PTR)(event)
        _method(client, 14, _PTR, _PTR)(wasapi._IID_RENDER, C.byref(render))
        _method(client, 4, _PTR)(C.byref(size))
        padding = _method(client, 6, _PTR)
        get = _method(render, 3, _U32, _PTR)
        put = _method(render, 4, _U32, _U32)
        started, due, left = False, time.perf_counter() + 1, b""
        while len(times) < count or time.perf_counter() < due:
            used, buffer = _U32(), _PTR()
            padding(C.byref(used))
            free = size.value - used.value
            if free:
                get(free, C.byref(buffer))
                now = time.perf_counter()
                C.memset(buffer, 0, free * wasapi.FRAME_BYTES)
                if now >= due and len(times) < count:
                    left = pcm
                    times.append(now)
                    due = now + random.uniform(*PAUSE_S)
                # Often less fits than one chirp: Windows takes 3 ms at a time.
                part = left[:free * wasapi.FRAME_BYTES]
                left = left[len(part):]
                C.memmove(buffer, part, len(part))
                put(free, 0)
            if not started:
                _method(client, 10)()
                started = True
            wasapi._kernel32.WaitForSingleObject(event, 100)
        _method(client, 11)()
    finally:
        _release(render, client, device)
        wasapi._kernel32.CloseHandle(event)


def _open_mic(device) -> _PTR:
    """A recording stream, without Windows' echo and noise removal if possible:
    a late copy of the PC's own sound is exactly what those would take away."""
    client = _PTR()
    _method(device, 3, _PTR, _U32, _PTR, _PTR)(
        wasapi._IID_AUDIO_CLIENT3, 23, None, C.byref(client)
    )
    try:
        try:
            # AudioClientProperties: size, offload, category, options
            _method(client, 16, _PTR)((C.c_uint32 * 4)(16, 0, 0, _RAW))
        except OSError:
            pass  # this driver has no such mode
        _method(client, 3, _U32, _U32, C.c_int64, C.c_int64, _PTR, _PTR)(
            0, wasapi._EVENT_CALLBACK | wasapi._CONVERT, 0, 0, wasapi._FORMAT, None
        )
    except OSError:
        _release(client)
        raise
    return client


class Recording:
    """Everything a stream hears from now on, in memory, with its own clock."""

    def __init__(self, client):
        self.packets: list[tuple[float, bytes]] = []   # (time of the first sample, s16 stereo)
        self._client, self._stop = client, threading.Event()
        self._event = wasapi._kernel32.CreateEventW(None, 0, 0, None)
        self._capture = _PTR()
        _method(client, 13, _PTR)(self._event)
        _method(client, 14, _PTR, _PTR)(wasapi._IID_CAPTURE, C.byref(self._capture))
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        _method(self._client, 10)()
        self._thread.start()

    def _run(self) -> None:
        wasapi._init_com()
        get = _method(self._capture, 3, _PTR, _PTR, _PTR, _PTR, _PTR)
        put_back = _method(self._capture, 4, _U32)
        data, frames, flags, heard = _PTR(), _U32(), _U32(), C.c_uint64()
        while not self._stop.is_set():
            wasapi._kernel32.WaitForSingleObject(self._event, 100)
            while get(C.byref(data), C.byref(frames), C.byref(flags), None, C.byref(heard)) == 0:
                size = frames.value * wasapi.FRAME_BYTES
                silent = flags.value & wasapi._SILENT
                pcm = bytes(size) if silent else C.string_at(data, size)
                put_back(frames)
                if not pcm:
                    break
                self.packets.append((heard.value / 1e7, pcm))

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(2)
        try:
            _method(self._client, 11)()
        except OSError:
            pass
        _release(self._capture, self._client)
        wasapi._kernel32.CloseHandle(self._event)

    def after(self, moment: float, seconds: float) -> list[float]:
        """The sound from `moment` on, one channel at the lower rate."""
        out = [0.0] * round(seconds * RATE)
        for at, pcm in self.packets:
            offset = (at - moment) * RATE
            if not -len(pcm) < offset < len(out):
                continue
            samples = array.array("h", pcm)
            step = wasapi.RATE // RATE * wasapi.CHANNELS
            for i in range(len(samples) // step):
                place = round(offset) + i
                if 0 <= place < len(out):
                    out[place] = sum(samples[i * step:(i + 1) * step]) / step
        return out


def find(sound: list[float], start: float, end: float) -> float | None:
    """How many seconds into `sound` the chirp is, or None when nothing between
    `start` and `end` stands out."""
    wanted = chirp(RATE)
    before = min(round(start * RATE), round(ECHO_S * RATE))
    first = round(start * RATE) - before
    last = min(round(end * RATE), len(sound) - len(wanted))
    match = [abs(sum(map(mul, wanted, sound[i:i + len(wanted)]))) for i in range(first, last)]
    best = max(match[before:])
    place = match.index(best, before)
    # Ordinary noise stays below 5 times its own average.
    if best == 0 or best < 8 * statistics.fmean(match):
        return None
    # An echo of the PC's speakers follows something louder. The AirPod does not.
    if before and 1.5 * max(match[place - before:place - RATE // 500]) > best:
        return None
    return (first + place) / RATE


def agree(delays: list[float | None], asked: int) -> list[float]:
    """The delays that lie close together, if at least half of all chirps do.
    A noise in the room is found at a different place each time."""
    found = sorted(d for d in delays if d is not None)
    if not found:
        return []
    middle = statistics.median(found)
    close = [d for d in found if abs(d - middle) < 0.02]
    return close if len(close) >= asked / 2 else []


def measure(
    open_client, level: float = 0.25, count: int = CHIRPS
) -> tuple[list[float], list[float]]:
    """(delays up to the AirPod, delays up to the PC's own speakers), in seconds."""
    client = open_client()
    recording = Recording(client)
    times: list[float] = []
    try:
        recording.start()
        play(times, level, count)
    finally:
        recording.close()
    heard = [recording.after(t, LONGEST_S + 0.02) for t in times]
    ear = [find(sound, SPEAKERS_UNTIL_S, LONGEST_S) for sound in heard]
    speakers = [find(sound, 0, SPEAKERS_UNTIL_S) for sound in heard]
    return agree(ear, len(times)), agree(speakers, len(times))


def describe(delays: list[float], asked: int = CHIRPS) -> str:
    ms = [d * 1000 for d in delays]
    low, _, high = statistics.quantiles(ms, n=4)
    return (f"{statistics.median(ms):.0f} ms (middle half {low:.0f} to {high:.0f}, "
            f"{len(ms)} of {asked} chirps)")


def switch_phone(port: int, mode: str) -> dict:
    """Puts the listening phone in this mode, and returns what iOS made of it."""
    key = Path(__file__).with_name(".link-key")
    address = f"://127.0.0.1:{port}/audio-session"
    if key.exists():
        address += "?key=" + key.read_text().strip()
    body = json.dumps({"type": mode}).encode()
    for scheme in ("https", "http"):
        try:
            with urllib.request.urlopen(
                scheme + address, body, timeout=10, context=ssl._create_unverified_context()
            ) as answer:
                return json.load(answer)
        except urllib.error.HTTPError as error:
            raise SystemExit(f"The server says: {error.read().decode()}") from None
        except OSError:
            continue
    raise SystemExit(f"Cannot reach server.py on port {port}. Start it, open the page on the "
                     "phone and tap START first.")


def compare(open_client, switch, level: float = 0.25) -> dict[str, list[list[float]]]:
    """Per mode, the delays up to the AirPod of each of its rounds."""
    found: dict[str, list[list[float]]] = {mode: [] for mode in MODES}
    try:
        for number, mode in enumerate(ROUNDS, 1):
            phone = switch(mode)
            if phone["audioSession"] != mode:
                raise SystemExit("This phone's browser cannot switch. It takes an iPhone or iPad "
                                 "with iOS 16.4 or later.")
            ear, _speakers = measure(open_client, level, ROUND_CHIRPS)
            found[mode].append(ear)
            heard = describe(ear, ROUND_CHIRPS) if ear else "not heard"
            print(f"  {number} of {len(ROUNDS)}  {MODES[mode]:27} {heard}; "
                  f"iOS itself says {phone['reportedMs']:.0f} ms"
                  + (f", {phone['stuckMs']:.0f} ms stuck in Safari" if phone["stuckMs"] >= 10 else ""),
                  flush=True)
    finally:
        try:
            switch("own")
        except SystemExit:  # whatever went wrong before this is what matters
            print("The phone could not be set back. Load its page again.")
    return found


def verdict(found: dict[str, list[list[float]]]) -> str:
    """What the comparison means, in one or two sentences."""
    middle = {
        mode: [statistics.median(ear) * 1000 for ear in rounds if ear]
        for mode, rounds in found.items()
    }
    if len(middle["playback"]) < 2:
        return ("The AirPod was not heard well enough to compare. Hold it closer to the "
                "microphone, turn the phone up, and try again.")
    usual = statistics.fmean(middle["playback"])
    # Two rounds of the same mode differ by this much without any reason.
    noise = max(3.0, *(max(ms) - min(ms) for ms in middle.values() if ms))
    lines = []
    for mode in list(MODES)[1:]:
        if len(middle[mode]) < 2:
            lines.append(f"{MODES[mode]}: not heard in every round, so no result."
                         + (" Is the phone set to silent?" if mode == "ambient" else ""))
            continue
        gain = usual - statistics.fmean(middle[mode])
        size = f"{abs(gain):.0f} ms {'faster' if gain > 0 else 'slower'} than full sound"
        lines.append(f"{MODES[mode]}: " + (
            size if abs(gain) > noise else f"no clear difference (rounds vary by {noise:.0f} ms)") + ".")
    return "\n".join(lines)


def game(open_client, report, level: float = 0.25) -> tuple[list[float], list[float | None]]:
    """The delay in ms of each round before and after a game is opened on the phone,
    None for a round that was not heard. Without what is stuck in Safari: that comes and
    goes by itself, and would look like the game's doing."""
    def one_round() -> float | None:
        ear, _speakers = measure(open_client, level, GAME_CHIRPS)
        stuck = 0.0
        try:
            phone = report()
            says = f"iOS itself says {phone['reportedMs']:.0f} ms"
            if phone["stuckMs"] >= 10:
                stuck = phone["stuckMs"]
                says += f"; {stuck:.0f} ms more were stuck in Safari"
        except SystemExit:
            says = "the page does not answer"
        ms = statistics.median(ear) * 1000 - stuck if ear else None
        print(f"   {'not heard' if ms is None else f'{ms:.0f} ms'}; {says}", flush=True)
        return ms

    print("1. Leave the page open in front of you.", flush=True)
    before = [ms for ms in (one_round(), one_round(), one_round()) if ms is not None]
    after: list[float | None] = []
    if len(before) < 2:
        return before, after
    print("2. Now open a game on the phone and leave it in front. The free app PPSSPP does, its\n"
          "   menu is enough. Keep the AirPod where it is.", flush=True)
    while len(after) < GAME_ROUNDS:
        after.append(one_round())
        last = [ms for ms in after[-3:] if ms is not None and min(before) - ms > GAME_SURE_MS]
        if len(last) == 3 and max(last) - min(last) < GAME_SURE_MS:
            break
    return before, after


def game_verdict(before: list[float], after: list[float | None]) -> str:
    if len(before) < 2:
        return ("The AirPod was not heard. Is the page playing? Hold the AirPod closer to the "
                "microphone, turn the phone up, and try again.")
    last = [ms for ms in after[-3:] if ms is not None]
    if not last:
        return ("Nothing was heard at the end. Most likely the game stopped the page's sound: take "
                "one that lets your own music play on, such as PPSSPP.")
    if len(last) < 3 or max(last) - min(last) >= GAME_SURE_MS:
        return "The last three rounds do not agree, so there is no result. Try again."
    usual, now = statistics.median(before), statistics.median(last)
    gain = usual - now
    if min(before) - max(last) > GAME_SURE_MS:
        return (f"Game Mode works for this: {now:.0f} ms instead of {usual:.0f} ms, so {gain:.0f} ms "
                "faster. Keep the game open in front while you listen.")
    return (f"No clear gain: {now:.0f} ms with the game, {usual:.0f} ms without. Was Game Mode on? "
            "With the game open, swipe down from the top right corner, tap Game Overlay, then "
            "Controls.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure the delay from the PC to your ear.")
    parser.add_argument("--list-mics", action="store_true", help="show the microphones and exit")
    parser.add_argument("--mic", type=int, help="number from --list-mics (default: Windows' own)")
    parser.add_argument("--compare", action="store_true",
                        help="switch the iPhone between its Bluetooth modes and compare them")
    parser.add_argument("--game", action="store_true",
                        help="measure before and after you open a game on the iPhone (Game Mode)")
    parser.add_argument("--port", type=int, default=8080,
                        help="of server.py, for --game and --compare")
    args = parser.parse_args()

    mics = wasapi.list_devices(_RECORDING)
    if args.list_mics:
        for number, (_, name) in enumerate(mics):
            print(f"  [{number}] {name}")
        return
    if args.mic is not None and not 0 <= args.mic < len(mics):
        parser.error("no microphone with that number, see --list-mics")
    try:
        mic = wasapi._open_device(None if args.mic is None else mics[args.mic][0], _RECORDING)
    except OSError:
        raise SystemExit("No microphone found. Plug one in and try again.") from None
    print(f"Listening with {wasapi._device_name(mic)}.")
    if windows_queue._is_playing(wasapi.describe_device()[0]):
        print("Something else is playing on this PC. Pause it, or it may drown the chirps.")
    if wasapi.hears_before_volume():
        print("Turn the PC's volume down to 0, so that only the AirPod is heard.")
    if args.game:
        print("Hold one AirPod against it and keep still. This takes up to 2 minutes.", flush=True)
        switch_phone(args.port, "report")  # says so now if no phone is listening
        try:
            result = game(lambda: _open_mic(mic), lambda: switch_phone(args.port, "report"))
        finally:
            _release(mic)
        print(game_verdict(*result))
        return
    if args.compare:
        print("Hold one AirPod against it and keep still for 80 seconds...", flush=True)
        try:
            found = compare(lambda: _open_mic(mic), lambda mode: switch_phone(args.port, mode))
        finally:
            _release(mic)
        print(verdict(found))
        return
    print("Hold one AirPod against it and keep still for 20 seconds...", flush=True)
    try:
        ear, speakers = measure(lambda: _open_mic(mic))
    finally:
        _release(mic)
    if speakers:
        print(f"PC to its own speakers: {describe(speakers)}")
    if ear:
        print(f"PC to your ear:         {describe(ear)}")
    else:
        print("The AirPod was not heard. Is the page playing? Hold the AirPod closer, turn the "
              "phone up, or try another microphone with --mic.")


if __name__ == "__main__":
    main()
