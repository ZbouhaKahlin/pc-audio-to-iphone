"""
firewall.py — does the Windows Firewall let a phone reach this program?

Only reads the rules, which needs no administrator, and changes nothing. Used by
server.py to say what is wrong instead of guessing.

    python firewall.py
"""

import json
import subprocess
import sys

# The venv's python.exe only starts this one, which is what the firewall sees.
PROGRAM = getattr(sys, "_base_executable", sys.executable)

# Profiles: 1 domain, 2 private, 4 public. Direction 1 is inbound. Action 0 blocks.
_ASK = r"""
$ErrorActionPreference = 'Stop'
$program, $port = $args
$firewall = New-Object -ComObject HNetCfg.FwPolicy2
$now = $firewall.CurrentProfileTypes
$on = @(1, 2, 4 | Where-Object { ($now -band $_) -and $firewall.FirewallEnabled($_) })
$rules = @($firewall.Rules | Where-Object {
    $_.Enabled -and $_.Direction -eq 1 -and ($_.Profiles -band $now) -and $_.Protocol -in 6, 256 -and
    $(if ($_.ApplicationName) { [Environment]::ExpandEnvironmentVariables($_.ApplicationName) -eq $program }
      else { -not $_.ServiceName -and $_.LocalPorts -and $port -in $_.LocalPorts.Split(',') })
})
ConvertTo-Json @{
    on = $on.Count -gt 0
    all = @($on | Where-Object { $firewall.BlockAllInboundTraffic($_) }).Count -gt 0
    blocked = @($rules | Where-Object { $_.Action -eq 0 }).Count -gt 0
    allowed = @($rules | Where-Object { $_.Action -eq 1 }).Count -gt 0
    public = ($now -band 4) -ne 0
}
"""


def ask(port: int, program: str = PROGRAM) -> dict | None:
    """What the firewall says about this program now, or None when it cannot be asked."""
    try:
        answer = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"& {{{_ASK}}} '{program.replace(chr(39), chr(39) * 2)}' '{port}'"],
            capture_output=True, text=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        return json.loads(answer.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def advice(state: dict | None) -> tuple[bool, str]:
    """(is it surely the firewall, what to tell the user)"""
    where = "Windows Security > Firewall & network protection"
    if state is None:
        return False, (f"Is the program allowed in {where} >\n"
                       "Allow an app through firewall? Tick Python, for Private and for Public.")
    if not state["on"]:
        return False, ("The Windows Firewall is off for this network, so it is not the cause. If you "
                       "have\nanother firewall or antivirus program, allow Python there.")
    if state["all"]:
        return True, ("The Windows Firewall blocks everything that comes in, this program too.\n"
                      f"{where} > your network:\n"
                      "untick \"Blocks all incoming connections\".")
    if state["blocked"]:
        return True, ("The Windows Firewall blocks this program, probably because Cancel was clicked\n"
                      f"when it asked. {where} >\n"
                      "Advanced settings > Inbound Rules: delete the python.exe rules with a red sign,\n"
                      "start this again, and click Allow.")
    if not state["allowed"]:
        network = "Public" if state["public"] else "Private"
        return True, ("The Windows Firewall does not allow this program yet. Is its question still open\n"
                      f"behind another window? If not: {where} >\n"
                      f"Allow an app through firewall > tick Python for {network}.")
    return False, "The Windows Firewall allows this program, so it is not the cause."


if __name__ == "__main__":
    print(advice(ask(int(sys.argv[1]) if sys.argv[1:] else 8080))[1])
