"""
wasapi_loopback.py — hear what Windows is playing, with as little delay as it allows.

Talks to WASAPI directly through ctypes (no compiler, no extra package):

- event driven: Windows wakes us the moment a packet is ready, where PortAudio
  polls and needs a full 20 ms block
- asks Windows' audio engine for its shortest period while capturing: a packet
  every 2.7 ms on a typical driver, where the default is 10 ms
- always 48 kHz stereo s16: Windows converts whatever the device really runs at
- follows the default output device when the user switches it
- plays silence into the same device while capturing, because loopback delivers
  nothing at all while no app is playing

COM methods are called by their position in the interface's method table, as
listed in the Windows SDK headers (mmdeviceapi.h, audioclient.h).
"""

import ctypes as C
import logging
import threading
import time
import uuid
from typing import Callable

RATE = 48000
CHANNELS = 2
FRAME_BYTES = CHANNELS * 2

log = logging.getLogger("airpods-bridge")

_PTR, _U32, _I64 = C.c_void_p, C.c_uint32, C.c_int64
_kernel32 = C.WinDLL("kernel32")
_ole32 = C.OleDLL("ole32")
_avrt = C.WinDLL("avrt")
_kernel32.CreateEventW.restype = _PTR
_kernel32.WaitForSingleObject.argtypes = [_PTR, _U32]
_kernel32.CloseHandle.argtypes = [_PTR]
_ole32.CoTaskMemFree.argtypes = [_PTR]
_ole32.CoTaskMemFree.restype = None


def _guid(text: str):
    return (C.c_ubyte * 16)(*uuid.UUID(text).bytes_le)


_CLSID_ENUMERATOR = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_ENUMERATOR = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_AUDIO_CLIENT = _guid("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
_IID_AUDIO_CLIENT3 = _guid("7ED4EE07-8E67-4CD4-8C1A-2B7A5987AD42")
_IID_CAPTURE = _guid("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
_IID_RENDER = _guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2")
_IID_VOLUME = _guid("5CDF2C82-841E-4546-9722-0CF74078229A")
_PKEY_FRIENDLY_NAME = (C.c_ubyte * 20)(
    *uuid.UUID("a45c254e-df1c-4efd-8020-67d146a850e0").bytes_le, 14, 0, 0, 0
)

_LOOPBACK, _EVENT_CALLBACK = 0x00020000, 0x00040000
_CONVERT = 0x80000000 | 0x08000000  # AUTOCONVERTPCM | SRC_DEFAULT_QUALITY
_DISCONTINUITY, _SILENT, _NO_TIMESTAMP = 1, 2, 4  # AUDCLNT_BUFFERFLAGS_*
_BYTES_PER_SECOND = RATE * FRAME_BYTES
_FORMAT = (C.c_uint16 * 9)(  # WAVEFORMATEX
    1, CHANNELS, RATE & 0xFFFF, RATE >> 16,
    _BYTES_PER_SECOND & 0xFFFF, _BYTES_PER_SECOND >> 16, FRAME_BYTES, 16, 0,
)


def _method(obj, index: int, *types, result=C.HRESULT):
    """COM method number `index` of `obj`. A failed HRESULT raises OSError."""
    table = C.cast(obj, C.POINTER(C.POINTER(_PTR)))[0]
    function = C.WINFUNCTYPE(result, _PTR, *types)(table[index])
    return lambda *args: function(obj, *args)


def _release(*objects) -> None:
    for obj in objects:
        if obj:
            _method(obj, 2, result=_U32)()


def _init_com() -> None:
    try:
        _ole32.CoInitializeEx(None, 0)
    except OSError:
        pass  # this thread already uses COM in another mode, which works too


def _enumerator() -> _PTR:
    _init_com()
    enumerator = _PTR()
    _ole32.CoCreateInstance(_CLSID_ENUMERATOR, None, 23, _IID_ENUMERATOR, C.byref(enumerator))
    return enumerator


def _device_id(device) -> str:
    text = _PTR()
    _method(device, 5, _PTR)(C.byref(text))
    try:
        return C.wstring_at(text.value)
    finally:
        _ole32.CoTaskMemFree(text)


def _device_name(device) -> str:
    store, value = _PTR(), (C.c_uint64 * 3)()  # PROPVARIANT: type, then pointer
    _method(device, 4, _U32, _PTR)(0, C.byref(store))
    try:
        _method(store, 5, _PTR, _PTR)(_PKEY_FRIENDLY_NAME, value)
        name = C.wstring_at(value[1]) if value[1] else "unknown device"
        _ole32.PropVariantClear(value)
        return name
    finally:
        _release(store)


def _open_device(device_id: str | None, kind: int = 0) -> _PTR:
    """The device with this id, or for None the current default output (kind 0)
    or microphone (kind 1)."""
    enumerator, device = _enumerator(), _PTR()
    try:
        if device_id is None:
            _method(enumerator, 4, _U32, _U32, _PTR)(kind, 0, C.byref(device))
        else:
            _method(enumerator, 5, C.c_wchar_p, _PTR)(device_id, C.byref(device))
    finally:
        _release(enumerator)
    return device


def describe_device(device_id: str | None = None) -> tuple[str, str]:
    """(id, name) of an output device. Raises OSError when there is none."""
    device = _open_device(device_id)
    try:
        return _device_id(device), _device_name(device)
    finally:
        _release(device)


def hears_before_volume(device_id: str | None = None) -> bool:
    """Is the sound picked up before the PC's volume control? Yes where the sound
    card does the volume itself: measured on a Realtek card, where one step down (8 %)
    changed nothing in the capture. Microsoft documents it as the normal case."""
    device, volume, support = _open_device(device_id), _PTR(), _U32()
    try:
        _method(device, 3, _PTR, _U32, _PTR, _PTR)(_IID_VOLUME, 23, None, C.byref(volume))
        _method(volume, 19, _PTR)(C.byref(support))
        return bool(support.value & 1)
    except OSError:
        return False
    finally:
        _release(volume, device)


def list_devices(kind: int = 0) -> list[tuple[str, str]]:
    """(id, name) of every active output device, or microphone for kind 1."""
    enumerator, collection, count = _enumerator(), _PTR(), _U32()
    found = []
    try:
        _method(enumerator, 3, _U32, _U32, _PTR)(kind, 1, C.byref(collection))
        _method(collection, 3, _PTR)(C.byref(count))
        for index in range(count.value):
            device = _PTR()
            _method(collection, 4, _U32, _PTR)(index, C.byref(device))
            found.append((_device_id(device), _device_name(device)))
            _release(device)
    finally:
        _release(collection, enumerator)
    return found


def _open_client(device, flags: int, duration: int) -> _PTR:
    client = _PTR()
    _method(device, 3, _PTR, _U32, _PTR, _PTR)(_IID_AUDIO_CLIENT, 23, None, C.byref(client))
    try:
        _method(client, 3, _U32, _U32, _I64, _I64, _PTR, _PTR)(
            0, flags | _CONVERT, duration, 0, _FORMAT, None
        )
    except OSError:
        _release(client)
        raise
    return client


def _open_fast_client(device, event) -> _PTR:
    """A stream at the shortest period the driver offers. Raises OSError when it
    offers none, or when another app has fixed the period."""
    client, mix = _PTR(), _PTR()
    _method(device, 3, _PTR, _U32, _PTR, _PTR)(_IID_AUDIO_CLIENT3, 23, None, C.byref(client))
    try:
        _method(client, 8, _PTR)(C.byref(mix))
        usual, step, shortest, longest = _U32(), _U32(), _U32(), _U32()
        _method(client, 18, _PTR, _PTR, _PTR, _PTR, _PTR)(
            mix, C.byref(usual), C.byref(step), C.byref(shortest), C.byref(longest)
        )
        _method(client, 20, _U32, _U32, _PTR, _PTR)(_EVENT_CALLBACK, shortest, mix, None)
        _method(client, 13, _PTR)(event)
    except OSError:
        _release(client)
        raise
    finally:
        _ole32.CoTaskMemFree(mix)
    return client


class _Silence:
    """An endless silent stream, for two reasons. Loopback delivers nothing while
    nothing plays. And the audio engine runs at the shortest period any stream
    asks for, so this one makes it hand over everyone's sound sooner."""

    def __init__(self, device, event, fast: bool):
        self._client, self._render = None, _PTR()
        self.slow_because: OSError | None = None
        if fast:
            try:
                self._client = _open_fast_client(device, event)
            except OSError as error:
                self.slow_because = error
        if self._client is None:
            self._client = _open_client(device, 0, 10_000_000)  # 1 s
        try:
            _method(self._client, 14, _PTR, _PTR)(_IID_RENDER, C.byref(self._render))
            size = _U32()
            _method(self._client, 4, _PTR)(C.byref(size))
            self._size = size.value
            self._padding = _method(self._client, 6, _PTR)
            self._get = _method(self._render, 3, _U32, _PTR)
            self._put = _method(self._render, 4, _U32, _U32)
            self.refill()
            _method(self._client, 10)()
        except OSError:
            _release(self._render, self._client)
            raise

    def refill(self) -> None:
        used, buffer = _U32(), _PTR()
        self._padding(C.byref(used))
        free = self._size - used.value
        if free:
            self._get(free, C.byref(buffer))
            self._put(free, _SILENT)

    def close(self) -> None:
        try:
            _method(self._client, 11)()
        except OSError:
            pass
        _release(self._render, self._client)


class LoopbackStream:
    """Calls `on_packet(pcm, arrived, lost)` from its own thread for every packet
    Windows delivers. `arrived` is time.perf_counter(); `lost` is how many seconds
    of sound before this packet never came. `fast` asks for packets shorter than
    the usual 10 ms.

    Reopens by itself when the device disappears or, with device_id None, when
    the default output changes."""

    def __init__(
        self,
        on_packet: Callable[[bytes, float, float], None],
        device_id: str | None = None,
        fast: bool = True,
    ):
        self._on_packet = on_packet
        self._device_id = device_id
        self._fast = fast
        self._next: float | None = None  # when the sound after the last packet is due
        self._said: set[str] = set()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="wasapi-loopback", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)

    def _run(self) -> None:
        _init_com()
        # The priority class Windows reserves for audio work.
        _avrt.AvSetMmThreadCharacteristicsW("Pro Audio", C.byref(_U32()))
        while not self._stop.is_set():
            try:
                self._capture()
            except OSError as error:
                self._say_once("Sound device unavailable, retrying", error)
                self._stop.wait(0.3)

    def _say_once(self, text: str, error: OSError) -> None:
        """A missing device is retried three times a second. Report it once."""
        text = f"{text}: {error}"
        if text not in self._said:
            self._said.add(text)
            log.warning(text)

    def _capture(self) -> None:
        """One device, until it fails, changes, or we are stopped."""
        device = _open_device(self._device_id)
        moved = threading.Event()
        event = client = capture = silence = None
        try:
            current = _device_id(device)
            event = _kernel32.CreateEventW(None, 0, 0, None)
            try:
                silence = _Silence(device, event, self._fast)
            except OSError as error:
                self._say_once("Could not keep the device awake with silence", error)
            client = _open_client(device, _LOOPBACK | _EVENT_CALLBACK, 0)
            _method(client, 13, _PTR)(event)
            capture = _PTR()
            _method(client, 14, _PTR, _PTR)(_IID_CAPTURE, C.byref(capture))
            _method(client, 10)()
            self._said.clear()
            log.info("Listening to %s", _device_name(device))
            if silence and silence.slow_because:
                log.info("Its driver has no shorter packets than 10 ms: %s", silence.slow_because)
            if self._device_id is None:
                threading.Thread(
                    target=self._watch_default, args=(current, moved), daemon=True
                ).start()

            get = _method(capture, 3, _PTR, _PTR, _PTR, _PTR, _PTR)
            put_back = _method(capture, 4, _U32)
            data, frames, flags, due = _PTR(), _U32(), _U32(), C.c_uint64()
            first = True
            while not (self._stop.is_set() or moved.is_set()):
                _kernel32.WaitForSingleObject(event, 100)
                arrived = time.perf_counter()
                if silence:
                    silence.refill()
                while get(C.byref(data), C.byref(frames), C.byref(flags), None, C.byref(due)) == 0:
                    size = frames.value * FRAME_BYTES
                    pcm = bytes(size) if flags.value & _SILENT else C.string_at(data, size)
                    put_back(frames)
                    if not pcm:
                        continue
                    # When Windows meant this packet to play, on perf_counter's
                    # clock. The arrival time would not do: after a hold-up, old
                    # packets and the first new one all arrive at once.
                    start = arrived if flags.value & _NO_TIMESTAMP else due.value / 1e7
                    lost = 0.0
                    if self._next is not None and (first or flags.value & _DISCONTINUITY):
                        lost = max(0.0, start - self._next)
                    self._next = start + frames.value / RATE
                    self._on_packet(pcm, arrived, lost)
                    first = False
        finally:
            moved.set()
            if client:
                try:
                    _method(client, 11)()
                except OSError:
                    pass
            if silence:
                silence.close()
            _release(capture, client, device)
            if event:
                _kernel32.CloseHandle(event)

    def _watch_default(self, current: str, moved: threading.Event) -> None:
        # Asking costs about 2 ms, so it stays off the capture thread.
        while not (self._stop.is_set() or moved.wait(0.5)):
            try:
                if describe_device()[0] != current:
                    moved.set()
            except OSError:
                pass  # no output device right now; the capture itself will notice
