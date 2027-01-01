r"""
autostart.py — start the bridge together with Windows, or stop doing so.

Puts an ordinary shortcut to start.cmd in the user's own Startup folder, where anybody
can see and delete it: no service, no registry, no administrator. It opens minimized.

    .\start.cmd --autostart on            # keeps the other options, and is always --private
    .\start.cmd --autostart off
"""

import ctypes as C
from pathlib import Path

from wasapi_loopback import _PTR, _guid, _init_com, _method, _ole32, _release

NAME = "PC audio to iPhone.lnk"
_STARTUP_FOLDER = _guid("B97D20BB-F46A-4C97-BA10-5E3608430854")
_CLSID_SHORTCUT = _guid("00021401-0000-0000-C000-000000000046")
_IID_SHORTCUT = _guid("000214F9-0000-0000-C000-000000000046")
_IID_FILE = _guid("0000010B-0000-0000-C000-000000000046")
_MINIMIZED = 7


def startup_folder() -> Path:
    path = _PTR()
    C.OleDLL("shell32").SHGetKnownFolderPath(_STARTUP_FOLDER, 0, None, C.byref(path))
    try:
        return Path(C.wstring_at(path.value))
    finally:
        _ole32.CoTaskMemFree(path)


def turn_on(program: Path, arguments: str, folder: Path | None = None) -> Path:
    """Start `program` at every sign-in. Replaces an earlier shortcut."""
    target = (folder or startup_folder()) / NAME
    _init_com()
    shortcut, file = _PTR(), _PTR()
    _ole32.CoCreateInstance(_CLSID_SHORTCUT, None, 1, _IID_SHORTCUT, C.byref(shortcut))
    try:
        _method(shortcut, 20, C.c_wchar_p)(str(program))
        _method(shortcut, 9, C.c_wchar_p)(str(program.parent))
        _method(shortcut, 11, C.c_wchar_p)(arguments)
        _method(shortcut, 15, C.c_int)(_MINIMIZED)
        _method(shortcut, 0, _PTR, _PTR)(_IID_FILE, C.byref(file))
        _method(file, 6, C.c_wchar_p, C.c_int)(str(target), 1)
    finally:
        _release(file, shortcut)
    return target


def turn_off(folder: Path | None = None) -> bool:
    """True when there was something to remove."""
    target = (folder or startup_folder()) / NAME
    existed = target.exists()
    target.unlink(missing_ok=True)
    return existed
