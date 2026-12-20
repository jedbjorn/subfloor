"""A stand-in harness CLI for the hermetic `sc job agent` tests.

Invoked as `stub_harness.py <harness-name> <harness argv...>` by a wrapper the
test puts on PATH under the harness's own binary name. It reads the brief the
way that harness does, records what it was started with, follows the
instructions in the brief, and reports in that harness's output shape.

Instructions are brief lines of the form `NAME:value`:
  RESULT:<text>   the final message          BIG:<n>      a final message of n bytes
  NORESULT:1      report no final message    NOSESSION:1  report no session reference
  SLEEP:<s>       wait before reporting      EXIT:<code>  exit status
  WRITE:<name>    leave an uncommitted file  COMMIT:<name> commit a new file
  SPAWN:1         leave a child in the process group
  DETACH:1        leave a child in its own process group and session
                  (DETACH:out: that child also works outside the worktree)
  STDERR:<text>   a line on standard error  SESSION:<ref> report this session reference
  REPLAY:1        print the output recorded for this harness in harness_controls.json
  CODEX_SIDECARS:1 write synthetic Codex index, child rollout and SQLite content
"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

CONTROLS = Path(__file__).with_name("harness_controls.json")
SESSION = {"codex": "thr-stub-0001", "kimi": "session_stub-0001", "opencode": "ses_stub0001"}
NATIVE_VERSIONS = {"claude": "2.1.383", "codex": "0.178.0", "kimi": "2.5.3",
                   "opencode": "1.18.9", "vibe": "2.22.0"}


def option(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


def native_artifact(name, argv, instructions):
    """Opt-in synthetic persistence, with native identity/creation metadata."""
    birth = datetime.now(UTC)
    timestamp = birth.isoformat()
    ref = instructions.get("SESSION", SESSION.get(name, "vibe-stub-0001"))
    if name == "claude":
        ref = option(argv, "--session-id") or option(argv, "--resume")
        root = Path(os.environ["CLAUDE_CONFIG_DIR"])
        project = re.sub(r"[^A-Za-z0-9]", "-", str(Path.cwd()))
        path = root / "projects" / project / f"{ref}.jsonl"
        meta = {"sessionId": ref, "timestamp": timestamp, "version": NATIVE_VERSIONS[name]}
    elif name == "codex":
        root = Path(os.environ["CODEX_HOME"])
        existing = list(root.glob(f"sessions/*/*/*/rollout-*-{ref}.jsonl"))
        path = existing[0] if existing else root / "sessions" / birth.strftime("%Y/%m/%d") / f"rollout-{birth:%Y-%m-%dT%H-%M-%S}-{ref}.jsonl"
        meta = {"type": "session_meta", "payload": {"id": ref, "timestamp": timestamp,
                "cli_version": NATIVE_VERSIONS[name]}}
    elif name == "kimi":
        ref = instructions.get("SESSION", option(argv, "-S") or ref)
        cwd = Path.cwd()
        normalized = str(cwd).replace("\\", "/").rstrip("/")
        slug = re.sub(r"[^a-z0-9._-]+", "-", normalized.rsplit("/", 1)[-1].lower()).strip("-")
        slug = slug[:40].strip("-")
        if slug in {"", ".", ".."}:
            slug = "workspace"
        key = f"wd_{slug}_{hashlib.sha256(normalized.encode()).hexdigest()[:12]}"
        path = Path(os.environ["KIMI_CODE_HOME"]) / "sessions" / key / ref / "state.json"
        meta = {"createdAt": birth.timestamp() * 1000, "id": ref, "cwd": str(cwd)}
    elif name == "vibe":
        path = Path(os.environ["VIBE_SESSION_LOGGING__SAVE_DIR"]) / "session_20261220_000000_vibe" / "meta.json"
        meta = {"start_time": timestamp, "session_id": ref}
    else:
        path = Path(os.environ["OPENCODE_DB"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as con:
            con.execute("CREATE TABLE IF NOT EXISTS session(id TEXT PRIMARY KEY, parent_id TEXT, time_created INTEGER)")
            con.execute("INSERT OR IGNORE INTO session VALUES(?,NULL,?)", (ref, int(birth.timestamp() * 1000)))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        if instructions.get("MALFORMED") == "clock" and name == "kimi":
            path.write_text(json.dumps({**meta, "createdAt": -1e300}) + "\n")
        elif "MALFORMED" in instructions:
            path.write_text("[" * 2000 + "0" + "]" * 2000 + "\n")
        else:
            path.write_text(json.dumps(meta) + "\n")
    if name in {"claude", "codex"}:
        with path.open("a") as stream:
            stream.write(json.dumps({"type": "user", "synthetic": "transcript"}) + "\n")
        if name == "codex" and "CODEX_SIDECARS" in instructions:
            codex_sidecars(root, path, ref, timestamp)
    else:
        (path.parent / "messages.jsonl").write_text("synthetic transcript")


def codex_sidecars(root, primary, ref, timestamp):
    child = primary.with_name(primary.name.replace(f"-{ref}.jsonl", f"-{ref}-child.jsonl"))
    if not child.exists():
        child.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": f"{ref}-child", "parent_thread_id": ref, "timestamp": timestamp,
            "cli_version": NATIVE_VERSIONS["codex"],
        }}) + "\n")
    for name in ("session_index.jsonl", "history.jsonl"):
        with (root / name).open("a") as stream:
            stream.write(json.dumps({"id": ref, "text": "synthetic conversation"}) + "\n")
    sqlite_home = Path(os.environ.get("CODEX_SQLITE_HOME", root))
    sqlite_home.mkdir(parents=True, exist_ok=True)
    for name in ("state_5.sqlite", "logs_2.sqlite", "thread_history_1.sqlite"):
        with sqlite3.connect(sqlite_home / name) as con:
            con.execute("CREATE TABLE IF NOT EXISTS content(ref TEXT, body TEXT)")
            con.execute("INSERT INTO content VALUES(?, 'synthetic conversation')", (ref,))


def main() -> int:
    name, argv = sys.argv[1], sys.argv[2:]
    if argv == ["--version"]:
        # Only the supervisor's version probe carries this run marker. The
        # pre-registration and compatibility probes remain ordinary calls.
        if os.environ.get("SC_JOB_AGENT_RUN") and os.environ.get("STUB_PROBE_TMP"):
            with open(os.environ["STUB_PROBE_TMP"], "a") as handle:
                handle.write(json.dumps({key: os.environ.get(key) for key in ("TMPDIR", "TMP", "TEMP")}) + "\n")
        if os.environ.get("SC_JOB_AGENT_RUN") and os.environ.get("STUB_VERSION_WAIT"):
            Path(os.environ["STUB_VERSION_WAIT"]).write_text(str(os.getpid()))
            time.sleep(20)
        if os.environ.get("SC_JOB_AGENT_RUN") and os.environ.get("STUB_VERSION_FLOOD"):
            sys.stdout.write("x" * (1024 * 1024))
            return 0
        print(NATIVE_VERSIONS[name] if os.environ.get("STUB_NATIVE_STORAGE") == "1" else f"{name} 0.0.0-stub")
        return 0
    brief = option(argv, "-p") if name == "kimi" else sys.stdin.read()
    instructions = {}
    for line in (brief or "").splitlines():
        head, _, value = line.partition(":")
        if head.isupper() and value:
            instructions[head] = value
    if os.environ.get("STUB_NATIVE_STORAGE") == "1":
        native_artifact(name, argv, instructions)
    record = {
        "harness": name, "argv": argv, "cwd": os.getcwd(), "brief": brief,
        "pid": os.getpid(), "pgid": os.getpgid(0),
        "worktree_listing": sorted(p.name for p in Path.cwd().iterdir()),
        "env": {key: os.environ.get(key) for key in (
            "SC_JOB_AGENT_RUN", "SC_SEAT", "SC_API_TOKEN", "KIMI_MODEL_THINKING_EFFORT",
            "TMPDIR", "TMP", "TEMP")},
    }
    if "SPAWN" in instructions:
        record["spawned"] = subprocess.Popen(["sleep", "300"]).pid
    if "DETACH" in instructions:
        # As Codex runs its commands: outside the harness's group and session.
        record["detached"] = subprocess.Popen(
            ["sleep", "300"], start_new_session=True,
            cwd="/" if instructions["DETACH"] == "out" else None).pid
    with open(os.environ["STUB_RECORD"], "a") as handle:
        handle.write(json.dumps(record) + "\n")
    if "STDERR" in instructions:
        print(instructions["STDERR"], file=sys.stderr)
    if "WRITE" in instructions:
        Path(instructions["WRITE"]).write_text("left by the subagent\n")
    if "COMMIT" in instructions:
        Path(instructions["COMMIT"]).write_text("committed by the subagent\n")
        subprocess.run(["git", "add", instructions["COMMIT"]], check=True)
        subprocess.run(
            ["git", "-c", "user.name=Stub", "-c", "user.email=stub@subfloor.local",
             "commit", "-q", "-m", "subagent work"], check=True)
    if "SLEEP" in instructions:
        time.sleep(float(instructions["SLEEP"]))

    if "REPLAY" in instructions:
        recorded = json.loads(CONTROLS.read_text())["harnesses"][name]
        resumed = bool({"--resume", "-S", "-s", "resume"} & set(argv))
        run = recorded["resume" if resumed else "launch"]
        if name == "kimi" and not resumed:
            run = recorded["dash_briefs"]["runs"][0]  # the stream-json launch
        stdout = run["stdout"]
        if name == "kimi" and resumed:
            # The captured resume and stream-json launch used different
            # synthetic IDs. Replay the exact ID this command requested.
            stdout = stdout.replace(run["session_ref"], option(argv, "-S"))
        sys.stdout.write(stdout)
        if option(argv, "-o"):
            Path(option(argv, "-o")).write_text(run.get("last_message_file", ""))
        return 0

    text = instructions.get("RESULT", "stub result")
    if "BIG" in instructions:
        text = "r" * int(instructions["BIG"])
    if "NORESULT" in instructions:
        text = None
    session = None if "NOSESSION" in instructions else SESSION.get(name)
    if name == "kimi" and session and os.environ.get("STUB_NATIVE_STORAGE") == "1":
        session = option(argv, "-S") or session
    session = instructions.get("SESSION", session)
    if name == "claude":
        print(json.dumps({"type": "result", "result": text} if text else {"type": "result"}))
    elif name == "codex":
        if session:
            print(json.dumps({"type": "thread.started", "thread_id": session}))
        if text and option(argv, "-o"):
            Path(option(argv, "-o")).write_text(text)
    elif name == "kimi":
        if text:
            print(json.dumps({"role": "assistant", "content": text}))
        if session:
            print(json.dumps(
                {"role": "meta", "type": "session.resume_hint", "session_id": session}))
    else:
        event = {"type": "step_start", **({"sessionID": session} if session else {})}
        print(json.dumps(event))
        if text:
            print(json.dumps({**event, "type": "text", "part": {"text": text}}))
    return int(instructions.get("EXIT", 0))


if __name__ == "__main__":
    sys.exit(main())
