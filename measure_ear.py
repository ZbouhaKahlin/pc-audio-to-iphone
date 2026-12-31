"""
measure_ear.py — how long the PC's sound really takes to reach your ear.

Everything else here measures up to the phone. This goes all the way, Bluetooth
included: it plays short chirps on the PC and listens for them with the PC's
microphone.

    1. Start server.py, open the page on the iPhone, tap START.
    2. Hold one AirPod against the PC's microphone.
    3. python measure_ear.py            (about 20 seconds)

    python measure_ear.py --list-mics   # names of the microphones
    python measure_ear.py --mic 1       # use another one than Windows' default

The time starts when the program hands a chirp to Windows, as a game would, and
ends when the microphone hears it. The recording stays in memory and is thrown
away. Nothing is saved or sent.
"""

import argparse
import array
import ctypes as C
import math
import random
import statistics
import threading
import time
from operator import mul

import wasapi_loopback as wasapi
from wasapi_loopback import _PTR, _U32, _method, _release

CHIRPS = 20
PAUSE_S = (0.75, 0.95)          # random, so that nothing regular can line up with it
LONGEST_S = 0.6                 # later than this is not looked for
SPEAKERS_UNTIL_S = 0.05         # sooner than this is the PC's own speakers
ECHO_S = 0.025                  # an echo comes this soon after something louder
RATE = wasapi.RATE // 3         # for the comparison: plenty for 1.5 to 6 kHz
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


def play(times: list[float], level: float = 0.25) -> None:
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
        while len(times) < CHIRPS or time.perf_counter() < due:
            used, buffer = _U32(), _PTR()
            padding(C.byref(used))
            free = size.value - used.value
            if free:
                get(free, C.byref(buffer))
                now = time.perf_counter()
                C.memset(buffer, 0, free * wasapi.FRAME_BYTES)
                if now >= due and len(times) < CHIRPS:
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


def measure(open_client, level: float = 0.25) -> tuple[list[float], list[float]]:
    """(delays up to the AirPod, delays up to the PC's own speakers), in seconds."""
    client = open_client()
    recording = Recording(client)
    times: list[float] = []
    try:
        recording.start()
        play(times, level)
    finally:
        recording.close()
    heard = [recording.after(t, LONGEST_S + 0.02) for t in times]
    ear = [find(sound, SPEAKERS_UNTIL_S, LONGEST_S) for sound in heard]
    speakers = [find(sound, 0, SPEAKERS_UNTIL_S) for sound in heard]
    return agree(ear, len(times)), agree(speakers, len(times))


def describe(delays: list[float]) -> str:
    ms = [d * 1000 for d in delays]
    low, _, high = statistics.quantiles(ms, n=4)
    return (f"{statistics.median(ms):.0f} ms (middle half {low:.0f} to {high:.0f}, "
            f"{len(ms)} of {CHIRPS} chirps)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure the delay from the PC to your ear.")
    parser.add_argument("--list-mics", action="store_true", help="show the microphones and exit")
    parser.add_argument("--mic", type=int, help="number from --list-mics (default: Windows' own)")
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
