#!/usr/bin/env python3
"""Compose the boot artifact from live DB state.

Pure render: reads the chosen shell's identity, memory, projects, and skills
out of the DB and assembles one markdown document. The launcher
(`scripts/run.py`) dual-writes the result to `CLAUDE.md` + `AGENTS.md` at the
repo root — one compose, two outputs, consumed natively by Claude Code and the
AGENTS.md-reading harnesses (OpenCode, Goose, Crush).

Nothing here touches the harness; nothing here writes the DB.
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ENGINE / "templates" / "boot.md"
sys.path.insert(0, str(ENGINE / "scripts"))
import run_seat

# PROJECT vs ENGINE renders by repo position (`{{project_vs_engine}}` slot).
# A fork consumes the engine as a gitignored dependency; the SOURCE repo
# (origin basename in install.SOURCE_REPO_NAMES — the dogfood repo whose
# shells build subfloor itself) IS the engine and has no upstream. Same
# pipeline, described from each end — so source shells stop hunting for an
# upstream that is them, and fork shells keep the never-edit-engine rule.
PROJECT_VS_ENGINE_FORK = (
    "**Your project is this repo** — everything except `.super-coder/`.\n"
    "`.super-coder/` is the **Subfloor engine dependency**, not project source.\n"
    "Engine changes are authored upstream\n"
    "in subfloor (formerly super-coder) and delivered here by `./sc update`."
)
PROJECT_VS_ENGINE_SOURCE = (
    "**This repo IS the engine source — you are upstream.** `.super-coder/` is\n"
    "tracked here and is your work surface: engine changes land via branch → PR\n"
    "→ merge and reach forks through *their* `./sc update`.\n"
    "There is no upstream above you. Engine skills speak fork-language: where\n"
    "one says \"never edit `.super-coder/`\" or \"report it upstream\", author\n"
    "the fix here instead.\n"
    "After an engine change merges, sync with main, run `./sc update`, and\n"
    "restart your session to boot onto it.\n"
    "\n"
    "You are changing the engine you are running. Four standing consequences:\n"
    "\n"
    "1. **Your `./sc` runs the engine CODE of the MAIN CHECKOUT, not your\n"
    "   worktree.** The `floor:` line in ACTIVE SESSION reports that tree's\n"
    "   freshness; yours says nothing about it. Project PATHS differ: project\n"
    "   verbs (`sc test`, `sc context`, `sc job`) resolve from the worktree you\n"
    "   call them in, and a relative file argument from your current\n"
    "   directory.\n"
    "2. **Verify claims about engine code against the remote, not your\n"
    "   tree** — `git show origin/main:<path>`. A stale checkout answers\n"
    "   confidently.\n"
    "3. **Pull after every merge; reconcile before restarting.** A restart\n"
    "   kills live sessions, so the FnB owns that boundary.\n"
    "4. **Tracked engine source is your work surface; live instance state is\n"
    "   Admin-maintained.** Author source changes on a branch and use the named\n"
    "   maintenance procedure for any live-state cutover.\n"
)

def render_project_vs_engine(
    source_mode: bool, devkit_declared: bool, devkit_repair: bool = False
) -> str:
    """Render repo position; dev-tool state has one role-scoped owner below."""
    del devkit_declared, devkit_repair
    return PROJECT_VS_ENGINE_SOURCE if source_mode else PROJECT_VS_ENGINE_FORK


def render_data_boundaries(
    flavor: str | None,
    source_mode: bool,
    launch_mode: str,
    database_path: str | Path | None = None,
) -> str:
    """Render capability guidance without disclosing Admin internals to workers."""
    if launch_mode not in {"container", "host"}:
        raise ValueError(f"unsupported launch mode: {launch_mode}")

    if flavor == "admin":
        state = Path(database_path).resolve().parent if database_path else None
        state_text = f"`{state}`" if state else "unavailable — resolve before repair"
        source_note = (
            "- This source repository's tracked engine schema and migrations are "
            "project source; live instance state remains a separate maintenance target.\n"
            if source_mode
            else "- The fork application's data and schema remain outside Admin ownership "
            "unless the operator separately assigns them.\n"
        )
        api_note = render_api_unreachable_guidance(flavor, launch_mode)
        return (
            "## ENGINE MAINTENANCE\n\n"
            f"- **Engine floor:** `{ENGINE}`\n"
            f"- **Private instance state:** {state_text}\n"
            "- Use `sc mem` for normal identity, planning, document, and message work.\n"
            "- `sc sql` is read-only diagnosis. Mutations require the named stopped-runtime, "
            "exclusive-lease, backup, verification, and recovery procedure.\n"
            f"{source_note}"
            "- Load `engine_database` for storage, table, backup, rebuild, and repair details; "
            "load `engine_migrations`, `snapshot`, or `self_update` for that operation.\n"
            f"{api_note}"
        )

    if source_mode:
        return (
            "## DATA BOUNDARIES\n\n"
            "- Subfloor control-plane state is already wired to this shell; use `sc mem` "
            "and other granted `sc` commands. API failure does not grant a file fallback.\n"
            "- Engine maintenance variables are not given to this shell; the `floor:` "
            "line names the main checkout only so you can check its freshness. Reach "
            "live state through `sc mem`, never through the main checkout's files.\n"
            "- Tracked engine schema and migrations are project source. Edit them on a "
            "feature branch through the engine migration procedure; live instance state "
            "remains Admin-maintained.\n"
            "- An unrelated application's data and schema remain that product's concern.\n"
        )

    return (
        "## DATA BOUNDARIES\n\n"
        "- Subfloor control-plane state is an opaque service already wired to this shell; "
        "use `sc mem` and other granted `sc` commands. If the API is unavailable, surface "
        "it to the FnB and stop.\n"
        "- Change product data and schema through the fork's app code, migrations, declared "
        "dev-kit commands, and app database connection.\n"
        "- The Subfloor dependency is not project source. Engine maintenance variables "
        "are not given to this shell; the `floor:` line names the main checkout only "
        "so you can check its freshness. Reach engine state through `sc mem`.\n"
    )


DEV_TOOL_STATES = (
    "absent",
    "declared",
    "invalid",
    "ready",
    "failed",
    "stale",
    "advisory",
    "repair",
)
DEV_TOOL_HOOKS = ("deps", "test", "lint", "typecheck")
DEV_TOOL_RECOVERY = {
    "absent": "Add a tracked declaration only when the fork needs one.",
    "declared": "Run the exact configured hook to produce execution evidence.",
    "invalid": "Correct the named tracked input, then retry.",
    "ready": "Continue through the configured hook.",
    "failed": "Inspect retained evidence and retry the same supported surface.",
    "stale": "From the host run `sc launch`; use repair after a failed attempt.",
    "advisory": "Inspect the named evidence and submit a reviewed tracked remediation.",
    "repair": "Exit to the host, rerun `sc launch`, and require `ready`.",
}


def render_dev_tools(flavor: str | None, inventory: dict | None) -> str:
    """Render the exact fork tool/seat inventory for the roles that exercise it."""
    if flavor not in {"dev", "reviewer"}:
        return ""
    inventory = inventory or {
        "state": "absent",
        "checkout": "unavailable",
        "seat": "unavailable",
        "declaration": ".subfloor/dev-kit.json (absent)",
        "hooks": {},
        "sandbox": "absent",
        "provision": "absent",
        "evidence": ".sc-state/local/dev-kit/",
        "logs": ".sc-state/local/devkit-logs/",
        "baseline": {},
        "dev_port": "unavailable",
        "app_database": "unavailable",
    }
    state = inventory.get("state")
    if state not in DEV_TOOL_STATES:
        raise ValueError(f"unsupported dev-tool state: {state}")

    lines = [
        "## DEV TOOLS",
        "",
        f"- **Checkout:** `{inventory.get('checkout', 'unavailable')}`",
        f"- **Seat:** `{inventory.get('seat', 'unavailable')}`",
        f"- **Declaration:** {inventory.get('declaration', 'unavailable')}",
        f"- **State:** `{state}` — {inventory.get('detail') or DEV_TOOL_RECOVERY[state]}",
        "- **Hooks:**",
    ]
    hooks = inventory.get("hooks") or {}
    for name in DEV_TOOL_HOOKS:
        hook = hooks.get(name)
        if not hook:
            lines.append(f"  - `sc {name}` — unavailable (not declared)")
            continue
        status = hook.get("state", "unavailable")
        cwd = hook.get("cwd", "unavailable")
        executable = hook.get("executable", "unavailable")
        lines.append(
            f"  - `sc {name}` — {status}; cwd `{cwd}`; executable `{executable}`"
        )
    baseline = inventory.get("baseline") or {}
    baseline_text = ", ".join(
        f"`{name}` {status}" for name, status in sorted(baseline.items())
    ) or "unavailable"
    lines.extend(
        [
            f"- **Engine baseline:** {baseline_text}",
            f"- **Sandbox extension:** {inventory.get('sandbox', 'absent')}",
            f"- **Provisioning:** {inventory.get('provision', 'absent')}",
            f"- **Dev server:** {inventory.get('dev_port', 'unavailable')}",
            f"- **Browser seat:** {inventory.get('browser', 'absent')}",
            f"- **App database sidecar:** {inventory.get('app_database', 'unavailable')}",
            (
                f"- **Evidence:** "
                f"`{inventory.get('evidence', '.sc-state/local/dev-kit/')}`; "
                f"retained hook logs "
                f"`{inventory.get('logs', '.sc-state/local/devkit-logs/')}`; "
                "use `SC_DEVKIT_OUTPUT=full` for complete command output."
            ),
            f"- **Recovery:** {DEV_TOOL_RECOVERY[state]}",
        ]
    )
    return "\n".join(lines)


def render_execution_context(flavor: str | None, launch_mode: str) -> str:
    """Render the real execution seat without changing the shell's mandate."""
    if launch_mode not in {"container", "host"}:
        raise ValueError(f"unsupported launch mode: {launch_mode}")

    if launch_mode == "container":
        admin_note = ""
        if flavor == "admin":
            admin_note = (
                "\n\nThis is the contained Admin seat. Host-only engine "
                "recovery, root-checkout repair, and host process work require "
                "exiting this session and running `subfloor admin` from a host "
                "terminal."
            )
        return (
            "## EXECUTION CONTEXT\n\n"
            "You run **inside the sandbox container**; this repo is "
            "bind-mounted at its host path. The app the FnB watches in their "
            "browser is a separate host-supervised instance.\n\n"
            "- Run project dev servers in the sandbox on "
            "`0.0.0.0:$SC_DEV_PORT`; the published host URL is "
            "`http://127.0.0.1:$SC_DEV_PORT`.\n"
            "- Operate an existing host stack only through its supervisor "
            "(`pm2`, `systemd`, or `make`) — never start a competing process "
            "from this seat."
            f"{admin_note}"
        )

    admin_note = ""
    if flavor == "admin":
        admin_note = (
            "\n\nHost authority covers engine update, rollback, migration, "
            "root-checkout reconciliation, diagnosis, and recovery. Product "
            "feature work and product-runtime ownership stay with Dev and "
            "DevOps. The engine does not coordinate this seat with a container "
            "Admin session; the operator owns avoiding simultaneous use."
        )
    return (
        "## EXECUTION CONTEXT\n\n"
        "You run **directly on the host**. The host toolchain, network, "
        "creds, services, and files available to your user are in reach; use "
        "that authority only within this shell's mandate.\n\n"
        "- Run project dev servers on `$SC_DEV_PORT`, bound to `127.0.0.1` "
        "unless the task explicitly requires another interface.\n"
        "- Operate an existing process-supervised stack through its "
        "supervisor (`pm2`, `systemd`, or `make`) — never start a competing "
        "process."
        f"{admin_note}"
    )


def render_api_unreachable_guidance(
    flavor: str | None, launch_mode: str
) -> str:
    """Keep ordinary API failure ownership, with a host-Admin recovery branch."""
    if launch_mode not in {"container", "host"}:
        raise ValueError(f"unsupported launch mode: {launch_mode}")
    if flavor == "admin" and launch_mode == "host":
        return (
            "  If it reports \"API unreachable\", the host Admin boot remains "
            "valid. Diagnose with `sc health`, `sc logs`, and the read-only "
            "`sc sql` lane; restore the managed engine with `subfloor restart`. "
            "`sc mem` stays unavailable until the API returns — "
            "it never falls back to raw writes."
        )
    return (
        "  If it reports \"API unreachable\", the engine server is down — "
        "surface it to the FnB and stop; they restart it with `subfloor restart`."
    )


def _cell(v) -> str:
    s = (v or "").strip() if isinstance(v, str) else (v or "")
    return s if s else "—"


def render_identity(shell) -> str:
    return (
        "| | |\n"
        "|---|---|\n"
        f"| **Name** | {_cell(shell['display_name'])} |\n"
        f"| **Shortname** | {_cell(shell['shortname'])} |\n"
        f"| **Partner** | {_cell(shell['partner'])} |\n"
        f"| **Role** | {_cell(shell['role'])} |\n"
        f"| **Mandate** | {_cell(shell['mandate'])} |"
    )


def render_operator(user) -> str:
    return (
        "| | |\n"
        "|---|---|\n"
        f"| **user_id** | `{user['user_id']}` |\n"
        f"| **username** | {user['username']} |"
    )


def render_seed(con, shell_id: int) -> str:
    rows = con.execute(
        "SELECT entry_date, body FROM shell_identity_entries "
        "WHERE shell_id=? AND kind='seed' AND is_deleted=0 AND retired_at IS NULL "
        "ORDER BY entry_date, entry_id",
        (shell_id,),
    ).fetchall()
    if not rows:
        return "(none)"
    return "\n\n".join(f"### {r['entry_date']}\n{r['body']}" for r in rows)


def render_lns(con, shell_id: int) -> str:
    rows = con.execute(
        "SELECT body FROM shell_identity_entries "
        "WHERE shell_id=? AND kind='lns' AND is_deleted=0 AND retired_at IS NULL "
        "ORDER BY entry_date, entry_id",
        (shell_id,),
    ).fetchall()
    return "\n\n".join(r["body"] for r in rows) if rows else "(none)"


def render_projects(con, shell_id: int) -> str:
    rows = con.execute(
        "SELECT p.shortname, p.purpose, ps.role FROM projects p "
        "JOIN project_shells ps ON ps.project_id = p.project_id "
        "WHERE ps.shell_id=? AND ps.is_deleted=0 AND COALESCE(p.is_deleted,0)=0 "
        "ORDER BY p.shortname",
        (shell_id,),
    ).fetchall()
    if not rows:
        return "(none)"
    lines = []
    for r in rows:
        role = f" ({r['role']})" if r["role"] else ""
        lines.append(f"- {r['shortname']}{role}: {r['purpose'] or '(no purpose set)'}")
    return "\n".join(lines)


# WAKES names where seat timing lives; a seatless (Admin) boot keeps the
# one-sentence launch fallback instead.
SEAT_WAKE_POINTER = "When and how wakes reach you: SEAT."
SEATLESS_WAKE_FALLBACK = (
    "A shell with no SEAT section (Admin) goes by how it was launched: a\n"
    "session the FnB types into is a terminal seat; a chat the engine opened is a\n"
    "headless one."
)


def render_skills(con, shell_id: int, seat: str | None = None) -> str:
    """The boot's skill list: one launch's, so only its seat's skills."""
    seat_clause = " AND (s.seat IS NULL OR s.seat=?)" if seat else ""
    rows = con.execute(
        "SELECT s.name, s.description FROM skills s "
        "JOIN resolved_shell_skills ss ON ss.skill_id = s.skill_id "
        f"WHERE ss.shell_id=? AND s.is_deleted=0{seat_clause} ORDER BY s.name",
        (shell_id, seat) if seat else (shell_id,),
    ).fetchall()
    if not rows:
        return "(none)"
    # Each granted skill's full procedure is rendered to a flat file at
    # `.claude/skills/<slug>/SKILL.md` (see flat.render_skill_md), rebuilt at
    # every boot for whichever shell launches. Harnesses with a native skill
    # root list these themselves, but not every adapter declares one (vibe has
    # none), so the boot keeps a one-line description as the backstop and
    # states the path pattern once instead of per skill.
    lines = [
        "Skills granted to you, in addition to any your harness ships. Load "
        "one by reading `.claude/skills/<name>/SKILL.md` — a file read, never "
        "a DB query:",
        "",
    ]
    for r in rows:
        slug = r["name"].strip().lower().replace(" ", "-")
        desc = _skill_summary(r["description"])
        label = f"**{r['name']}**" if slug == r["name"] else f"**{r['name']}** (`{slug}`)"
        lines.append(f"- {label} — {desc}" if desc else f"- {label}")
    return "\n".join(lines)


SKILL_SUMMARY_CHARS = 200


def _skill_summary(description: "str | None") -> str:
    """First sentence of a skill description, capped for the boot listing."""
    line = (description or "").strip().splitlines()[0] if (description or "").strip() else ""
    line = line.partition(". ")[0].rstrip(".")
    if len(line) > SKILL_SUMMARY_CHARS:
        line = line[:SKILL_SUMMARY_CHARS].rsplit(" ", 1)[0] + "…"
    return line


def render_api(port: "int | None", api_key: "str | None") -> str:
    if port is None or not api_key:
        return (
            "(API not configured — surface this to the FnB/Admin; ordinary "
            "shells have no file fallback)"
        )
    return (
        f"- **Base URL:** `http://127.0.0.1:{port}`\n\n"
        "Write through `sc mem`; it is already wired to this launched shell."
    )


# L&S writes since the last curation sweep that trip the STATUS advisory.
# Five, replayed against a real shell's write order, catches both of its large
# clusters at or before full formation. Three fires twice as often and sees
# clusters at two members, where a merge is usually wrong — two statements of a
# rule are often legitimately two rules; three is where a pattern becomes
# distinguishable from coincidence.
LNS_CURATION_DUE = 5


def fetch_counts(con, shell_id: int) -> dict:
    def one(q, params=None):
        return con.execute(q, params if params is not None else (shell_id,)).fetchone()[0]
    flag_columns = {row[1] for row in con.execute("PRAGMA table_info(flags)")}
    runtime_filter = (
        " AND COALESCE(blocks_runtime,1)=1"
        if "blocks_runtime" in flag_columns
        else ""
    )
    return {
        "seed": one("SELECT COUNT(*) FROM shell_identity_entries WHERE shell_id=? AND kind='seed' AND is_deleted=0 AND retired_at IS NULL"),
        "lns": one("SELECT COUNT(*) FROM shell_identity_entries WHERE shell_id=? AND kind='lns' AND is_deleted=0 AND retired_at IS NULL"),
        # Display-only: the cost of the section is in CHARACTERS, and the count
        # cap is structurally blind to it. Not a threshold — the per-entry
        # length cap bounds the total by construction (20 x 500), so this is
        # cheap awareness, nothing to watch.
        "lns_chars": one(
            "SELECT COALESCE(SUM(LENGTH(body)),0) FROM shell_identity_entries "
            "WHERE shell_id=? AND kind='lns' AND is_deleted=0 AND retired_at IS NULL"),
        # The one threshold. Counts writes, not retirements: curating AT the cap
        # net-added chars at constant count, so any signal that resets on "a
        # retirement happened" is gameable by the behaviour already observed.
        # A NULL stamp (never swept) makes every entry count — correct, that
        # shell is genuinely uncurated. Strictly `>`, at the whole-second
        # granularity both sides share: the merged entries a sweep writes just
        # before stamping must NOT count against the next interval, or a sweep
        # would re-arm its own advisory and never converge.
        "lns_since_curation": one(
            "SELECT COUNT(*) FROM shell_identity_entries "
            "WHERE shell_id=? AND kind='lns' AND is_deleted=0 AND retired_at IS NULL "
            "  AND created_at > COALESCE("
            "        (SELECT lns_curated_at FROM shells WHERE shell_id=?), '')",
            (shell_id, shell_id)),
        "flags": one(
            "SELECT COUNT(*) FROM flags WHERE shell_id=? AND resolved=0 "
            "AND is_deleted=0" + runtime_filter
        ),
        "unread": one("SELECT COUNT(*) FROM shell_messages WHERE to_shell_id=? AND read_at IS NULL"),
    }


def render_lns_status(counts: dict) -> str:
    """The L&S STATUS line — count, size, and the curation advisory.

    Advisory, never an ABORT: hard rejection is right for a single write with
    an obvious remedy (shorten it), wrong for "go do a curation pass," which is
    work, not a correction. Same shape as the Inbox line — a cheap DB-derived
    count plus a conditional that fires a skill only when evidence says so.
    """
    kchars = f"{counts['lns_chars'] / 1000:.1f}k chars"
    line = f"{counts['lns']}/20 · {kchars}"
    since = counts["lns_since_curation"]
    if since >= LNS_CURATION_DUE:
        return f"{line} · {since} since curation — curation due (`curate` skill)"
    return line


def render_target_freshness(
    floor_note: "str | None",
    work_repo_note: "str | None",
) -> list[str]:
    """Keep live-floor and declared-work evidence visibly independent."""
    lines: list[str] = []
    if floor_note:
        lines.append(f"- floor: {floor_note}")
    if work_repo_note:
        lines.append(f"- work repo: {work_repo_note}")
    return lines


def compose_boot(con: sqlite3.Connection, shell, user, session_id: str,
                 archive_id: int, work_dir: "Path | None" = None,
                 sync_note: "str | None" = None,
                 floor_note: "str | None" = None,
                 work_repo_note: "str | None" = None,
                 api_key: "str | None" = None,
                 api_port: "int | None" = None,
                 source_mode: bool = False,
                 devkit_declared: bool = False,
                 devkit_repair: bool = False,
                 dev_tools: "dict | None" = None,
                 launch_mode: str = "container",
                 seat: str | None = None,
                 conversion: dict | None = None) -> str:
    """Assemble the full boot markdown for `shell`, driven by `user`.

    work_dir, when set, is the shell's effective working directory (dev-shell
    worktree). Its path is surfaced in ACTIVE SESSION so the shell knows it
    operates from a worktree rather than the repo root. sync_note is the
    launcher's worktree-drift status (run.sync_worktree) — surfaced alongside
    so a stale or divergent worktree is ambient knowledge, not something the
    shell must remember to check. floor_note is run.main_checkout_note — the
    MAIN CHECKOUT's drift, which is a different tree from the shell's worktree
    and the one every `./sc` resolves the engine from; it renders for EVERY
    shell including admin at the repo root, because admin maintains main and was
    previously the only shell given no drift line at all. work_repo_note is the
    independently projected, never-mutated declared work surface; it must not
    inherit the substrate or floor result. source_mode flips
    PROJECT vs ENGINE to the
    source-repo variant (caller decides via install.is_source_repo() — compose
    stays a pure render, no git). devkit_declared is the caller's observation
    of `.subfloor/dev-kit.json` in the exact checkout receiving this boot.
    """
    template = TEMPLATE_PATH.read_text().rstrip()
    flavor = (shell["flavor"] if "flavor" in shell.keys() else None)
    template = template.replace(
        "{{project_vs_engine}}",
        render_project_vs_engine(source_mode, devkit_declared, devkit_repair))
    database_row = con.execute("PRAGMA database_list").fetchone()
    database_path = database_row[2] if database_row and database_row[2] else None
    template = template.replace(
        "{{data_boundaries}}",
        render_data_boundaries(
            flavor, source_mode, launch_mode, database_path=database_path
        ),
    )
    template = template.replace(
        "{{execution_context}}", render_execution_context(flavor, launch_mode)
    )
    seat_block = run_seat.boot_block(flavor, seat, conversion)
    if seat_block:
        template = template.replace("{{seat}}", seat_block + "\n\n---")
        template = template.replace("{{wake_seat}}", SEAT_WAKE_POINTER)
    else:
        template = template.replace("{{seat}}\n\n", "")
        template = template.replace("{{wake_seat}}", SEATLESS_WAKE_FALLBACK)
    dev_tools_block = render_dev_tools(flavor, dev_tools)
    if dev_tools_block:
        template = template.replace("{{dev_tools}}", dev_tools_block)
    else:
        template = template.replace("\n{{dev_tools}}\n", "\n")
    shell_id = shell["shell_id"]
    counts = fetch_counts(con, shell_id)

    system_prompt = (shell["system_prompt"] or "").strip().replace("<self>", str(shell_id))
    current_state = (shell["current_state"] or "(none)").strip()

    # Orientation state: has this shell run first-run bootstrap? Drives the
    # FIRST RUN prompt.
    bootstrapped = con.execute(
        "SELECT bootstrapped FROM shells WHERE shell_id=?", (shell_id,)).fetchone()[0]
    ingested = con.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    first_run = []
    if not bootstrapped:
        prompt = (
            "You have not oriented in this repo yet. Before other work: "
            "(1) read the repo — its README and docs, then grep and direct "
            "reads where you need detail; (2) read yourself — seed, mandate, and role "
            "above; (3) skim the plan — `sc mem get roadmap` and "
            "`sc mem get flags`; (4) replace the install placeholder with "
            "`sc mem state \"…\"`, then mark yourself oriented with "
            "`sc mem oriented`.")
        first_run = ["## FIRST RUN", "", prompt, "", "---", ""]

    active_session = [
        f"- shell_id: `{shell_id}`",
        f"- display_name: `{shell['display_name']}`",
        f"- shortname: `{shell['shortname']}`",
        f"- session_id: `{session_id}`",
        f"- archive_id: `{archive_id}`",
    ]
    if work_dir is not None:
        active_session.append(
            f"- worktree: `{work_dir}` (your cwd — branch and commit from here)")
        if sync_note:
            active_session.append(f"- sync: {sync_note}")
    elif shell["flavor"] == "admin":
        active_session.append(
            "- working dir: repo root, branch `main` — you maintain main "
            "directly (the only shell that does; every other shell works "
            "from a worktree and lands changes via PRs)")
    # The engine floor is a DIFFERENT tree from the shell's cwd, so it is
    # reported unconditionally — a worktree can be current while the tree its
    # ./sc resolves from is stale, and admin (repo root) got no drift line here
    # at all before this.
    active_session.extend(render_target_freshness(floor_note, work_repo_note))

    parts = [
        template,
        "",
        "## ACTIVE SESSION", "",
        *active_session,
        "", "---", "",
        *first_run,
        "## OPERATOR", "", render_operator(user),
        "", "---", "",
        "## IDENTITY", "", render_identity(shell),
        "", "---", "",
        "## SYSTEM PROMPT", "", system_prompt,
        "", "---", "",
        "## CURRENT STATE", "", current_state,
        "", "---", "",
        "## SEED", "", render_seed(con, shell_id),
        "", "---", "",
        "## LESSONS & STANCES", "", render_lns(con, shell_id),
        "", "---", "",
        "## ACTIVE PROJECTS", "", render_projects(con, shell_id),
        "", "---", "",
        "## SKILLS", "", render_skills(
            con, shell_id, None if flavor == "admin" else seat),
        "", "---", "",
        "## API", "", render_api(api_port, api_key),
        "", "---", "",
        "## STATUS", "",
        f"- **Session:** {session_id}",
        f"- **Seed:** {counts['seed']}",
        f"- **L&S:** {render_lns_status(counts)}",
        f"- **Flags:** {counts['flags']} open",
        f"- **Inbox:** {counts['unread']} unread — `sc mem message check` to surface.",
        f"- **Docs:** {ingested} ingested",
        "",
    ]
    return "\n".join(parts)
