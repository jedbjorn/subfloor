# Vibe terminal storage assessment

See the [shared native launch contract](native-launch-contract.md) for the
launcher and parent retention interfaces.

The host `sc boot`/`sc enter` and Docker terminal dispatch reach the same
`run.py` exec seam. The Docker seat binds the instance-private state under
its container namespace and the shared Vibe home through the home mounts.
That mount enables access to the native configuration but does not confer
deletion authority. The terminal process continues directly through `execvpe`
with its existing trust, sandbox approval, environment, cwd and terminal
identity. It emits a content-free shared storage notice before exec. There is no
owned production Vibe allocation or 30-day native expiry in this release.

The exact manifest-verified build, **2.22.0** (public tag `v2.22.0`,
commit `89350a4064ca90e4732271dcc27688e5d684871d`), has the following blockers:

- `VIBE_SESSION_LOGGING__SAVE_DIR` is supported, but `session_logging` uses
  replace merge and other fields include the enabled flag and session prefix.
  The selected trusted project or user TOML, case-insensitive environment
  settings, and runtime/agent-profile overrides determine effective settings.
  The built-in task tool even supplies its own session logging table at the
  higher runtime layer. An environment projection alone cannot establish
  effective storage throughout an interactive launch. See [default orchestrator](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/default_orchestrator.py),
  [schema](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/vibe_schema.py),
  [models](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/models.py), and
  [task tool](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/tools/builtins/task.py).
- The TUI persists submitted text through `HistoryManager` to the global
  `VIBE_HOME/vibehistory` file. It merges entries from concurrent terminals,
  with a count limit and no per-entry age. Plan mode also uses the global
  `VIBE_HOME/plans` path. The file logger writes to `VIBE_HOME/logs/vibe.log`;
  its size/level controls supply no age guarantee. Changing the session save
  directory leaves all of these paths shared. Changing `VIBE_HOME` also
  changes auth/config and other persistent paths. See [home paths](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/paths/_vibe_home.py),
  [chat input](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/textual_ui/widgets/chat_input/body.py),
  [history manager](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/history_manager.py),
  [plan session](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/plan_session.py),
  and [logger](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/logger.py).
- `SessionLogger.save_interaction` serializes the base configuration and
  profile overrides in `meta.json`. Configuration models include plain
  provider `extra_headers`, static MCP auth `headers` (including Authorization),
  and MCP subprocess `env`. The engine cannot assert that disposable bytes
  exclude credentials. See [session logger](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/session/session_logger.py)
  and [config models](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/config/models.py).
- `/clear`, compact and session resume can create or use multiple session
  roots under the same logging directory. `.last_session/<tty-key>` pointers
  reference a full session ID. The current native index binds a single
  primary, with no multi-root age/identity contract. An inherited descriptor
  remains locked across exec only while an actual writer holds it. The native
  child/process and runtime config changes have no verified lifetime fence on
  either seat. See [agent loop](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/agent_loop/_loop.py),
  [TUI resume](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/cli/textual_ui/app.py),
  [last-session pointer](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/session/last_session_pointer.py),
  and [managed bash](https://github.com/mistralai/mistral-vibe/blob/v2.22.0/vibe/core/tools/builtins/managed_bash/_posix.py).

The existing environment projection helper remains available for explicitly
proven synthetic single-family writers. Vibe binding now requires the full
native `session_id` and timezone-aware birth from metadata, including when a
directory happens to match the supplied ID. Multiple top-level primaries
defer binding, verification and retirement even if one has the expected
reference. A bound store must still match its original primary path, ID and
birth before the parent retires it. Existing retirement tombstones and
inherited lease checks remain authoritative. Pointer-only and malformed stores
without birth evidence defer. This is a conservative fence pending a proven
multi-root owner, so those stores can exceed the age cutoff.

`VibeTerminalCoverageTest` in `tests/test_run_session.py` executes the real
terminal launcher with synthetic boot dependencies and an executable Vibe
stub. It exercises host and sandbox argv, native configuration and auth
sentinels, enabled/disabled logging, an alternate logging directory, normal
and abrupt process exit, and post-exit usage discovery from the default path.
`tests/test_native_launch.py` exercises the separately proven synthetic route
including the inherited lease at the inclusive cutoff and recovery after an
unbound exit. `tests/test_native_session_retention.py` covers malformed
metadata, incomplete and multiple roots, pointer handling, reference
collisions, and preservation of unrelated stores. These fixtures establish
the launch seam and retirement fences. They supply no evidence of a complete
real Vibe writer or credential-free route.

All production Vibe builds, including unknown builds, config-path overrides,
disabled session logging and prior shared sessions, remain uncovered. Disabled
session logging does not disable global prompt history. No legacy discovery,
adoption, migration, or shared-home deletion is authorized by the terminal
notice. The Vibe parser continues to ingest the existing default shared
`meta.json` location, including after process exit. Configured alternate paths
remain outside its existing discovery coverage. No second telemetry stream or
new title ingestion is introduced. PR #1936 at
`d5c036d181129f34b07eeb98d4a6778606850eae` separately ages analytics content;
production owned storage would require an idempotent usage handoff before
retirement, with the original content clock and no stale title re-ingestion.
