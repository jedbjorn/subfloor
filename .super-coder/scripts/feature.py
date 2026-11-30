#!/usr/bin/env python3
"""./sc feature — the front door to optional engine infrastructure.

Each feature controls one `instance.json` block that enables an engine-supplied
sidecar or host broker. The engine exposes the mechanism and its link boundary;
fork-specific operating procedure belongs in a DB-canonical local skill designed
by the Planner with `fork_skill_design`.

The vm/ts/pm2 blocks carry operator-verified host configuration and therefore
remain link-only. The ts and pm2 settings are host-private broker policy
(scripts/broker_policy.py, decision #479), not instance.json blocks: list and
disable read and clear that policy. Postgres needs no host input, so its block
can be created directly.

Usage:
    ./sc feature                      # = list
    ./sc feature list
    ./sc feature enable  <name>       # pg · windows · tailnet · pm2
    ./sc feature disable <name>
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import broker_policy
import instance_state

ENGINE = Path(__file__).resolve().parents[1]
INSTANCE = ENGINE / "instance.json"

# `block_auto` is true only when enable needs no operator-supplied host config.
# `link` describes the supported boundary for operator-linked infrastructure.
FEATURES: dict[str, dict] = {
    "browser": {
        "title": "Browser driving (bare metal, operator-controlled access)",
        "block": "browser", "block_auto": False,
        "link": ["Create the Chromium Subfloor profile, install Playwright Extension, then link GUI → Scripts → Browser",
                 "Run sc browser setup to detect and link; agents can use sc browser open; approve each new connection or opt in with sc browser token-set"],
    },
    "pg": {
        "title": "Postgres sidecar (app-only)",
        "block": "pg",
        "block_auto": True,
        "next": [
            (
                "./sc launch   # starts the sidecar + forwards DATABASE_URL "
                "(or: ./sc pg-up)"
            )
        ],
    },
    "windows": {
        "title": "Windows Test VM (bring your own licensed guest)",
        "block": "vm",
        "block_auto": False,
        "link": [
            (
                "./sc vm adopt --domain <domain> --ssh-user <account>   "
                "# two-command adoption: run the bootstrap line it prints in an "
                "elevated PowerShell in the guest, then this — it installs the "
                "key, provisions, writes the `vm` block and takes the baseline "
                "snapshot. See .super-coder/docs/remote-seats.md"
            ),
            (
                "./sc vm init --domain D --snapshot S "
                "--ssh-host H --ssh-user U --ssh-key-path /abs/key   "
                "# hand-link a guest you already prepared; writes only the `vm` "
                "block and reports broker health "
                "(or GUI → Scripts → 'Windows Test VM' wizard)"
            ),
            (
                "./sc remote add NAME --host H --user U --key-path /abs/key   "
                "# optional named remotes served by the same broker"
            ),
            "./sc launch   # brings the vm-broker up once a VM or remote is linked",
        ],
    },
    "tailnet": {
        "title": "Tailnet broker",
        "block": "ts",
        "block_auto": False,
        "link": [
            (
                "./sc ts init --ssh-user U --allowed-host H [--readonly-host H]   "
                "# writes only the host-private `ts` policy and reports broker health "
                "(allowed_hosts is unrestricted, readonly_hosts is the "
                "diagnostic verb table) — see "
                ".super-coder/docs/tailscale-broker.md"
            ),
            "./sc launch   # brings the ts-broker up once a tailnet is linked",
        ],
    },
    "pm2": {
        "title": "pm2 broker (host process stack)",
        "block": "pm2",
        "block_auto": False,
        "link": [
            (
                "./sc broker-policy set pm2 '{\"processes\": [\"<name>\"]}'   "
                "# the host-private pm2 policy (processes is the fail-closed "
                "scope; health_url optional; stop/start stay gated behind "
                "allow_lifecycle) — see .super-coder/docs/pm2-broker.md"
            ),
            "./sc launch   # brings the pm2-broker up once a stack is linked",
        ],
    },
}


def _instance() -> dict:
    if not INSTANCE.exists():
        return {}
    try:
        return json.loads(INSTANCE.read_text())
    except json.JSONDecodeError:
        sys.exit(f"feature: {INSTANCE} is not valid JSON — fix it first.")


def _update_instance(
    changes: dict[str, object], *, remove: tuple[str, ...] = ()
) -> None:
    instance_state.merge_instance_config(INSTANCE, changes, remove=remove)


def _linked(blk: str, cfg: dict) -> bool:
    """Broker policy lives in the host-private store; the rest in instance.json."""
    if blk not in broker_policy.SERVICES:
        return blk in cfg
    try:
        return broker_policy.read(blk) is not None
    except broker_policy.PolicyUnavailable as exc:
        sys.exit(f"feature: {exc}")


def cmd_list() -> int:
    cfg = _instance()
    print("opt-in features — enable with: ./sc feature enable <name>\n")
    for name, f in FEATURES.items():
        blk = f["block"]
        linked = _linked(blk, cfg)
        blk_state = f"✓ `{blk}` linked" if linked else (
            f"✗ `{blk}` block absent" + ("" if f["block_auto"] else " (operator-linked)"))
        print(f"  {name:10} {f['title']}")
        print(f"             config: {blk_state}")
        print("             guidance: fork-local via Planner `fork_skill_design`")
        print()
    return 0


def _resolve(name: str) -> dict:
    f = FEATURES.get(name)
    if not f:
        sys.exit(f"feature: unknown feature '{name}' "
                 f"(have: {', '.join(FEATURES)})")
    return f


def _browser_operator():
    if os.environ.get('SC_API_TOKEN'):
        raise SystemExit('browser feature changes belong to the FnB host terminal or Scripts → Browser')


def _browser_grants(enabled):
    _browser_operator()
    import browser
    import skill
    con = skill.connect()
    try:
        browser.set_grants(con, enabled)
    finally:
        con.close()


def cmd_enable(name: str) -> int:
    f = _resolve(name)
    if name == "browser":
        _browser_grants(True)
    print(f"→ enable {name} — {f['title']}")

    cfg = _instance()
    blk = f["block"]
    if _linked(blk, cfg):
        print(f"  config `{blk}` already linked")
    elif f["block_auto"]:
        _update_instance({blk: {}})
        print(f"  config `{blk}` added to instance.json")
    else:
        print(f"  config `{blk}` is operator-linked — next steps:")
        for step in f.get("link", []):
            print(f"    - {step}")

    for step in f.get("next", []):
        print(f"  next: {step}")
    print("  guidance: describe fork-specific operation with Planner `fork_skill_design`")
    return 0


def cmd_disable(name: str) -> int:
    f = _resolve(name)
    print(f"→ disable {name} — {f['title']}")

    cfg = _instance()
    blk = f["block"]
    if name == "browser":
        import browser
        _browser_operator()
        browser.operate("disable")
        _browser_grants(False)
        print("  browser processes stopped; browser block removed")
        return 0
    if blk in broker_policy.SERVICES:
        if _linked(blk, cfg):
            try:
                broker_policy.write(blk, None)
            except broker_policy.PolicyUnavailable as exc:
                sys.exit(f"feature: {exc}")
            print(f"  host `{blk}` broker policy cleared; its broker now refuses every verb")
        else:
            print(f"  config `{blk}` was not linked")
        return 0
    if blk in cfg:
        _update_instance({}, remove=(blk,))
        print(f"  config `{blk}` removed from instance.json")
        if name == "pg":
            print("  note: a running sidecar keeps running — stop it with ./sc pg-down "
                  "(the data volume is retained)")
    else:
        print(f"  config `{blk}` was not linked")
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"
    if cmd == "list":
        return cmd_list()
    if cmd in ("enable", "disable"):
        if len(argv) < 2:
            sys.exit(f"feature: {cmd} needs a feature name "
                     f"({', '.join(FEATURES)})")
        return cmd_enable(argv[1]) if cmd == "enable" else cmd_disable(argv[1])
    sys.exit(f"feature: unknown subcommand '{cmd}' (list · enable · disable)")


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
