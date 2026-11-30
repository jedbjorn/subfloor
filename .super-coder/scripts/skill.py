#!/usr/bin/env python3
"""`./sc skill` — the explicit write surface for the skill catalogue (#237).

Skill grants used to live only as raw SQL blocks, where a grant whose skill
name didn't resolve was a SILENT no-op (`INSERT ... SELECT` over zero rows,
#253). This surface makes the
lifecycle first-class and loud: unknown skill or shell names are hard
errors, engine skills refuse `rm` (the seed would just resurrect them),
and every supported mutation persists the local snapshot and projections.
Naming a standard shell targets its shared flavor pack; naming a Bespoke shell
targets only that shell; `flavor:<name>` targets a flavor pack directly, with
or without a member shell.

A draft's frontmatter values are read as YAML scalars: a quoted description
(`description: "Probe for Spec #116"`) is stored without its quotes. A bare
value is still taken whole. The stored description is one stripped line, and
every managed projection renders exactly that string, quoted where a YAML
reader needs it.

An optional `seat: gui|tui` marks a skill usable in only one launch seat; the
boot list and harness skill roots then omit it in the other seat. Grants are
unaffected. A later `put` without the key clears the tag.

The lane is chosen by identity, not by whether the DB happens to open. A
launched shell (it carries SC_API_TOKEN) always goes through the authenticated
`/_sc/skills/*` routes on the review API, which run the same validation and
persistence ladder server-side; the API is the single writer the control plane
advertises, so a shell never writes the DB behind it. A caller without a token
(the host operator, Admin maintenance, install) opens the DB directly and
enforces `require_planner` before `put`. Both lanes share
`cmd_*_api` and the `_*_spec` helpers, and every verb rides the fallback —
including retire/unretire, whose retire list is instance-local state the API
host writes exactly as the local CLI would. Nothing here resolves the private
DB path at import time: that resolution fails on a container seat,
so it happens inside `connect()` where the fallback can catch it (#1493).

Engine catalogue rows are authored as assets + `./sc seed-skills`. Fork-local
rows are DB-canonical and enter through `put --file`; the input file remains a
draft and is never copied into managed engine assets.

ENGINE skills can't be `rm`'d (the seed resurrects them on every update) —
they retire via the fork retire list instead (#238): `retire` writes the
name to `.sc-state/local/skills_retired.json` (gitignored, instance-local —
`sc artifact-mode path skills-retired` prints it) and flips the row to
is_deleted=1, which every surface already filters on.
The list is re-applied after every seed sync/heal/rebuild, so it rides
`./sc update` the same way flavor overlays do. Grant rows stay in place
(inert) so `unretire` restores who-had-what.

Usage:
    ./sc skill list                        catalogue: origin, common, seat, grants
    ./sc skill put --file <SKILL.md>       create/update a DB-canonical LOCAL skill
    ./sc skill grant  <name> <target>...   grant to a shell's pack or flavor:<name>
    ./sc skill revoke <name> <target>...   revoke from a shell's pack or flavor:<name>
    ./sc skill rm     <name>               soft-delete a LOCAL skill + revoke all grants
    ./sc skill retire   <name>             retire an ENGINE skill fork-wide (durable)
    ./sc skill unretire <name>             restore a retired engine skill (+ its grants)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_policy
import db_driver
import instance_state
import mem
import project_root
import render as render_mod
import seed_skills
import skill_frontmatter
import skill_projection
import snapshot

ENGINE = Path(__file__).resolve().parents[1]
DB_PATH: Path | None = None  # resolved in connect(); tests pin it
MAX_SKILL_FILE_BYTES = 128 * 1024
LOCAL_FRONTMATTER_FIELDS = {"name", "description", "category", "command", "common", "seat"}


def connect():
    """Open the live DB; raises InstanceStateError/OSError where it is unreachable."""
    db_path = DB_PATH if DB_PATH is not None else instance_state.active_database_path(ENGINE)
    if not db_path.exists() or not db_path.stat().st_size:
        sys.exit("sc skill: no live DB — run `./sc rebuild` (or `./sc launch`) first.")
    return db_driver.connect(db_path)


API_DOWN_CONFUSION = (
    "sc skill: refused — a launched shell writes skills only through the "
    "engine API, which is unreachable, and a direct DB write would land "
    "behind the API every other shell reads (a write believed delivered that "
    "the control plane never saw)."
)
# The confusion a non-Planner skill mutation would cause, named first in every
# Planner refusal (Feature #91 D7/E2); server._resolve_planner_shell says the same.
PLANNER_CURATION_CONFUSION = (
    "the skill catalogue is DB-canonical and Planner-curated "
    "(fork_skill_design)"
)


def _shell_api_enabled() -> bool:
    """True when the caller is a launched shell and must go through the API.

    Keyed off the API token alone: a host operator or Admin maintenance seat
    running `sc` with no token takes the direct-DB path.
    """
    if not mem.SC_API_TOKEN:
        return False
    mem._PROG = "skill"
    mem._require_api()
    return True


def _route(local, remote):
    """Run a verb through the API for a launched shell, locally otherwise.

    A shell token means the API lane, with no direct-DB fallback: the API is
    the single writer, and a local write from a shell is the split-brain the
    lane exists to prevent. If the API is down the verb is refused with that
    confusion named, the same posture as `sc mem`. Without a token the caller
    is the host operator or engine maintenance and uses the local DB.
    """
    if _shell_api_enabled():
        try:
            return remote()
        except SystemExit as exc:
            if "API unreachable" in str(exc):
                sys.exit(f"{API_DOWN_CONFUSION}\n  {exc}\n"
                         "  Retry once the engine API is back (`sc health`).")
            raise
    with instance_state.native_database_access(ENGINE, command="skill"):
        con = connect()
        try:
            return local(con)
        finally:
            con.close()


def require_planner(con) -> int:
    """Resolve the launched shell token locally and require Planner flavor."""
    if not mem.SC_API_TOKEN:
        sys.exit(
            f"sc skill: {PLANNER_CURATION_CONFUSION}, so `put` requires a "
            "launched Planner shell; no shell token is present"
        )
    row = con.execute(
        "SELECT shell_id, shortname, flavor FROM shells WHERE api_key=? "
        "AND COALESCE(is_deleted,0)=0",
        (mem.SC_API_TOKEN,),
    ).fetchone()
    if row is None:
        sys.exit(f"sc skill: {PLANNER_CURATION_CONFUSION}; `put` shell token "
                 "does not resolve to an active shell")
    if row[2] != "planner":
        label = row[1] or row[0]
        sys.exit(
            f"sc skill: {PLANNER_CURATION_CONFUSION}; `put` is Planner-owned, "
            f"and shell {label} has flavor {row[2] or 'bespoke'}"
        )
    return int(row[0])


def resolve_shell(con, ref: str) -> tuple[int, str]:
    """A shell by id or shortname → (shell_id, label). Loud on a miss."""
    if ref.isdigit():
        row = con.execute(
            "SELECT shell_id, COALESCE(shortname, display_name, shell_id) FROM shells "
            "WHERE shell_id=? AND COALESCE(is_deleted,0)=0", (int(ref),)).fetchone()
    else:
        row = con.execute(
            "SELECT shell_id, shortname FROM shells "
            "WHERE shortname=? COLLATE NOCASE AND COALESCE(is_deleted,0)=0",
            (ref,)).fetchone()
    if row:
        return row[0], str(row[1])
    have = con.execute(
        "SELECT shell_id, COALESCE(shortname, display_name, '?') FROM shells "
        "WHERE COALESCE(is_deleted,0)=0 ORDER BY shell_id").fetchall()
    sys.exit(f"sc skill: no shell '{ref}' — have: "
             + ", ".join(f"{i} ({n})" for i, n in have))


FLAVOR_REF_PREFIX = "flavor:"


def known_flavors(con) -> list[str]:
    """Every addressable flavor: templates, live shells, and existing packs."""
    import shell_factory

    names = {t.get("flavor") for t in shell_factory.flavors()}
    names.update(r[0] for r in con.execute(
        "SELECT DISTINCT flavor FROM shells WHERE flavor IS NOT NULL"))
    names.update(r[0] for r in con.execute(
        "SELECT DISTINCT flavor FROM flavor_skills"))
    return sorted(name for name in names if name)


def resolve_flavor(con, ref: str) -> str:
    """`flavor:<name>` → the flavor name. Loud on an unknown flavor.

    A shell whose shortname is literally the ref (shell creation accepted the
    `flavor:` prefix before it was reserved) makes the ref ambiguous; it is
    refused rather than silently retargeted from that shell to the pack.
    """
    name = ref[len(FLAVOR_REF_PREFIX):].strip()
    clash = con.execute(
        "SELECT shell_id, shortname FROM shells "
        "WHERE shortname=? COLLATE NOCASE AND COALESCE(is_deleted,0)=0",
        (ref,)).fetchone()
    if clash:
        sys.exit(
            f"sc skill: '{ref}' is ambiguous — it names both the '{name}' "
            f"flavor pack and shell {clash[0]} (shortname '{clash[1]}'). "
            f"Address the shell by its id ({clash[0]}), or rename the shell "
            "to address the flavor pack.")
    have = known_flavors(con)
    if name in have:
        return name
    sys.exit(f"sc skill: no flavor '{name}' — have: "
             + ", ".join(f"{FLAVOR_REF_PREFIX}{flavor}" for flavor in have))


def set_flavor_grant(con, flavor: str, skill_id: int,
                     granted: bool) -> tuple[int, str]:
    """Mutate one flavor pack and return (rowcount, scope label)."""
    if granted:
        cur = con.execute(
            "INSERT OR IGNORE INTO flavor_skills (flavor, skill_id) "
            "VALUES (?, ?)", (flavor, skill_id))
    else:
        cur = con.execute(
            "DELETE FROM flavor_skills WHERE flavor=? AND skill_id=?",
            (flavor, skill_id))
    return cur.rowcount, f"{flavor} flavor"


def apply_grants(con, skill_id: int, refs: list[str], granted: bool):
    """Apply one grant/revoke to every ref (a shell or `flavor:<name>`).

    Every ref resolves before any row changes, so one bad ref refuses the
    whole call. Returns ([(scope, changed, ref)], reconcile) where `reconcile`
    converges the skill mirrors of every shell the change reaches.
    """
    targets = [
        ("flavor", resolve_flavor(con, ref), ref)
        if ref.lower().startswith(FLAVOR_REF_PREFIX)
        else ("shell", resolve_shell(con, ref), ref)
        for ref in refs
    ]
    rows: list[tuple[str, bool, str]] = []
    shell_ids: list[int] = []
    flavors: list[str] = []
    for kind, target, ref in targets:
        if kind == "flavor":
            flavors.append(target)
            changed, scope = set_flavor_grant(con, target, skill_id, granted)
        else:
            shell_id, label = target
            shell_ids.append(shell_id)
            changed, scope = set_target_grant(
                con, shell_id, label, skill_id, granted)
        rows.append((scope, bool(changed), ref))

    def reconcile():
        skill_projection.reconcile_assignment_targets(con, shell_ids)
        skill_projection.reconcile_flavors(con, flavors)

    return rows, reconcile


def set_target_grant(con, shell_id: int, label: str, skill_id: int,
                     granted: bool) -> tuple[int, str]:
    """Mutate the owning pack for a shell and return (rowcount, scope label)."""
    flavor = con.execute(
        "SELECT flavor FROM shells WHERE shell_id=?", (shell_id,)).fetchone()[0]
    if flavor is not None:
        return set_flavor_grant(con, flavor, skill_id, granted)
    if granted:
        cur = con.execute(
            "INSERT OR IGNORE INTO shell_skills (shell_id, skill_id) VALUES (?, ?)",
            (shell_id, skill_id))
    else:
        cur = con.execute(
            "DELETE FROM shell_skills WHERE shell_id=? AND skill_id=?",
            (shell_id, skill_id))
    return cur.rowcount, f"Bespoke {label}"


def grant_scopes(con, skill_id: int) -> list[str]:
    rows = con.execute(
        "SELECT 'flavor:' || flavor AS scope "
        "FROM flavor_skills WHERE skill_id=? "
        "UNION ALL "
        "SELECT 'shell:' || COALESCE(sh.shortname, sh.display_name, sh.shell_id) "
        "FROM shell_skills ss JOIN shells sh ON sh.shell_id=ss.shell_id "
        "WHERE ss.skill_id=? AND sh.flavor IS NULL "
        "AND COALESCE(sh.is_deleted,0)=0 ORDER BY scope",
        (skill_id, skill_id)).fetchall()
    return [r[0] for r in rows]


def grant_count(con, skill_id: int) -> int:
    return con.execute(
        "SELECT (SELECT COUNT(*) FROM flavor_skills WHERE skill_id=?) + "
        "(SELECT COUNT(*) FROM shell_skills ss "
        " JOIN shells sh ON sh.shell_id=ss.shell_id "
        " WHERE ss.skill_id=? AND sh.flavor IS NULL)",
        (skill_id, skill_id)).fetchone()[0]


def resolve_skill(con, name: str) -> int:
    """A live skill row by name. Loud on a miss — the silent-no-op killer."""
    row = con.execute(
        "SELECT skill_id, is_deleted FROM skills WHERE name=?", (name,)).fetchone()
    if row and not row[1]:
        return row[0]
    if row and name in seed_skills.retired_skill_names():
        sys.exit(f"sc skill: '{name}' is retired on this fork "
                 f"(.sc-state/skills_retired.json) — `./sc skill unretire {name}` "
                 "to restore it.")
    if row:
        sys.exit(
            f"sc skill: '{name}' is soft-deleted — restore it with "
            f"`./sc skill put --file <{name}-SKILL.md>`"
        )
    sys.exit(
        f"sc skill: no skill '{name}' in the live DB — create a fork-local skill "
        "with `./sc skill put --file <SKILL.md>`"
    )


def _persist_snapshot(con) -> None:
    snapshot.persist_instance(con)


def _persist_render(con) -> None:
    render_mod.persist_visibility(con)


def _persist_mutation(con, action: str, reconcile) -> None:
    """Persist each post-commit layer and report exact partial durability."""
    try:
        with artifact_policy.content_write_lock():
            try:
                _persist_snapshot(con)
            except Exception as exc:  # noqa: BLE001 — report failed layer
                sys.exit(
                    f"sc skill: {action} committed in the DB, but snapshot "
                    f"persistence failed: {exc}. Flat render and skill projection "
                    "were not attempted; fix the named failure, then retry the "
                    "same `sc skill` command."
                )

            try:
                _persist_render(con)
            except Exception as exc:  # noqa: BLE001 — report failed layer
                sys.exit(
                    f"sc skill: {action} committed in the DB and snapshot, but flat "
                    f"render persistence failed: {exc}. Skill projection was not "
                    "attempted; fix the named failure, then retry the same `sc skill` "
                    "command."
                )
    except Exception as exc:  # noqa: BLE001 — lock/filesystem implementations vary
        sys.exit(
            f"sc skill: {action} committed in the DB, but the snapshot/render "
            f"serialization lock failed before persistence: {exc}. Snapshot, flat "
            "render, and skill projection were not attempted; fix the named failure, "
            "then retry the same `sc skill` command."
        )

    try:
        reconcile()
    except Exception as exc:  # noqa: BLE001 — projection adapters vary by harness
        sys.exit(
            f"sc skill: {action} committed in the DB, snapshot, and flat render, "
            f"but skill projection failed: {exc}. Fix the named path, then retry "
            "the same `sc skill` command."
        )
    print("persist: DB + snapshot + flat render + skill projections reconciled")


class DraftValidationError(ValueError):
    """One frontmatter/body rule failed — message is client-displayable."""


class SkillConflictError(ValueError):
    """The requested skill mutation violates an engine/fork boundary rule."""


def parse_local_skill_spec(text: str) -> dict:
    """Validate frontmatter + body text and return the skill row spec.

    Raises DraftValidationError with a client-readable message on any rule
    failure. Shared by the CLI file path and the API JSON-content path so both
    lanes enforce the identical contract.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise DraftValidationError("draft must start with YAML frontmatter")
    try:
        boundary = next(
            index
            for index, line in enumerate(lines[1:], start=1)
            if line.strip() == "---"
        )
    except StopIteration:
        raise DraftValidationError("draft has no closing frontmatter delimiter")

    meta: dict[str, str] = {}
    for line in lines[1:boundary]:
        if not line.strip():
            continue
        if ":" not in line:
            raise DraftValidationError(f"invalid frontmatter line: {line!r}")
        key, raw_value = line.split(":", 1)
        key = key.strip()
        value = skill_frontmatter.parse_scalar(raw_value)
        if key not in LOCAL_FRONTMATTER_FIELDS:
            raise DraftValidationError(f"unsupported frontmatter field {key!r}")
        if key in meta:
            raise DraftValidationError(f"duplicate frontmatter field {key!r}")
        meta[key] = value

    name = meta.get("name", "")
    description = meta.get("description", "").strip()
    if not name or not seed_skills.SKILL_NAME_RE.fullmatch(name) or len(name) > 64:
        raise DraftValidationError(
            "frontmatter `name` must be 1-64 lowercase letters, "
            "digits, or underscores and start with a letter"
        )
    if not description or "\n" in description or "\r" in description:
        raise DraftValidationError(
            "frontmatter `description` must be a non-empty line"
        )

    common_value = meta.get("common", "false").lower()
    if common_value not in {"false", "0", "no"}:
        if common_value in {"true", "1", "yes"}:
            raise DraftValidationError(
                "fork-local skills must use `common: false`; assign "
                "them explicitly with `sc skill grant`"
            )
        raise DraftValidationError("frontmatter `common` must be true or false")

    seat = meta.get("seat") or None
    if seat not in seed_skills.SKILL_SEATS:
        raise DraftValidationError(
            f"frontmatter `seat` must be gui or tui (or absent for both seats); "
            f"got {seat!r}"
        )

    body = "\n".join(lines[boundary + 1:]).strip()
    if not body:
        raise DraftValidationError("draft must include a non-empty procedure body")
    spec = {
        "name": name,
        "description": description,
        "common": 0,
        "content": body,
        # Unlike category/command, an absent seat clears: a stale tag would
        # hide the skill from a whole seat.
        "seat": seat,
    }
    # The managed projection renders name + description only, so an omitted
    # `category`/`command` means "keep the stored value" rather than clear it
    # (#1655); an explicit empty value still clears.
    for key in ("category", "command"):
        if key in meta:
            spec[key] = meta[key] or None
    return spec


def parse_local_skill_file(path: Path) -> dict:
    """Read a draft from disk and hand its body to the shared validator."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        sys.exit(f"sc skill: cannot read draft {path}: {exc}")
    if len(raw) > MAX_SKILL_FILE_BYTES:
        sys.exit(
            f"sc skill: draft {path} is {len(raw)} bytes; maximum is "
            f"{MAX_SKILL_FILE_BYTES} bytes"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        sys.exit(f"sc skill: draft {path} must be UTF-8: {exc}")
    try:
        return parse_local_skill_spec(text)
    except DraftValidationError as exc:
        sys.exit(f"sc skill: draft {path}: {exc}")


def annotate_catalogue(rows: list[dict]) -> list[dict]:
    """Stamp each row with its engine/local origin and fork retire state.

    Runs where the seed and the instance retire list are readable — the local
    lane and the API host — so a launched seat's `list` never touches private
    state itself (#1493).
    """
    engine = set(seed_skills.seeded_skill_names())
    retired = set(seed_skills.retired_skill_names())
    for row in rows:
        row["origin"] = "engine" if row["name"] in engine else "local"
        row["retired"] = bool(row["is_deleted"]) and row["name"] in retired
    return rows


def print_catalogue(rows: list[dict]) -> int:
    if not rows:
        print("(no skills)")
        return 0
    w = max(len(row["name"]) for row in rows)
    cw = max(len(row.get("category") or "-") for row in rows)
    for row in rows:
        name = row["name"]
        common = row["common"]
        deleted = row["is_deleted"]
        origin = "engine" if row.get("origin") == "engine" else "local "
        tag = "common" if common else "opt-in"
        seat = row.get("seat") or "both"
        category = row.get("category") or "-"
        dead = ("  [retired]" if row.get("retired") else "  [deleted]") if deleted else ""
        scopes = ", ".join(row.get("grant_scopes") or []) or "(ungranted)"
        print(f"{name:<{w}}  {origin}  {tag}  {seat:<4}  {category:<{cw}}  → {scopes}{dead}")
    return 0


def cmd_list(con) -> int:
    rows = [dict(row) for row in con.execute(
        "SELECT s.skill_id, s.name, s.description, s.category, s.common, "
        "s.seat, s.is_deleted FROM skills s ORDER BY s.is_deleted, s.name").fetchall()]
    for row in rows:
        row["grant_scopes"] = grant_scopes(con, row["skill_id"])
    return print_catalogue(annotate_catalogue(rows))


def cmd_list_api() -> int:
    return print_catalogue(mem._api("GET", "/_sc/skills").get("skills") or [])


def cmd_put_api(path: Path) -> int:
    """`sc skill put` over the API lane; parses the draft locally first."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        sys.exit(f"sc skill: cannot read draft {path}: {exc}")
    if len(raw) > MAX_SKILL_FILE_BYTES:
        sys.exit(
            f"sc skill: draft {path} is {len(raw)} bytes; maximum is "
            f"{MAX_SKILL_FILE_BYTES} bytes"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        sys.exit(f"sc skill: draft {path} must be UTF-8: {exc}")
    try:
        spec = parse_local_skill_spec(text)
    except DraftValidationError as exc:
        sys.exit(f"sc skill: draft {path}: {exc}")
    result = mem._api(
        "POST", "/_sc/skills/put", {"content": text}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT
    )
    print(f"put: {result['name']} {result['verb']} (via engine API); "
          "grants unchanged")
    return 0


def cmd_grant_api(name: str, shell_refs: list[str]) -> int:
    result = mem._api(
        "POST", "/_sc/skills/grant",
        {"name": name, "shells": shell_refs}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT,
    )
    for row in result.get("results") or []:
        suffix = "" if row["changed"] else "  (already granted)"
        print(f"grant: {result['name']} → {row['scope']}{suffix}")
    print(f"(via engine API — {len(result.get('results') or [])} target(s))")
    return 0


def cmd_revoke_api(name: str, shell_refs: list[str]) -> int:
    result = mem._api(
        "POST", "/_sc/skills/revoke",
        {"name": name, "shells": shell_refs}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT,
    )
    for row in result.get("results") or []:
        suffix = "" if row["changed"] else "  (was not granted)"
        print(f"revoke: {result['name']} ⇸ {row['scope']}{suffix}")
    print(f"(via engine API — {len(result.get('results') or [])} target(s))")
    return 0


def cmd_rm_api(name: str) -> int:
    result = mem._api(
        "POST", "/_sc/skills/rm", {"name": name}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT
    )
    suffix = " (already removed; persistence reconciled)" if result.get(
        "already_removed") else ""
    print(
        f"rm: {result['name']} soft-deleted, {result['revoked_grants']} "
        f"grant(s) revoked.{suffix} (via engine API)"
    )
    return 0


def cmd_retire_api(name: str) -> int:
    result = mem._api(
        "POST", "/_sc/skills/retire", {"name": name}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT
    )
    listed = "  (already listed)" if result.get("already_listed") else ""
    print(f"retire: {result['name']}{listed} — retired fork-wide; "
          f"{result['dormant_grants']} grant(s) kept dormant (restored on "
          "unretire). (via engine API)")
    return 0


def cmd_unretire_api(name: str) -> int:
    result = mem._api(
        "POST", "/_sc/skills/unretire", {"name": name}, idempotent=False, timeout=mem._SKILL_WRITE_TIMEOUT
    )
    print(f"unretire: {result['name']} — restored with {result['grants']} "
          "grant(s) live again. (via engine API)")
    return 0


def cmd_grant(con, name: str, shell_refs: list[str]) -> int:
    skill_id = resolve_skill(con, name)
    rows, reconcile = apply_grants(con, skill_id, shell_refs, True)
    for scope, changed, _ref in rows:
        print(f"grant: {name} → {scope}"
              + ("" if changed else "  (already granted)"))
    con.commit()
    _persist_mutation(con, f"grant {name}", reconcile)
    return 0


def cmd_revoke(con, name: str, shell_refs: list[str]) -> int:
    skill_id = resolve_skill(con, name)
    rows, reconcile = apply_grants(con, skill_id, shell_refs, False)
    for scope, changed, _ref in rows:
        print(f"revoke: {name} ⇸ {scope}"
              + ("" if changed else "  (was not granted)"))
    con.commit()
    _persist_mutation(con, f"revoke {name}", reconcile)
    return 0


def _put_spec(con, spec: dict) -> str:
    """Create-or-replace one fork-local skill row and persist every layer.

    Caller must enforce planner ownership before invoking. Returns the action
    verb (created|restored|updated) on success; on failure raises
    SystemExit|SkillConflictError so the caller can report or re-raise with a
    boundary prefix.
    """
    name = spec["name"]
    reserved = set(seed_skills.seeded_skill_names()) | set(
        seed_skills.tombstoned_skill_names()
    )
    if name in reserved:
        raise SkillConflictError(
            f"'{name}' is ENGINE-owned and cannot be overwritten by "
            "the fork-local lane; change it in the upstream engine skill workflow"
        )

    existing = con.execute(
        "SELECT skill_id, is_deleted, category, command FROM skills WHERE name=?",
        (name,),
    ).fetchone()
    if existing is None:
        con.execute(
            "INSERT INTO skills (name, description, category, command, common, "
            "content, seat, is_deleted) VALUES (?, ?, ?, ?, 0, ?, ?, 0)",
            (
                name,
                spec["description"],
                spec.get("category"),
                spec.get("command"),
                spec["content"],
                spec.get("seat"),
            ),
        )
        verb = "created"
    else:
        con.execute(
            "UPDATE skills SET description=?, category=?, command=?, common=0, "
            "content=?, seat=?, is_deleted=0 WHERE skill_id=?",
            (
                spec["description"],
                spec.get("category", existing[2]),
                spec.get("command", existing[3]),
                spec["content"],
                spec.get("seat"),
                existing[0],
            ),
        )
        verb = "restored" if existing[1] else "updated"
    con.commit()
    _persist_mutation(
        con,
        f"put {name}",
        lambda: skill_projection.reconcile_existing_checkouts(con),
    )
    return verb


def _grant_spec(con, name: str, shell_refs: list[str]) -> list[tuple[str, bool, str]]:
    """Grant one skill to every ref (shell's pack or `flavor:<name>`)."""
    skill_id = resolve_skill_id(con, name)
    rows, reconcile = apply_grants(con, skill_id, shell_refs, True)
    con.commit()
    _persist_mutation(con, f"grant {name}", reconcile)
    return rows


def _revoke_spec(con, name: str, shell_refs: list[str]) -> list[tuple[str, bool, str]]:
    """Revoke one skill from every ref (shell's pack or `flavor:<name>`)."""
    skill_id = resolve_skill_id(con, name)
    rows, reconcile = apply_grants(con, skill_id, shell_refs, False)
    con.commit()
    _persist_mutation(con, f"revoke {name}", reconcile)
    return rows


def _rm_spec(con, name: str) -> tuple[int, bool]:
    """Soft-delete one fork-local skill + revoke all grants. Returns count."""
    engine_owned = set(seed_skills.seeded_skill_names()) | set(
        seed_skills.tombstoned_skill_names()
    )
    if name in engine_owned:
        raise SkillConflictError(
            f"'{name}' is an ENGINE skill — the seed re-inserts it on every "
            "update/rebuild, so a local rm cannot stick. `./sc skill retire "
            f"{name}` retires it fork-wide (durable), or `./sc skill revoke` "
            "removes it from a flavor or Bespoke shell."
        )
    row = con.execute(
        "SELECT skill_id, is_deleted FROM skills WHERE name=?", (name,)
    ).fetchone()
    if row is None:
        raise SkillConflictError(f"no local skill '{name}' in the live DB")
    skill_id, already_deleted = row
    n = con.execute("DELETE FROM flavor_skills WHERE skill_id=?", (skill_id,)).rowcount
    n += con.execute("DELETE FROM shell_skills WHERE skill_id=?", (skill_id,)).rowcount
    con.execute("UPDATE skills SET is_deleted=1 WHERE skill_id=?", (skill_id,))
    con.commit()
    _persist_mutation(
        con,
        f"rm {name}",
        lambda: skill_projection.reconcile_existing_checkouts(con),
    )
    return int(n), bool(already_deleted)


def resolve_skill_id(con, name: str) -> int:
    """Resolve a skill name to its id, raising SkillConflictError on a miss."""
    try:
        return resolve_skill(con, name)
    except SystemExit as exc:
        raise SkillConflictError(str(exc) or f"no skill '{name}'") from exc


def cmd_put(con, path: Path) -> int:
    require_planner(con)
    spec = parse_local_skill_file(path)
    try:
        verb = _put_spec(con, spec)
    except SkillConflictError as exc:
        sys.exit(f"sc skill: {exc}")
    print(f"put: {spec['name']} {verb} in the DB; grants unchanged")
    return 0


def cmd_rm(con, name: str) -> int:
    try:
        n, already = _rm_spec(con, name)
    except SkillConflictError as exc:
        sys.exit(f"sc skill: {exc}")
    suffix = " (already removed; persistence reconciled)" if already else ""
    print(f"rm: {name} soft-deleted, {n} grant(s) revoked.{suffix}")
    return 0


def _write_retire_list(names: list[str]) -> None:
    artifact_policy.atomic_write_text(
        seed_skills.RETIRED_FILE,
        json.dumps(sorted(set(names)), indent=2) + "\n",
    )


def _display_retire_file() -> Path:
    try:
        return seed_skills.RETIRED_FILE.relative_to(ENGINE.parent)
    except ValueError:
        return seed_skills.RETIRED_FILE


def _retire_spec(con, name: str) -> tuple[bool, int]:
    """Retire one engine skill fork-wide. Returns (already_listed, dormant grants)."""
    if name not in set(seed_skills.seeded_skill_names()):
        if con.execute("SELECT 1 FROM skills WHERE name=?", (name,)).fetchone():
            raise SkillConflictError(
                f"'{name}' is a LOCAL skill — `./sc skill rm {name}` retires it "
                "(the retire list is for engine skills the seed would resurrect)."
            )
        raise SkillConflictError(
            f"no engine skill '{name}' — `./sc skill list` shows the catalogue."
        )
    names = seed_skills.retired_skill_names()
    already = name in names
    if not already:
        _write_retire_list(names + [name])
    seed_skills.apply_retired(con)
    try:
        skill_projection.reconcile_existing_checkouts(con)
    except skill_projection.ProjectionError as exc:
        sys.exit(skill_projection.partial_failure_message(f"retire {name}", exc))
    dormant = grant_count(
        con, con.execute(
            "SELECT skill_id FROM skills WHERE name=?", (name,)).fetchone()[0])
    return already, dormant


def _unretire_spec(con, name: str) -> int:
    """Restore one retired engine skill. Returns the grants live again.

    A listed name with no `skills` row (upstream removed the engine skill, or
    a typo) is a stale entry: drop it from the list and return 0 — the list
    is the fork's to keep tidy, and `unretire` is its only supported writer."""
    names = seed_skills.retired_skill_names()
    if name not in names:
        raise SkillConflictError(
            f"'{name}' is not on the retire list ({seed_skills.RETIRED_FILE})."
        )
    _write_retire_list([n for n in names if n != name])
    seed_skills.apply_retired(con)
    try:
        skill_projection.reconcile_existing_checkouts(con)
    except skill_projection.ProjectionError as exc:
        sys.exit(skill_projection.partial_failure_message(f"unretire {name}", exc))
    row = con.execute(
        "SELECT skill_id FROM skills WHERE name=?", (name,)).fetchone()
    if row is None:
        return 0
    return grant_count(con, row[0])


def _retire_list_note() -> str:
    action = "commit" if artifact_policy.tracks_local_artifacts() else "kept local at"
    return f"→ {action} {_display_retire_file()} — the list rides `./sc update`."


def cmd_retire(con, name: str) -> int:
    try:
        already, dormant = _retire_spec(con, name)
    except SkillConflictError as exc:
        sys.exit(f"sc skill: {exc}")
    print(f"retire: {name}" + ("  (already listed)" if already else "")
          + f" — retired fork-wide; {dormant} grant(s) kept dormant "
          "(restored on unretire).")
    print(_retire_list_note())
    return 0


def cmd_unretire(con, name: str) -> int:
    try:
        grants = _unretire_spec(con, name)
    except SkillConflictError as exc:
        sys.exit(f"sc skill: {exc}")
    if name not in set(seed_skills.seeded_skill_names()):
        print(f"unretire: {name} — removed stale entry; no engine skill by "
              "that name exists to restore.")
    else:
        print(f"unretire: {name} — restored with {grants} grant(s) live again.")
    print(_retire_list_note())
    return 0


def main(argv: list[str]) -> int:
    usage = ("usage: ./sc skill list | put --file <SKILL.md> | "
             "grant <name> <shell|flavor:<name>>... | "
             "revoke <name> <shell|flavor:<name>>... | rm <name> | "
             "retire <name> | unretire <name>")
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(usage)
        return 0
    cmd, args = argv[0], argv[1:]
    if cmd == "list" and not args:
        return _route(cmd_list, cmd_list_api)
    if cmd == "put" and len(args) == 2 and args[0] == "--file":
        path = project_root.invocation_path(args[1])
        return _route(
            lambda con: cmd_put(con, path), lambda: cmd_put_api(path))
    if cmd == "grant" and len(args) >= 2:
        return _route(
            lambda con: cmd_grant(con, args[0], args[1:]),
            lambda: cmd_grant_api(args[0], args[1:]))
    if cmd == "revoke" and len(args) >= 2:
        return _route(
            lambda con: cmd_revoke(con, args[0], args[1:]),
            lambda: cmd_revoke_api(args[0], args[1:]))
    if cmd == "rm" and len(args) == 1:
        return _route(
            lambda con: cmd_rm(con, args[0]), lambda: cmd_rm_api(args[0]))
    if cmd == "retire" and len(args) == 1:
        return _route(
            lambda con: cmd_retire(con, args[0]), lambda: cmd_retire_api(args[0]))
    if cmd == "unretire" and len(args) == 1:
        return _route(
            lambda con: cmd_unretire(con, args[0]),
            lambda: cmd_unretire_api(args[0]))
    sys.exit(usage)


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
