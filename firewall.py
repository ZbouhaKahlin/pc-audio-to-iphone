"""
firewall.py — does the Windows Firewall let a phone reach this program?

Only reads the rules, which needs no administrator, and changes nothing. Used by
server.py to say what is wrong instead of guessing.

    python firewall.py
"""

import ctypes as C
import json
import os
import subprocess
import sys

# Several networks can be active at once, a VPN's for example, each with its own rules.
# Direction 1 is inbound, protocol 6 TCP and 256 any, action 0 blocks and 1 allows.
_ASK = r"""
$ErrorActionPreference = 'Stop'
$program = $env:BRIDGE_PROGRAM
$port = [int]$env:BRIDGE_PORT
$firewall = FIREWALL
function Test-Port($ports) {
    if (-not $ports -or $ports -eq '*') { return $true }
    foreach ($part in $ports.Split(',')) {
        if ($part -notmatch '^\s*(\d+)(-(\d+))?\s*$') { continue }
        $last = if ($Matches[3]) { $Matches[3] } else { $Matches[1] }
        if ($port -ge [int]$Matches[1] -and $port -le [int]$last) { return $true }
    }
    return $false
}
$rules = @($firewall.Rules | Where-Object {
    $_.Enabled -and $_.Direction -eq 1 -and $_.Protocol -in 6, 256 -and
    $(if ($_.ApplicationName) { [Environment]::ExpandEnvironmentVariables($_.ApplicationName) -eq $program }
      else { -not $_.ServiceName -and -not $_.LocalAppPackageId }) -and
    ($_.RemoteAddresses -eq '*' -or $_.RemoteAddresses -match 'LocalSubnet') -and (Test-Port $_.LocalPorts)
})
$networks = @(foreach ($profile in @{ id = 1; name = 'Domain' }, @{ id = 2; name = 'Private' }, @{ id = 4; name = 'Public' }) {
    if (-not ($firewall.CurrentProfileTypes -band $profile.id)) { continue }
    $here = @($rules | Where-Object { $_.Profiles -band $profile.id })
    @{
        name = $profile.name
        says = $(if (-not $firewall.FirewallEnabled($profile.id)) { 'off' }
            elseif ($firewall.BlockAllInboundTraffic($profile.id)) { 'all blocked' }
            elseif (@($here | Where-Object { $_.Action -eq 0 }).Count) { 'blocked' }
            elseif (@($here | Where-Object { $_.Action -eq 1 }).Count -or
                $firewall.DefaultInboundAction($profile.id) -eq 1) { 'allowed' }
            else { 'not allowed' })
    }
})
ConvertTo-Json @{ networks = $networks } -Depth 3
"""


def this_program() -> str:
    """The .exe the firewall sees. sys.executable would not do: the one in .venv only
    starts another, and the Microsoft Store's is a link."""
    path, size = C.create_unicode_buffer(32768), C.c_uint32(32768)
    kernel32 = C.WinDLL("kernel32")
    kernel32.GetCurrentProcess.restype = C.c_void_p
    kernel32.QueryFullProcessImageNameW.argtypes = [C.c_void_p, C.c_uint32, C.c_wchar_p, C.c_void_p]
    if kernel32.QueryFullProcessImageNameW(kernel32.GetCurrentProcess(), 0, path, C.byref(size)):
        return path.value
    return sys.executable


def ask(
    port: int, program: str | None = None, source: str = "New-Object -ComObject HNetCfg.FwPolicy2"
) -> dict[str, str] | None:
    """What the firewall says for each network this PC is in, by kind of network:
    off, all blocked, blocked, allowed or not allowed. None when it cannot be asked."""
    try:
        answer = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _ASK.replace("FIREWALL", source)],
            env={**os.environ, "BRIDGE_PROGRAM": program or this_program(), "BRIDGE_PORT": str(port)},
            capture_output=True, text=True, errors="replace", timeout=8,
            creationflags=subprocess.CREATE_NO_WINDOW)
        return {each["name"]: each["says"] for each in json.loads(answer.stdout)["networks"]} or None
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        return None


def advice(says: dict[str, str] | None) -> tuple[bool, str]:
    """(is it surely the firewall, what to tell the user)"""
    where = "Windows Security > Firewall & network protection"
    kinds = set(says.values()) if says else set()
    if kinds == {"off", "allowed"}:
        kinds = {"allowed"}
    if len(kinds) != 1:  # not known, or not the same in all networks
        return False, (f"Is this program allowed in {where} >\n"
                       "Allow an app through firewall? Tick Python, for Private and for Public.")
    kind = kinds.pop()
    if kind == "off":
        return False, ("The Windows Firewall is off, so it is not the cause. If you have another\n"
                       "firewall or antivirus program, allow Python there.")
    if kind == "allowed":
        return False, "The Windows Firewall allows this program, so it is not the cause."
    if kind == "all blocked":
        return True, ("The Windows Firewall blocks everything that comes in, this program too.\n"
                      f"{where} > your network:\n"
                      "untick \"Blocks all incoming connections\".")
    if kind == "blocked":
        return True, ("The Windows Firewall blocks this program, probably because Cancel was clicked\n"
                      f"when it asked. {where} >\n"
                      "Advanced settings > Inbound Rules: delete the python.exe rules with a red sign,\n"
                      "start this again, and click Allow. This needs an administrator.")
    return True, ("The Windows Firewall does not allow this program yet. Is its question still open\n"
                  "behind another window? If not, close this window, start it again and click Allow.\n"
                  f"If it does not ask: {where} >\n"
                  "Allow an app through firewall > Allow another app, and choose\n"
                  f"{this_program()}")


if __name__ == "__main__":
    print(advice(ask(int(sys.argv[1]) if sys.argv[1:] else 8080))[1])
