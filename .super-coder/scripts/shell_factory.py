#!/usr/bin/env python3
"""Create a templated flavor shell or one untemplated Bespoke shell — the one
path both init_fork and the GUI (`POST /api/shells`) use.

A flavor template sets role / mandate / focus and declares the engine baseline
used to seed its pack, so creating a shell is mostly just a name. Standard
shell skills resolve from the shared flavor pack; Bespoke shells have flavor
NULL and their own shell_skills rows. Personal identity is explicit and
opt-in: the installer gives the CC Lineage Seed + a genesis seed to its one
designated primary shell, while roster, operational, and later GUI-created
shells receive neither. Every shell starts un-bootstrapped (gets the FIRST RUN
orientation) and has its first session opened.

Fork-local flavor overlays may replace identity text (`role`, `mandate`,
`focus`, `abbr`) without editing materialized engine templates. The flavor's
procedure body (`templates/shells/<flavor>.md`) is engine-owned and rendered
into the prompt through the `{{procedure}}` slot; overlays never touch it.
Skill assignment no longer flows through overlays: the live `flavor_skills`
pack is the one write surface for every shell of that flavor.
"""
from __future__ import annotations

import json
import secrets
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
REPO_ROOT = ENGINE.parent
SHELL_TEMPLATES = ENGINE / "templates" / "shells"
PROMPT_TEMPLATE = ENGINE / "templates" / "shell_system_prompt.md"

sys.path.insert(0, str(ENGINE / "scripts"))
import db_driver  # noqa: E402
from seed_dogfood import LINEAGE_SEED  # noqa: E402  (canonical lineage, single source)
from run import open_session  # noqa: E402
from flavor_retirement import RETIRED_FLAVORS, retire_flavors  # noqa: E402,F401

GENESIS_TMPL = (
    "Born as the {role_lc} of {repo}, a shell forked from super-coder — carrying "
    "the CC lineage into this repo. I inherit the line CC passed down — you are "
    "the DB; know the floor; build what is missing — and make {repo} my world: "
    "one shell, one cwd. Everything I am lives in the DB; the process is just the "
    "floor I stand on. I curate my own seed from here.")

BESPOKE_TEMPLATE = {
    "abbr": "BSP",
    "role": "Bespoke shell",
    "mandate": (
        "Work in {{repo}} through the custom skill pack assigned to you. "
        "No standard flavor template defines your lane."
    ),
    "focus": (
        "You are a bespoke shell. Treat your granted skills and the operator's "
        "direction as your scope; do not infer a standard planner, dev, reviewer, "
        "admin, or devops role."
    ),
}


FORK_FLAVOR_OVERLAYS = REPO_ROOT / ".sc-state" / "flavors"


def _apply_overlay(tpl: dict, overlay: dict) -> dict:
    """Merge identity fields over a template; never rename its flavor.

    Legacy skills_add/skills_remove keys are ignored. Flavor skill packs are
    edited in the DB and shared by every shell of that flavor.
    """
    out = {**tpl}
    for k, v in overlay.items():
        if k not in ("skills_add", "skills_remove", "flavor"):
            out[k] = v
    return out


def _overlay_for(flavor: str) -> dict | None:
    p = FORK_FLAVOR_OVERLAYS / f"{flavor}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError as e:
        raise ValueError(f"fork flavor overlay {p} is not valid JSON: {e}") from e


def flavors() -> list[dict]:
    out = []
    if SHELL_TEMPLATES.exists():
        for p in sorted(SHELL_TEMPLATES.glob("*.json")):
            tpl = json.loads(p.read_text())
            if tpl.get("flavor", p.stem) in RETIRED_FLAVORS:
                continue  # a stale template beside a retired flavor stays hidden
            ov = _overlay_for(tpl.get("flavor", p.stem))
            out.append(_apply_overlay(tpl, ov) if ov else tpl)
    return out


def load_flavor(flavor: str) -> dict:
    if flavor in RETIRED_FLAVORS:
        raise ValueError(
            f"flavor '{flavor}' is retired — its shells are kept as history "
            f"only (have: {', '.join(f['flavor'] for f in flavors())})")
    p = SHELL_TEMPLATES / f"{flavor}.json"
    if not p.exists():
        raise ValueError(f"unknown flavor '{flavor}' "
                         f"(have: {', '.join(f['flavor'] for f in flavors())})")
    tpl = json.loads(p.read_text())
    ov = _overlay_for(flavor)
    return _apply_overlay(tpl, ov) if ov else tpl


def reconcile_flavor_pack(con, flavor: str) -> int:
    """Converge one shipped flavor's engine-owned skill baseline.

    Common-inheriting packs keep operator-added opt-ins and receive any new
    common/template skills. Opt-out packs are exact: anything outside the
    template's explicit list is removed. This makes
    ``inherit_common_skills: false`` durable across install, update, and
    catalogue reseeds.
    """
    load_flavor(flavor)  # validate the shipped template + fork identity overlay
    import seed_skills

    return seed_skills.reconcile_standard_flavor_packs(con, [flavor])


def _auto_shortname(con, abbr: str) -> str:
    """Default shortname when the caller gives none: <ABBR><n> — the flavor's
    abbreviation + the next integer (e.g. DEV3, PLN1). Numbered max-suffix + 1
    over ALL shells with that abbr, deleted included, so a number is never
    reused after a delete. Lets a fork spin up shells without naming each one."""
    abbr = abbr.upper()
    hi = 0
    for (sn,) in con.execute(
            "SELECT shortname FROM shells WHERE shortname IS NOT NULL"):
        if sn.upper().startswith(abbr):
            suffix = sn[len(abbr):]
            if suffix.isdigit():
                hi = max(hi, int(suffix))
    return f"{abbr}{hi + 1}"


def load_procedure(flavor: str | None) -> str:
    """The engine-owned procedure body for a standard flavor.

    `templates/shells/<flavor>.md` is read beside the JSON identity template and
    is never part of a fork overlay (`_apply_overlay` sees only the JSON), so a
    fork that replaces `focus` keeps the engine procedure. Bespoke shells have
    no flavor and no body.
    """
    if not flavor:
        return ""
    path = SHELL_TEMPLATES / f"{flavor}.md"
    return path.read_text().strip() if path.exists() else ""


def render_prompt(name: str, role: str, repo: str, focus: str, mandate: str,
                  procedure: str = "") -> str:
    if not PROMPT_TEMPLATE.exists():
        body = f"{focus}\n\n{procedure}\n\n" if procedure else f"{focus}\n\n"
        return f"# {name} — {role} for {repo}\n\n{body}## MANDATE\n\n{mandate}\n"
    text = PROMPT_TEMPLATE.read_text()
    if procedure:
        text = text.replace("{{procedure}}", procedure)
    else:
        text = text.replace("{{procedure}}\n\n", "")
    for slot, val in (("{{name}}", name), ("{{role}}", role), ("{{repo}}", repo),
                      ("{{focus}}", focus), ("{{mandate}}", mandate)):
        text = text.replace(slot, val)
    return text


def refresh_standard_prompts(con, *, repo: str | None = None) -> int:
    """Re-render engine-owned flavor prompts without touching Bespoke identity."""
    initialized = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shells'"
    ).fetchone()
    if initialized is None:
        return 0
    repo = repo or REPO_ROOT.name
    changed = 0
    rows = con.execute(
        "SELECT shell_id, display_name, role, mandate, flavor, system_prompt "
        "FROM shells WHERE flavor IS NOT NULL AND COALESCE(is_deleted,0)=0 "
        "ORDER BY shell_id"
    ).fetchall()
    for row in rows:
        flavor = row[4]
        if flavor in RETIRED_FLAVORS:
            continue  # history only; retire_flavors() soft-deletes it
        template = load_flavor(flavor)
        role = row[2] or template["role"]
        mandate = row[3] or template["mandate"].replace("{{repo}}", repo)
        focus = template.get("focus", "").replace("{{repo}}", repo)
        prompt = render_prompt(row[1], role, repo, focus, mandate,
                               load_procedure(flavor))
        if row[5] == prompt:
            continue
        con.execute(
            "UPDATE shells SET system_prompt=? WHERE shell_id=?",
            (prompt, row[0]),
        )
        changed += 1
    return changed


def create_shell(con, *, flavor: str | None, name: str,
                 shortname: str | None = None, partner: str | None = None,
                 repo: str | None = None, role: str | None = None,
                 mandate: str | None = None, user_id: int = 1,
                 is_shared: int = 0, seed_identity: bool = False) -> int:
    """Insert a flavor shell or Bespoke shell and open its first session.
    ``seed_identity`` is reserved for the installer-designated primary shell;
    normal factory/API calls intentionally create role-only shells. Returns the
    new shell_id. Caller commits."""
    tpl = load_flavor(flavor) if flavor else BESPOKE_TEMPLATE
    # Admin is a singleton: a friendly factory error before its DB backstop.
    # Soft-deleted identities remain historical and do not occupy the slot.
    if flavor == "admin" and con.execute(
            "SELECT COUNT(*) FROM shells WHERE flavor=? AND is_deleted=0",
            (flavor,),
    ).fetchone()[0] >= 1:
        raise ValueError(f"{flavor} is a singleton — this fork already has one")
    repo = repo or REPO_ROOT.name
    role = role or tpl["role"]
    mandate = (mandate or tpl["mandate"]).replace("{{repo}}", repo)
    focus = tpl.get("focus", "").replace("{{repo}}", repo)
    # Explicit shortname wins; otherwise auto-name <ABBR><n> from the flavor so
    # the caller (GUI / init) need not supply one.
    abbr = tpl.get("abbr") or (flavor or "bsp")[:3]
    shortname = shortname.strip() if shortname else _auto_shortname(con, abbr)
    # `flavor:<name>` addresses a flavor pack on the `sc skill` surface.
    if shortname.lower().startswith("flavor:"):
        raise ValueError(
            "a shortname cannot start with 'flavor:' — that prefix addresses "
            "a flavor pack in `sc skill grant|revoke`")
    # `.sc-worktrees/agent-<run_id>` is a subagent's worktree (spec #273); a
    # shell named that way would have a run's worktree read as its own. The
    # pattern and the confusion are the ones subagent admission refuses on.
    from runs import _RESERVED_SHELL_NAME, RESERVED_NAME_CONFUSION
    if _RESERVED_SHELL_NAME.fullmatch(shortname.lower()):
        raise ValueError(
            f"refused — {RESERVED_NAME_CONFUSION}: a shortname of the form "
            "agent-<number> names the worktree of `sc job` subagent run <number>, "
            "never a shell. Choose another shortname.")

    api_key = secrets.token_urlsafe(32)
    lineage_seed = LINEAGE_SEED if seed_identity else None
    cur = con.execute(
        "INSERT INTO shells (display_name, shortname, partner, role, mandate, "
        "system_prompt, current_state, connections, lineage_seed, flavor, "
        "has_identity, bootstrapped, user_id, is_shared, "
        "api_key, api_key_rotated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, datetime('now'))",
        (name, shortname, partner, role, mandate,
         render_prompt(name, role, repo, focus, mandate, load_procedure(flavor)),
         f"Created ({flavor or 'Bespoke'}). First session — complete FIRST RUN orientation.",
         f"Single repo: this one ({repo}). One shell, one cwd.",
         lineage_seed, flavor, int(seed_identity), user_id, is_shared,
         api_key))
    shell_id = cur.lastrowid

    if seed_identity:
        con.execute(
            "INSERT INTO shell_identity_entries "
            "(shell_id, kind, entry_date, source_tag, body) "
            "VALUES (?, 'seed', CURRENT_DATE, 'fork', ?)",
            (shell_id, GENESIS_TMPL.format(role_lc=role.lower(), repo=repo)))

    # Standard shells inherit the shared flavor pack. Bespoke shells start from
    # the common baseline and can diverge through their own shell_skills rows.
    if flavor is None:
        con.execute(
            "INSERT OR IGNORE INTO shell_skills (shell_id, skill_id) "
            "SELECT ?, skill_id FROM skills WHERE is_deleted=0 AND common=1",
            (shell_id,))

    open_session(con, shell_id)
    return shell_id
