"""
Checks windows_queue.py without changing anything on this PC: every device's real
list is read, and everything that would write or restart is replaced.

    python verify_queue.py
"""

import logging
import struct
import sys

import windows_queue as queue
from wasapi_loopback import describe_device, list_devices

failed = False


def check(name: str, ok: bool) -> None:
    global failed
    failed |= not ok
    print(f"{'OK  ' if ok else 'FAIL'} {name}")


def attempt(period: float, stored: bytes, short=True, playing=False, broken=False) -> list:
    """What set_queue would do, in order."""
    did = []

    class Policy:
        def __init__(self, device_id): pass
        def periods(self): return stored
        def store_periods(self, data): did.append(data)
        def close(self): pass

        def restart_device(self):
            did.append("restart")
            if broken:
                raise OSError("no")

    saved = queue._Policy, queue.standard_period, queue._is_playing
    queue._Policy, queue.standard_period, queue._is_playing = (
        Policy, lambda _id: period, lambda _id: playing)
    try:
        queue.set_queue(None, short)
    finally:
        queue._Policy, queue.standard_period, queue._is_playing = saved
    return did


logging.disable(logging.CRITICAL)
for device_id, name in list_devices():
    policy = queue._Policy(device_id)
    real = policy.periods()
    policy.close()
    short = queue._with_standard(real, queue.SHORT_MS)
    check(f"{name}: list understood", short is not None)
    if short:
        check(f"{name}: back to normal gives the exact same list", queue._with_standard(short, None) == real)

real_id = describe_device()[0]
policy = queue._Policy(real_id)
real = policy.periods()
policy.close()
short = queue._with_standard(real, queue.SHORT_MS)
odd = bytearray(real)
struct.pack_into("<I", odd, 32, 0xFFFFFFFF)
for what, data in {
    "an empty list": b"", "a cut list": real[:-1], "a longer list": real + b"\0",
    "another version": b"\x0b" + real[1:], "impossible values": bytes(odd),
}.items():
    check(f"{what} is left alone", attempt(10, data) == [])
check("shortens, restarts, and puts the list back", attempt(10, real) == [short, "restart", real])
check("puts the list back when the restart fails", attempt(10, real, broken=True) == [short, "restart", real])
check("repairs a list an earlier run left short", attempt(10, short) == [short, "restart", real])
check("does nothing while something is playing", attempt(10, real, playing=True) == [])
check("does nothing when it is short already", attempt(5.33, real) == [])
check("--normal-engine brings back Windows' own", attempt(5.33, real, short=False) == [real, "restart", real])
check("--normal-engine does nothing on a normal PC", attempt(10, real, short=False) == [])
print("ALL OK" if not failed else "FAILED")
sys.exit(failed)
