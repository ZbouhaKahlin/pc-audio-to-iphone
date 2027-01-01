"""
Checks what firewall.py makes of 17 made-up firewalls. Reads and changes nothing real.

    python verify_firewall.py
"""

from concurrent.futures import ThreadPoolExecutor

import firewall

US = r"C:\python\python.exe"
ALLOW, BLOCK = 1, 0
PRIVATE, PUBLIC, BOTH = 2, 4, 6


def rule(action: int, networks: int, program: str | None = US, ports: str = "*", **more) -> str:
    """An inbound TCP rule, as PowerShell source."""
    text = lambda value: "$null" if value is None else f"'{value}'"
    fields = {
        "Enabled": "$true", "Direction": 1, "Protocol": 6, "Action": action, "Profiles": networks,
        "ApplicationName": text(program), "LocalPorts": text(ports), "ServiceName": "$null",
        "LocalAppPackageId": "$null", "RemoteAddresses": "'*'", **more,
    }
    return "[pscustomobject]@{" + ";".join(f"{k}={v}" for k, v in fields.items()) + "}"


def made_up(active: int, rules: list[str], off: int = 0, block_all: int = 0, default: int = BLOCK) -> str:
    methods = {
        "FirewallEnabled": f"-not ($p -band {off})", "BlockAllInboundTraffic": f"[bool]($p -band {block_all})",
        "DefaultInboundAction": str(default),
    }
    return f"([pscustomobject]@{{CurrentProfileTypes={active};Rules=@({','.join(rules)})}}" + "".join(
        f" | Add-Member -PassThru ScriptMethod {name} {{param($p) {body}}}" for name, body in methods.items()) + ")"


CASES = {
    "allowed at home, blocked on a virtual network":
        (made_up(BOTH, [rule(ALLOW, PRIVATE), rule(BLOCK, PUBLIC)]), {"Private": "allowed", "Public": "blocked"}),
    "not allowed in one of two networks":
        (made_up(BOTH, [rule(ALLOW, PRIVATE)]), {"Private": "allowed", "Public": "not allowed"}),
    "off in one of two networks": (made_up(BOTH, [], off=PRIVATE), {"Private": "off", "Public": "not allowed"}),
    "a range of ports": (made_up(PRIVATE, [rule(ALLOW, PRIVATE, None, "8000-8100")]), {"Private": "allowed"}),
    "a list of ports": (made_up(PRIVATE, [rule(ALLOW, PRIVATE, None, "80,8080")]), {"Private": "allowed"}),
    "all ports": (made_up(PRIVATE, [rule(ALLOW, PRIVATE, None)]), {"Private": "allowed"}),
    "us, but another port": (made_up(PRIVATE, [rule(ALLOW, PRIVATE, ports="5000")]), {"Private": "not allowed"}),
    "us blocked on another port":
        (made_up(PRIVATE, [rule(ALLOW, PRIVATE), rule(BLOCK, PRIVATE, ports="5000")]), {"Private": "allowed"}),
    "everything allowed by default": (made_up(PRIVATE, [], default=ALLOW), {"Private": "allowed"}),
    "a rule for a Store app":
        (made_up(PRIVATE, [rule(ALLOW, PRIVATE, None, LocalAppPackageId="'S-1-15-2'")]), {"Private": "not allowed"}),
    "a rule for a service":
        (made_up(PRIVATE, [rule(ALLOW, PRIVATE, None, ServiceName="'x'")]), {"Private": "not allowed"}),
    "only for one other PC":
        (made_up(PRIVATE, [rule(ALLOW, PRIVATE, RemoteAddresses="'10.0.0.9'")]), {"Private": "not allowed"}),
    "only for the own network":
        (made_up(PRIVATE, [rule(ALLOW, PRIVATE, RemoteAddresses="'LocalSubnet'")]), {"Private": "allowed"}),
    "only UDP": (made_up(PRIVATE, [rule(ALLOW, PRIVATE, Protocol=17)]), {"Private": "not allowed"}),
    "blocking wins": (made_up(PUBLIC, [rule(ALLOW, BOTH), rule(BLOCK, BOTH)]), {"Public": "blocked"}),
    "everything blocked": (made_up(PUBLIC, [rule(ALLOW, BOTH)], block_all=PUBLIC), {"Public": "all blocked"}),
    "a rule that is switched off":
        (made_up(PUBLIC, [rule(ALLOW, BOTH), rule(BLOCK, BOTH, Enabled="$false")]), {"Public": "allowed"}),
}


def main() -> int:
    with ThreadPoolExecutor(3) as pool:
        answers = pool.map(lambda case: firewall.ask(8080, US, case[0]), CASES.values())
        results = [(name, answer, wanted) for (name, (_, wanted)), answer in zip(CASES.items(), answers)]
    for name, answer, wanted in results:
        print(f"OK   {name}" if answer == wanted else f"FAIL {name}   ({answer})")
    unsure = not firewall.advice({"Private": "allowed", "Public": "blocked"})[0]
    print(f"{'OK  ' if unsure else 'FAIL'} does not claim to know when the networks differ")
    bad = not unsure or any(answer != wanted for _, answer, wanted in results)
    print("FAILED" if bad else "ALL OK")
    return int(bad)


if __name__ == "__main__":
    raise SystemExit(main())
