"""
windows_queue.py — shorten the queue every program's sound waits in.

A program hands its sound to Windows ahead of time, into a queue that Windows
sizes at two "standard periods". That period is 10 ms on every PC, so a game's
sound is about 22 ms old before anyone, this app included, can hear it. The
length is Windows' choice, not the game's: with a standard period of 5 ms the
same game gets a queue of about 12 ms. Microsoft documents 5 to 9 ms for sound
card makers (PKEY_AudioEngine_OEMPeriod). Measured: 5 is the best of them. Games on
XAudio2 crackle at 2.7 ms, and sound 10 ms LATER at 8 ms.

How it works, found in audiosrv.dll of Windows 10 22H2:

- Windows calculates the periods of an output device once and stores the list as a
  property of that device. It reads the list when the device starts, and then uses
  it until the device or the PC restarts.
- So: write a list with shorter standard periods, switch the device off and on
  (a fraction of a second), and put the original list back at once. Nothing stays
  behind on the PC, and a restart brings back Windows' own 10 ms.

No administrator rights, no driver, and no contact with any other program. A
list that does not look exactly as expected is left alone.

    python windows_queue.py       # show the queue of every output device
"""

import ctypes as C
import logging
import struct
import time
import uuid

from wasapi_loopback import (
    _IID_AUDIO_CLIENT, _I64, _PTR, _U32, _guid, _init_com, _method, _ole32, _open_device,
    _release, describe_device, list_devices,
)

SHORT_MS = 5.0

log = logging.getLogger("airpods-bridge")

# The interface behind Windows' own Sound settings. It is not documented, but has
# been the same since Windows 7 and many audio tools use it.
_CLSID_POLICY = _guid("870af99c-171d-4f9e-af0d-e63df40c2bc9")
_IID_POLICY = _guid("f8679f50-850a-41cf-9c72-430f290290c8")
_IID_METER = _guid("C02216F6-8C67-4B5B-9D00-D008E73E0064")
_PERIODS = (C.c_ubyte * 20)(*uuid.UUID("a2a3fff4-353f-407c-9d86-1f9dc7d5a606").bytes_le, 2, 0, 0, 0)
_BLOB = 0x41
_LIST_VERSION = 10
_ACTIVE = 1


class _Policy:
    def __init__(self, device_id: str):
        _init_com()
        self._policy, self._id = _PTR(), device_id
        _ole32.CoCreateInstance(_CLSID_POLICY, None, 23, _IID_POLICY, C.byref(self._policy))

    def periods(self) -> bytes:
        value = (C.c_uint64 * 3)()  # PROPVARIANT: type, size, pointer
        _method(self._policy, 11, C.c_wchar_p, C.c_int, _PTR, _PTR)(self._id, 0, _PERIODS, value)
        try:
            return C.string_at(value[2], value[1] & 0xFFFFFFFF) if value[0] & 0xFFFF == _BLOB else b""
        finally:
            _ole32.PropVariantClear(value)

    def store_periods(self, data: bytes) -> None:
        buffer = C.create_string_buffer(data, len(data))
        value = (C.c_uint64 * 3)(_BLOB, len(data), C.addressof(buffer))
        _method(self._policy, 12, C.c_wchar_p, C.c_int, _PTR, _PTR)(self._id, 0, _PERIODS, value)

    def restart_device(self) -> None:
        show = _method(self._policy, 14, C.c_wchar_p, C.c_int)
        try:
            show(self._id, 0)
        finally:
            for attempt in range(50):  # never leave the PC without its sound
                try:
                    show(self._id, 1)
                    break
                except OSError:
                    if attempt == 49:
                        raise
                    time.sleep(0.1)

    def close(self) -> None:
        _release(self._policy)


def _with_standard(periods: bytes, milliseconds: float | None) -> bytes | None:
    """The stored list with another standard period for every format (None: Windows'
    own, which is always the longest one), or None when it is not a list this was
    written for.

    Version and number of modes, then per mode a GUID, the number of formats, and
    for each: step, standard, shortest, longest and current period in frames,
    followed by its 40-byte WAVEFORMATEXTENSIBLE."""
    changed, at = bytearray(periods), 8
    try:
        version, modes = struct.unpack_from("<2I", periods)
        if version != _LIST_VERSION:
            return None
        for _ in range(modes):
            (formats,) = struct.unpack_from("<I", periods, at + 16)
            at += 20
            for _ in range(formats):
                step, standard, shortest, longest, _current = struct.unpack_from("<5I", periods, at)
                tag, _channels, rate = struct.unpack_from("<HHI", periods, at + 20)
                if (tag != 0xFFFE or not 0 < step <= shortest <= standard <= longest
                        or not longest * 8 < rate):  # no period is over 125 ms
                    return None
                if milliseconds is None:
                    standard = longest
                else:
                    steps = -(-round(rate * milliseconds / 1000) // step)  # rounded up
                    standard = min(longest, max(shortest, steps * step))
                struct.pack_into("<I", changed, at + 4, standard)
                at += 60
    except struct.error:
        return None
    return bytes(changed) if at == len(periods) else None


def _activate(device_id: str, interface) -> tuple[_PTR, _PTR]:
    device, found = _open_device(device_id), _PTR()
    try:
        _method(device, 3, _PTR, _U32, _PTR, _PTR)(interface, 23, None, C.byref(found))
    except OSError:
        _release(device)
        raise
    return device, found


def standard_period(device_id: str) -> float:
    """In ms. A program that asks for nothing special gets a queue of about twice this."""
    device, client = _activate(device_id, _IID_AUDIO_CLIENT)
    try:
        standard, shortest = _I64(), _I64()
        _method(client, 9, _PTR, _PTR)(C.byref(standard), C.byref(shortest))
        return standard.value / 10_000
    finally:
        _release(client, device)


def _is_playing(device_id: str, seconds: float = 1.0) -> bool:
    """Is anything audible? Open but silent streams do not count."""
    device, meter = _activate(device_id, _IID_METER)
    try:
        peak, until = C.c_float(), time.monotonic() + seconds
        while time.monotonic() < until:
            _method(meter, 3, _PTR)(C.byref(peak))
            if peak.value > 0.0001:
                return True
            time.sleep(0.02)
        return False
    finally:
        _release(meter, device)


def _wait_for(device_id: str, was_default: bool) -> None:
    until = time.monotonic() + 3
    while time.monotonic() < until:
        try:
            device, state = _open_device(device_id), _U32()
            _method(device, 6, _PTR)(C.byref(state))
            _release(device)
            if state.value == _ACTIVE and (not was_default or describe_device()[0] == device_id):
                return
        except OSError:
            pass
        time.sleep(0.05)


def set_queue(device_id: str | None = None, short: bool = True) -> None:
    """Give programs that start playing from now on a short queue on this output
    (None: the default one), or Windows' usual one again. Never raises: without
    this, everything works as before, only later."""
    try:
        _set_queue(device_id, short)
    except OSError as error:
        log.warning("Windows' sound queue stays as it is: %s", error)


def _set_queue(device_id: str | None, short: bool) -> None:
    default = describe_device()[0]
    device_id = device_id or default
    before = standard_period(device_id)
    if (before < 7.5) == short:
        return
    policy = _Policy(device_id)
    try:
        stored = policy.periods()
        # Not simply `stored`: this also repairs a list that an earlier run could
        # not put back.
        normal = _with_standard(stored, None)
        wanted = _with_standard(stored, SHORT_MS) if short else normal
        if not normal or not wanted or (short and wanted == normal):
            log.info("This output has no shorter sound queue to offer.")
            return
        if _is_playing(device_id):
            log.warning(
                "Something is playing, so Windows' sound queue stays %s. Stop all sound and "
                "start this server again%s.", "long" if short else "short",
                ": games then sound about 10 ms sooner" if short else "")
            return
        try:
            policy.store_periods(wanted)
            policy.restart_device()
            _wait_for(device_id, device_id == default)
        finally:
            policy.store_periods(normal)
    finally:
        policy.close()
    log.info(
        "Windows' sound queue: standard period %.1f ms, was %.1f. For programs that start "
        "playing from now on, until the PC restarts.", standard_period(device_id), before)


if __name__ == "__main__":
    for found, name in list_devices():
        print(f"{name}: standard period {standard_period(found):.1f} ms")
