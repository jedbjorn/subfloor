"""Stage 5 gates for registered-PR observation and routed wakes."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import unittest
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".super-coder" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(ROOT / "tests")]

import sprint_domain
import sprint_pr_watcher
from github_pull_requests import GitHubReadError, PullRequest, normalize_pull_request
from test_sprint_message_delivery import SprintMessageCase, apply_schema


def pull_request(
    *,
    number: int = 42,
    state: str = "OPEN",
    checks: str | None = "FAILURE",
    checks_failed: bool = True,
    head_sha: str = "a" * 40,
    base_sha: str | None = "c" * 40,
    head_ref: str | None = None,
) -> PullRequest:
    return PullRequest(
        number=number,
        head_ref=head_ref or f"feature/pr-{number}",
        base_ref="main",
        head_sha=head_sha,
        state=state,
        merged_at="2026-07-31T20:00:00Z" if state == "MERGED" else None,
        merge_sha="b" * 40 if state == "MERGED" else None,
        title=f"PR {number}",
        url=f"https://github.example/acme/repo/pull/{number}",
        review_decision=None,
        checks=checks,
        checks_failed=checks_failed,
        base_sha=base_sha,
    )


class FakeReader:
    def __init__(self, current: PullRequest | Exception) -> None:
        self.current = current
        self.by_number: dict[int, PullRequest] = {}
        self.listed_by_number: dict[int, PullRequest] | None = None
        self.get_calls: list[int] = []
        self.list_calls = 0

    def get(self, number: int) -> PullRequest:
        self.get_calls.append(number)
        if isinstance(self.current, Exception):
            raise self.current
        return self.by_number.get(number, self.current)

    def list(self) -> list[PullRequest]:
        self.list_calls += 1
        if isinstance(self.current, Exception):
            raise self.current
        if self.listed_by_number is not None:
            return list(self.listed_by_number.values())
        return list(self.by_number.values()) or [self.current]


class WatcherHeartbeatMigrationTest(unittest.TestCase):
    def test_history_is_capped_to_newest_fifty_rows_per_daemon(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.row_factory = sqlite3.Row
            apply_schema(con, through="0174_reseed_force_new_wake_skills.sql")
            con.execute(
                "INSERT INTO daemon_heartbeats (name,beat_at,interval_s) "
                "VALUES ('existing-daemon','2026-08-01 00:00:00',30)"
            )
            con.executescript(
                (
                    ROOT
                    / ".super-coder"
                    / "migrations"
                    / "0175_daemon_heartbeat_history.sql"
                ).read_text()
            )
            con.executemany(
                "INSERT INTO daemon_heartbeat_history "
                "(name,subscriptions_scanned) VALUES ('sprint-pr-watcher',?)",
                ((value,) for value in range(75)),
            )
            con.executemany(
                "INSERT INTO daemon_heartbeat_history "
                "(name,subscriptions_scanned) VALUES ('another-daemon',?)",
                ((value,) for value in range(55)),
            )

            watcher_rows = con.execute(
                "SELECT subscriptions_scanned FROM daemon_heartbeat_history "
                "WHERE name='sprint-pr-watcher' ORDER BY heartbeat_id"
            ).fetchall()
            other_rows = con.execute(
                "SELECT subscriptions_scanned FROM daemon_heartbeat_history "
                "WHERE name='another-daemon' ORDER BY heartbeat_id"
            ).fetchall()

            self.assertEqual(list(range(25, 75)), [row[0] for row in watcher_rows])
            self.assertEqual(list(range(5, 55)), [row[0] for row in other_rows])
            self.assertEqual(
                ("existing-daemon", "2026-08-01 00:00:00", 30),
                tuple(
                    con.execute(
                        "SELECT name,beat_at,interval_s FROM daemon_heartbeats "
                        "WHERE name='existing-daemon'"
                    ).fetchone()
                ),
            )
            self.assertEqual(
                0,
                con.execute(
                    "SELECT COUNT(*) FROM daemon_heartbeat_history "
                    "WHERE (name='sprint-pr-watcher' AND subscriptions_scanned < 25) "
                    "OR (name='another-daemon' AND subscriptions_scanned < 5)"
                ).fetchone()[0],
            )


class WatcherStatusTest(unittest.TestCase):
    def test_status_distinguishes_never_started_live_and_stale(self):
        now = datetime(2026, 8, 4, 12, 0, tzinfo=timezone.utc)
        threshold = 3 * (
            5 + sprint_pr_watcher.GITHUB_TIMEOUT_SECONDS
        )

        self.assertEqual("never-started", sprint_pr_watcher.derive_watcher_status(None))
        self.assertEqual(
            "live",
            sprint_pr_watcher.derive_watcher_status(
                {
                    "beat_at": (now - timedelta(seconds=threshold)).isoformat(),
                    "interval_s": 5,
                },
                now=now,
            ),
        )
        self.assertEqual(
            "stale",
            sprint_pr_watcher.derive_watcher_status(
                {
                    "beat_at": (
                        now - timedelta(seconds=threshold + 1)
                    ).isoformat(),
                    "interval_s": 5,
                },
                now=now,
            ),
        )


class SprintPRWatcherCase(SprintMessageCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = [0.0]
        self.reader = FakeReader(pull_request())
        self.repositories: list[str] = []

        def reader_factory(repository: str) -> FakeReader:
            self.repositories.append(repository)
            return self.reader

        self.watcher = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=reader_factory,
            monotonic=lambda: self.clock[0],
            commit_shell=lambda _sha: None,
        )

    def register(self, *, number: int = 42):
        return self.watcher.register(
            self.sprint_id,
            owner_shell_id=1,
            repository="Acme/Repo",
            pr_number=number,
            work_unit_ids=(self.unit_id,),
        )

    def _states(self) -> list[str]:
        return [
            str(row[0])
            for row in self.con.execute(
                "SELECT normalized_state FROM sprint_pr_transitions "
                "ORDER BY transition_id"
            )
        ]


class PollFailureCoalescingMigrationTest(unittest.TestCase):
    def test_upgrade_backfills_existing_failure_and_preserves_its_identity(self):
        with closing(sqlite3.connect(":memory:")) as con:
            con.row_factory = sqlite3.Row
            apply_schema(
                con, through="0176_reseed_sprint_red_check_doctrine.sql"
            )
            con.execute("INSERT INTO users (user_id,username) VALUES (1,'operator')")
            con.execute(
                "INSERT INTO shells "
                "(shell_id,display_name,shortname,flavor,system_prompt,user_id) "
                "VALUES (1,'Developer','DEV','dev','prompt',1)"
            )
            subscription_id = int(
                con.execute(
                    "INSERT INTO pr_subscriptions "
                    "(owner_shell_id,repository,pr_number) VALUES (1,'acme/repo',42)"
                ).lastrowid
            )
            con.execute(
                "INSERT INTO pr_subscription_poll_failures "
                "(subscription_id,failure_count,backoff_seconds,trigger,"
                "error_detail,failed_at) VALUES (?,?,?,?,?,?)",
                (
                    subscription_id,
                    3,
                    40.0,
                    "pulse",
                    "network down",
                    "2026-08-04 10:00:00",
                ),
            )
            con.commit()

            con.executescript(
                (
                    ROOT
                    / ".super-coder"
                    / "migrations"
                    / "0177_pr_poll_failure_coalescing.sql"
                ).read_text()
            )

            expected = (
                subscription_id,
                3,
                40.0,
                "pulse",
                "network down",
                "2026-08-04 10:00:00",
                1,
                "2026-08-04 10:00:00",
            )
            select = (
                "SELECT subscription_id,failure_count,backoff_seconds,trigger,"
                "error_detail,failed_at,repeat_count,last_seen_at "
                "FROM pr_subscription_poll_failures"
            )
            self.assertEqual(expected, tuple(con.execute(select).fetchone()))

            with self.assertRaisesRegex(sqlite3.IntegrityError, "monotonic"):
                con.execute(
                    "UPDATE pr_subscription_poll_failures SET error_detail='tampered'"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "monotonic"):
                con.execute(
                    "UPDATE pr_subscription_poll_failures "
                    "SET failure_count=failure_count+1,"
                    "backoff_seconds=backoff_seconds+1,"
                    "repeat_count=repeat_count+2,"
                    "last_seen_at='2026-08-04 10:01:00'"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "append-only"):
                con.execute("DELETE FROM pr_subscription_poll_failures")

            self.assertEqual(expected, tuple(con.execute(select).fetchone()))


class RegistrationTest(SprintPRWatcherCase):
    def test_registration_is_exactly_idempotent_and_takes_initial_snapshot(self):
        first = self.register()
        second = self.register()

        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.registered_pr_id, second.registered_pr_id)
        self.assertEqual([42, 42], self.reader.get_calls)
        self.assertEqual(["acme/repo", "acme/repo"], self.repositories)
        self.assertEqual(
            [("acme/repo", 42)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT repository,pr_number FROM sprint_registered_prs"
                )
            ],
        )
        self.assertEqual(
            [(self.unit_id,)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT work_unit_id FROM sprint_pr_work_units"
                )
            ],
        )
        self.assertEqual(
            [(1, "acme/repo", 42, first.registered_pr_id)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT owner_shell_id,repository,pr_number,"
                    "sprint_registered_pr_id FROM pr_subscriptions"
                )
            ],
        )
        self.assertEqual(
            [("red", "a" * 40)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT normalized_state,observed_head_sha "
                    "FROM sprint_pr_transitions"
                )
            ],
        )

    def test_exact_registration_replay_reactivates_a_reopened_subscription(self):
        def ownership() -> tuple:
            return tuple(
                self.con.execute(
                    "SELECT registered.registered_pr_id,registered.sprint_id,"
                    "registered.owner_participant_id,subscription.subscription_id,"
                    "subscription.owner_shell_id,link.work_unit_id "
                    "FROM sprint_registered_prs registered "
                    "JOIN pr_subscriptions subscription "
                    "ON subscription.sprint_registered_pr_id="
                    "registered.registered_pr_id "
                    "JOIN sprint_pr_work_units link "
                    "ON link.registered_pr_id=registered.registered_pr_id"
                ).fetchone()
            )

        def durable_counts() -> tuple:
            return tuple(
                self.con.execute(
                    "SELECT "
                    "(SELECT COUNT(*) FROM pr_subscription_transitions),"
                    "(SELECT COUNT(*) FROM sprint_pr_transitions),"
                    "(SELECT COUNT(*) FROM wake_message "
                    " WHERE idempotency_key LIKE 'pr-transition:%'),"
                    "(SELECT COUNT(*) FROM sprint_wake_messages wm "
                    " JOIN wake_message m USING (message_id) "
                    " WHERE m.idempotency_key LIKE 'pr-transition:%'),"
                    "(SELECT COUNT(*) FROM sprint_wake_outbox outbox "
                    " WHERE EXISTS (SELECT 1 FROM sprint_wake_messages wm "
                    " JOIN wake_message m USING (message_id) "
                    " WHERE wm.wake_id=outbox.wake_id "
                    " AND m.idempotency_key LIKE 'pr-transition:%'))"
                ).fetchone()
            )

        self.reader.current = pull_request(
            state="CLOSED", checks=None, checks_failed=False
        )
        first = self.register()
        expected_ownership = (
            first.registered_pr_id,
            self.sprint_id,
            self.developer_id,
            1,
            1,
            self.unit_id,
        )
        self.assertEqual(expected_ownership, ownership())
        self.assertFalse(self.watcher.poll_once())

        reopened_head = "d" * 40
        self.reader.current = pull_request(
            checks="SUCCESS",
            checks_failed=False,
            head_sha=reopened_head,
        )
        replay = self.register()

        self.assertFalse(replay.created)
        self.assertEqual(first.registered_pr_id, replay.registered_pr_id)
        self.assertEqual([42, 42], self.reader.get_calls)
        transitions = [
            ("closed", "a" * 40, "registration"),
            ("green", reopened_head, "registration"),
        ]
        self.assertEqual(
            transitions,
            [
                (
                    row["normalized_state"],
                    row["observed_head_sha"],
                    json.loads(row["evidence"])["trigger"],
                )
                for row in self.con.execute(
                    "SELECT normalized_state,observed_head_sha,evidence "
                    "FROM pr_subscription_transitions ORDER BY transition_id"
                )
            ],
        )
        self.assertEqual(
            transitions,
            [
                (
                    row["normalized_state"],
                    row["observed_head_sha"],
                    json.loads(row["evidence"])["trigger"],
                )
                for row in self.con.execute(
                    "SELECT normalized_state,observed_head_sha,evidence "
                    "FROM sprint_pr_transitions ORDER BY transition_id"
                )
            ],
        )
        self.assertEqual(
            [
                (
                    1,
                    None,
                    None,
                    "re-enter",
                    "GitHub PR event: repository=acme/repo, number=42, head_sha="
                    + "a" * 40
                    + ", event=closed. Your active Sprint PR was closed without "
                    "merge; tell the Planner if this blocks the Sprint.",
                ),
                (
                    1,
                    None,
                    None,
                    "re-enter",
                    "GitHub PR event: repository=acme/repo, number=42, head_sha="
                    + reopened_head
                    + ", event=green. Your active Sprint PR is green; judge "
                    "readiness and pass the baton to review when ready.",
                ),
            ],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT receiver_shell_id,sprint_id,to_participant_id,"
                    "declared_type,body FROM wake_message "
                    "WHERE idempotency_key LIKE 'pr-transition:%' "
                    "ORDER BY message_id"
                )
            ],
        )
        expected_counts = (2, 2, 2, 2, 1)
        self.assertEqual(expected_counts, durable_counts())

        unchanged = self.register()

        self.assertFalse(unchanged.created)
        self.assertEqual(first.registered_pr_id, unchanged.registered_pr_id)
        self.assertEqual([42, 42, 42], self.reader.get_calls)
        self.assertEqual(expected_ownership, ownership())
        self.assertEqual(expected_counts, durable_counts())

        self.assertTrue(self.watcher.poll_once())
        self.assertEqual([42, 42, 42, 42], self.reader.get_calls)
        self.assertEqual(
            2,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_pr_transitions"
            ).fetchone()[0],
        )

    def test_registration_without_checks_records_one_diagnostic_event(self):
        self.reader.current = pull_request(checks=None, checks_failed=False)

        receipt = self.register()
        replay = self.register()

        self.assertFalse(replay.created)
        self.assertEqual(receipt.registered_pr_id, replay.registered_pr_id)
        transition = self.con.execute(
            "SELECT transition_id,normalized_state,observed_head_sha "
            "FROM sprint_pr_transitions"
        ).fetchone()
        event = self.con.execute(
            "SELECT actor_kind,payload FROM sprint_events "
            "WHERE event_type='pr.no_checks_observed'"
        ).fetchone()
        self.assertEqual(("created", "a" * 40), tuple(transition)[1:])
        self.assertEqual("system", event["actor_kind"])
        self.assertEqual(
            {
                "observed_head_sha": "a" * 40,
                "registered_pr_id": receipt.registered_pr_id,
                "subscription_id": 1,
                "transition_id": int(transition["transition_id"]),
            },
            json.loads(event["payload"]),
        )
        self.assertEqual(
            1,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events "
                "WHERE event_type='pr.no_checks_observed'"
            ).fetchone()[0],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM wake_message "
                "WHERE idempotency_key LIKE 'pr-transition:%'"
            ).fetchone()[0],
        )

    def test_registration_rejects_multiple_work_units_without_side_effects(self):
        other_unit = int(
            self.con.execute(
                "INSERT INTO sprint_work_units "
                "(sprint_id,assigned_shell_id,reviewer_shell_id,title,"
                "expected_output,planned_wave) VALUES (?,1,2,'Other','No',2)",
                (self.sprint_id,),
            ).lastrowid
        )
        self.con.commit()

        with self.assertRaisesRegex(
            sprint_domain.SprintInvariantError,
            "exactly one owning work unit",
        ):
            self.watcher.register(
                self.sprint_id,
                owner_shell_id=1,
                repository="acme/repo",
                pr_number=41,
                work_unit_ids=(self.unit_id, other_unit),
            )

        self.assertEqual([], self.reader.get_calls)
        self.assertEqual(
            0,
            self.con.execute("SELECT COUNT(*) FROM sprint_registered_prs").fetchone()[
                0
            ],
        )
        self.assertEqual(
            0,
            self.con.execute("SELECT COUNT(*) FROM sprint_pr_work_units").fetchone()[0],
        )

    def test_registration_rejects_non_owner_work_and_allows_paused_sprint(self):
        other_unit = int(
            self.con.execute(
                "INSERT INTO sprint_work_units "
                "(sprint_id,assigned_shell_id,reviewer_shell_id,title,"
                "expected_output,planned_wave) VALUES (?,2,2,'Other','No',2)",
                (self.sprint_id,),
            ).lastrowid
        )
        self.con.commit()
        with self.assertRaisesRegex(
            sprint_domain.SprintInvariantError, "owning Developer"
        ):
            self.watcher.registration.register(
                self.sprint_id,
                owner_shell_id=1,
                repository="acme/repo",
                pr_number=41,
                work_unit_ids=(other_unit,),
            )

        sprint_domain.SprintLifecycleStore(self.con).transition(
            self.sprint_id,
            "paused",
            sprint_domain.LifecycleActor("participant", 1),
            reason="test",
        )
        receipt = self.watcher.registration.register(
            self.sprint_id,
            owner_shell_id=1,
            repository="acme/repo",
            pr_number=41,
            work_unit_ids=(self.unit_id,),
        )
        self.assertTrue(receipt.created)
        self.assertEqual(
            1,
            self.con.execute("SELECT COUNT(*) FROM sprint_registered_prs").fetchone()[
                0
            ],
        )
        self.assertEqual(
            [(1, "acme/repo", 41)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT owner_shell_id,repository,pr_number "
                    "FROM pr_subscriptions"
                )
            ],
        )


class RegistrationRecoveryTest(SprintPRWatcherCase):
    def _prepare_replacement(
        self, *, abort_source: bool = True, pause: bool = True
    ) -> tuple[int, int]:
        self.con.execute(
            "INSERT INTO shells "
            "(shell_id,display_name,shortname,flavor,system_prompt,user_id) "
            "VALUES (4,'FnB','FNB','admin','prompt',1)"
        )
        source_spec = self.con.execute(
            "SELECT document_id,bound_revision_sha256,approval_id "
            "FROM sprint_specs WHERE sprint_id=?",
            (self.sprint_id,),
        ).fetchone()
        feature_id = int(
            self.con.execute(
                "SELECT feature_id FROM sprints WHERE sprint_id=?",
                (self.sprint_id,),
            ).fetchone()[0]
        )
        target_sprint_id = int(
            self.con.execute(
                "INSERT INTO sprints "
                "(feature_id,originating_planner_shell_id,merge_grant_enabled) "
                "VALUES (?,3,1)",
                (feature_id,),
            ).lastrowid
        )
        self.con.execute(
            "INSERT INTO sprint_specs "
            "(sprint_id,document_id,bound_revision_sha256,approval_id) "
            "VALUES (?,?,?,?)",
            (target_sprint_id, *tuple(source_spec)),
        )
        self.con.executemany(
            "INSERT INTO sprint_participants "
            "(sprint_id,shell_id,role,harness) VALUES (?,?,?,?)",
            (
                (target_sprint_id, 3, "planner", "codex"),
                (target_sprint_id, 1, "developer", "codex"),
                (target_sprint_id, 2, "reviewer", "codex"),
            ),
        )
        target_unit_id = int(
            self.con.execute(
                "INSERT INTO sprint_work_units "
                "(sprint_id,assigned_shell_id,reviewer_shell_id,title,"
                "expected_output) VALUES (?,1,2,'Replacement','Ship it')",
                (target_sprint_id,),
            ).lastrowid
        )
        self.con.commit()
        lifecycle = sprint_domain.SprintLifecycleStore(
            self.con, probe_harness=lambda _harness: None
        )
        if abort_source:
            lifecycle.abort(
                self.sprint_id,
                sprint_domain.LifecycleActor("fnb", 4),
                reason="replace the failed Sprint",
                terminal_outcome="recovered elsewhere",
            )
        else:
            lifecycle.transition(
                self.sprint_id,
                "paused",
                sprint_domain.LifecycleActor("participant", 1),
                reason="source remains recoverable",
            )
        lifecycle.arm(target_sprint_id, 3)
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='active' "
            "WHERE work_unit_id=?",
            (target_unit_id,),
        )
        self.con.commit()
        if pause:
            lifecycle.transition(
                target_sprint_id,
                "paused",
                sprint_domain.LifecycleActor("participant", 1),
                reason="await ownership repair",
            )
        return target_sprint_id, target_unit_id

    def test_originating_planner_reconciles_merged_pr_atomically(self):
        self.reader.current = pull_request(state="MERGED", checks="SUCCESS", checks_failed=False)
        original = self.register()
        target_sprint_id, target_unit_id = self._prepare_replacement()

        receipt = self.watcher.reconcile_aborted_registration(
            target_sprint_id,
            actor=sprint_domain.LifecycleActor("planner", 3),
            repository="Acme/Repo",
            pr_number=42,
            work_unit_id=target_unit_id,
            reason="preserve the merged replacement implementation",
        )
        self.reader.current = pull_request(
            state="CLOSED", checks=None, checks_failed=False
        )
        replay = self.watcher.reconcile_aborted_registration(
            target_sprint_id,
            actor=sprint_domain.LifecycleActor("planner", 3),
            repository="acme/repo",
            pr_number=42,
            work_unit_id=target_unit_id,
            reason="preserve the merged replacement implementation",
        )

        self.assertTrue(receipt.changed)
        self.assertFalse(replay.changed)
        self.assertEqual(original.registered_pr_id, receipt.registered_pr_id)
        self.assertEqual(self.sprint_id, receipt.from_sprint_id)
        self.assertEqual("merged", receipt.normalized_state)
        self.assertEqual("a" * 40, receipt.head_sha)
        self.assertEqual("b" * 40, receipt.merge_sha)
        self.assertEqual((target_unit_id,), receipt.completed_work_unit_ids)
        self.assertEqual(receipt, replace(replay, changed=True))
        target_participant_id = int(
            self.con.execute(
                "SELECT participant_id FROM sprint_participants "
                "WHERE sprint_id=? AND shell_id=1 AND role='developer'",
                (target_sprint_id,),
            ).fetchone()[0]
        )
        self.assertEqual(
            (target_sprint_id, target_participant_id, "acme/repo", 42),
            tuple(
                self.con.execute(
                    "SELECT sprint_id,owner_participant_id,repository,pr_number "
                    "FROM sprint_registered_prs WHERE registered_pr_id=?",
                    (receipt.registered_pr_id,),
                ).fetchone()
            ),
        )
        self.assertEqual(
            [(target_sprint_id, receipt.registered_pr_id, target_unit_id)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT sprint_id,registered_pr_id,work_unit_id "
                    "FROM sprint_pr_work_units"
                )
            ],
        )
        self.assertEqual(
            (1, receipt.registered_pr_id),
            tuple(
                self.con.execute(
                    "SELECT owner_shell_id,sprint_registered_pr_id "
                    "FROM pr_subscriptions WHERE repository='acme/repo' AND pr_number=42"
                ).fetchone()
            ),
        )
        self.assertEqual(
            "completed",
            self.con.execute(
                "SELECT disposition FROM sprint_work_units WHERE work_unit_id=?",
                (target_unit_id,),
            ).fetchone()[0],
        )
        events = self.con.execute(
            "SELECT sprint_id,actor_kind,actor_shell_id,payload FROM sprint_events "
            "WHERE event_type='pr.registration_reconciled' ORDER BY event_id"
        ).fetchall()
        self.assertEqual(2, len(events))
        self.assertEqual({self.sprint_id, target_sprint_id}, {int(row[0]) for row in events})
        for event in events:
            payload = json.loads(event["payload"])
            self.assertEqual("planner", event["actor_kind"])
            self.assertEqual(3, event["actor_shell_id"])
            self.assertEqual(self.sprint_id, payload["from_sprint_id"])
            self.assertEqual(target_sprint_id, payload["to_sprint_id"])
            self.assertEqual([self.unit_id], payload["from_work_unit_ids"])
            self.assertEqual(target_unit_id, payload["to_work_unit_id"])
            self.assertEqual("a" * 40, payload["head_sha"])
            self.assertEqual("b" * 40, payload["merge_sha"])
        self.assertEqual(
            2,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events "
                "WHERE event_type='pr.registration_reconciled'"
            ).fetchone()[0],
        )
        self.assertEqual(
            1,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events WHERE sprint_id=? "
                "AND event_type='work_unit.completed' "
                "AND json_extract(payload,'$.source')='planner.pr_recovery'",
                (target_sprint_id,),
            ).fetchone()[0],
        )

    def test_fnb_rebinds_open_pr_without_completing_the_target_unit(self):
        original = self.register()
        target_sprint_id, target_unit_id = self._prepare_replacement()

        receipt = self.watcher.reconcile_aborted_registration(
            target_sprint_id,
            actor=sprint_domain.LifecycleActor("fnb", 4),
            repository="acme/repo",
            pr_number=42,
            work_unit_id=target_unit_id,
            reason="continue the preserved PR through normal review",
        )

        self.assertTrue(receipt.changed)
        self.assertEqual(original.registered_pr_id, receipt.registered_pr_id)
        self.assertEqual(self.sprint_id, receipt.from_sprint_id)
        self.assertEqual("red", receipt.normalized_state)
        self.assertEqual("a" * 40, receipt.head_sha)
        self.assertIsNone(receipt.merge_sha)
        self.assertEqual((), receipt.completed_work_unit_ids)
        self.assertEqual(
            (target_sprint_id, target_unit_id, "active"),
            tuple(
                self.con.execute(
                    "SELECT link.sprint_id,link.work_unit_id,unit.disposition "
                    "FROM sprint_pr_work_units link JOIN sprint_work_units unit "
                    "ON unit.work_unit_id=link.work_unit_id "
                    "WHERE link.registered_pr_id=?",
                    (receipt.registered_pr_id,),
                ).fetchone()
            ),
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events WHERE sprint_id=? "
                "AND event_type='work_unit.completed'",
                (target_sprint_id,),
            ).fetchone()[0],
        )

    def test_reconciliation_requires_the_target_sprint_to_be_paused(self):
        original = self.register()
        target_sprint_id, target_unit_id = self._prepare_replacement(pause=False)

        with self.assertRaisesRegex(
            sprint_domain.SprintInvariantError, "paused target Sprint"
        ):
            self.watcher.reconcile_aborted_registration(
                target_sprint_id,
                actor=sprint_domain.LifecycleActor("fnb", 4),
                repository="acme/repo",
                pr_number=42,
                work_unit_id=target_unit_id,
                reason="unsafe live repair",
            )

        self.assertEqual(
            self.sprint_id,
            self.con.execute(
                "SELECT sprint_id FROM sprint_registered_prs WHERE registered_pr_id=?",
                (original.registered_pr_id,),
            ).fetchone()[0],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events "
                "WHERE event_type='pr.registration_reconciled'"
            ).fetchone()[0],
        )

    def test_reconciliation_rejects_non_owner_and_live_source_without_changes(self):
        original = self.register()
        target_sprint_id, target_unit_id = self._prepare_replacement(
            abort_source=False
        )

        for actor, message in (
            (
                sprint_domain.LifecycleActor("planner", 2),
                "only the originating Planner",
            ),
            (sprint_domain.LifecycleActor("fnb", 4), "aborted Sprint"),
        ):
            with self.assertRaisesRegex(sprint_domain.SprintLifecycleError, message):
                self.watcher.reconcile_aborted_registration(
                    target_sprint_id,
                    actor=actor,
                    repository="acme/repo",
                    pr_number=42,
                    work_unit_id=target_unit_id,
                    reason="attempted repair",
                )

        self.assertEqual([42, 42], self.reader.get_calls)
        self.assertEqual(
            self.sprint_id,
            self.con.execute(
                "SELECT sprint_id FROM sprint_registered_prs WHERE registered_pr_id=?",
                (original.registered_pr_id,),
            ).fetchone()[0],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events "
                "WHERE event_type='pr.registration_reconciled'"
            ).fetchone()[0],
        )


class TransitionRoutingTest(SprintPRWatcherCase):
    def test_owner_loss_on_final_merge_carries_pause_receipt_past_commit(self):
        self.register()
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='merge_ready' "
            "WHERE work_unit_id=?",
            (self.unit_id,),
        )
        trigger_message_id = int(
            self.con.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                "idempotency_key,request_hash,state) "
                "VALUES (?,'engine','test','prompt','active merge turn',"
                "'owner-loss-merge','owner-loss-merge','running')",
                (self.developer_conversation_id,),
            ).lastrowid
        )
        run_id = int(
            self.con.execute(
                "INSERT INTO conversation_runs "
                "(conversation_id,shell_id,trigger_message_id,state,lease_owner,"
                "lease_expires_at,started_at,heartbeat_at) "
                "VALUES (?,1,?,'running','test-broker','2999-01-01 00:00:00',"
                "'2026-08-01 00:00:00','2026-08-01 00:00:00')",
                (self.developer_conversation_id, trigger_message_id),
            ).lastrowid
        )
        self.con.execute(
            "UPDATE sprint_participants SET disposition='declined' "
            "WHERE sprint_id=? AND shell_id=2",
            (self.sprint_id,),
        )
        self.con.commit()
        self.reader.current = pull_request(
            state="MERGED", checks="SUCCESS", checks_failed=False
        )
        delivered: list[sprint_domain.PauseReceipt] = []

        def capture_pause(
            store: sprint_domain.SprintLifecycleStore,
            receipt: sprint_domain.PauseReceipt,
        ) -> None:
            self.assertIs(store.con, self.con)
            self.assertFalse(self.con.in_transaction)
            self.assertEqual(
                "paused",
                self.con.execute(
                    "SELECT lifecycle FROM sprints WHERE sprint_id=?",
                    (self.sprint_id,),
                ).fetchone()[0],
            )
            delivered.append(receipt)

        with mock.patch.object(
            sprint_domain.SprintLifecycleStore,
            "signal_pause_receipt",
            new=capture_pause,
        ):
            self.assertTrue(self.watcher.poll_once())

        self.assertEqual(1, len(delivered))
        self.assertEqual((run_id,), delivered[0].interrupt_run_ids)
        self.assertEqual(
            (self.developer_conversation_id,),
            delivered[0].notification_conversation_ids,
        )
        self.assertEqual(
            ("paused", "completed"),
            tuple(
                self.con.execute(
                    "SELECT s.lifecycle,u.disposition FROM sprints s "
                    "JOIN sprint_work_units u USING (sprint_id) "
                    "WHERE s.sprint_id=?",
                    (self.sprint_id,),
                ).fetchone()
            ),
        )

    def test_queued_checkrun_stays_pending_without_green_owner_wake(self):
        raw = {
            "number": 42,
            "headRefName": "feature/pr-42",
            "baseRefName": "main",
            "baseRefOid": "c" * 40,
            "headRefOid": "a" * 40,
            "state": "OPEN",
            "mergedAt": None,
            "mergeCommit": None,
            "title": "PR 42",
            "url": "https://github.example/acme/repo/pull/42",
            "reviewDecision": None,
            "statusCheckRollup": [
                {
                    "name": "fast-tests",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                },
                {"name": "pytest", "status": "QUEUED", "conclusion": None},
            ],
        }
        self.reader.current = normalize_pull_request(raw)

        self.register()

        self.assertEqual(["pending"], self._states())
        active_recipients = self.con.execute(
            "SELECT m.receiver_shell_id FROM wake_message m "
            "JOIN sprint_wake_messages wm USING (message_id) "
            "WHERE m.idempotency_key LIKE 'pr-transition:%'"
        ).fetchall()
        self.assertEqual([], active_recipients)

        raw["statusCheckRollup"][1] = {
            "name": "pytest",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
        self.reader.current = normalize_pull_request(raw)
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["pending", "green"], self._states())
        active_recipients = self.con.execute(
            "SELECT m.receiver_shell_id FROM wake_message m "
            "JOIN sprint_wake_messages wm USING (message_id) "
            "WHERE m.idempotency_key LIKE 'pr-transition:%'"
        ).fetchall()
        self.assertEqual([(1,)], [tuple(row) for row in active_recipients])

    def test_first_red_wakes_only_the_owning_developer(self):
        self.register()

        transition = self.con.execute(
            "SELECT transition_id,normalized_state,evidence FROM sprint_pr_transitions"
        ).fetchone()
        self.assertEqual("red", transition["normalized_state"])
        evidence = json.loads(transition["evidence"])
        self.assertEqual("registration", evidence["trigger"])
        self.assertEqual("c" * 40, evidence["base_sha"])
        routed = self.con.execute(
            "SELECT message_id,receiver_shell_id,sprint_id,to_participant_id,"
            "declared_type,body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY receiver_shell_id"
        ).fetchall()
        self.assertEqual(
            [1],
            [int(row["receiver_shell_id"]) for row in routed],
        )
        self.assertEqual(
            {
                "GitHub PR event: repository=acme/repo, number=42, head_sha="
                + "a" * 40
                + ", event=red. Your active Sprint PR went red; fix the failing "
                "checks."
            },
            {str(row["body"]) for row in routed},
        )
        self.assertEqual(
            [(None, None, "re-enter")],
            [
                (row["sprint_id"], row["to_participant_id"], row["declared_type"])
                for row in routed
            ],
        )
        wakes = self.con.execute(
            "SELECT m.receiver_shell_id,w.wake_id,w.state "
            "FROM wake_message m "
            "JOIN sprint_wake_messages wm USING (message_id) "
            "JOIN sprint_wake_outbox w USING (wake_id) "
            "WHERE m.idempotency_key LIKE 'pr-transition:%'"
        ).fetchall()
        self.assertEqual([1], [int(row[0]) for row in wakes])
        self.assertEqual({"pending"}, {str(row["state"]) for row in wakes})
        self.assertEqual(1, len({int(row["wake_id"]) for row in wakes}))

    def test_red_green_red_occurrences_wake_once_each_and_coalesce(self):
        self.register()
        self.reader.current = pull_request(
            checks="SUCCESS", checks_failed=False, head_sha="b" * 40
        )
        self.assertTrue(self.watcher.poll_once())
        self.reader.current = pull_request(
            checks="FAILURE", checks_failed=True, head_sha="b" * 40
        )
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(
            ["red", "green", "red"],
            [
                row[0]
                for row in self.con.execute(
                    "SELECT normalized_state FROM sprint_pr_transitions "
                    "ORDER BY transition_id"
                )
            ],
        )
        owner_messages = self.con.execute(
            "SELECT message_id FROM wake_message "
            "WHERE receiver_shell_id=? AND idempotency_key LIKE 'pr-transition:%'",
            (1,),
        ).fetchall()
        self.assertEqual(3, len(owner_messages))
        self.assertEqual(
            1,
            self.con.execute(
                "SELECT COUNT(DISTINCT wm.wake_id) FROM sprint_wake_messages wm "
                "JOIN wake_message m USING (message_id) "
                "WHERE m.receiver_shell_id=? "
                "AND m.idempotency_key LIKE 'pr-transition:%'",
                (1,),
            ).fetchone()[0],
        )

    def test_head_change_keeps_approval_and_merge_ready(self):
        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.register()
        green_message_id = self.con.execute(
            "SELECT message_id FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%'"
        ).fetchone()[0]
        self.assertIsNone(self.messages.mark_read(green_message_id, 1))
        approval_notice = self.messages.send(
            self.sprint_id,
            to_participant_id=self.developer_id,
            work_unit_id=self.unit_id,
            message_kind="notification",
            body="Review approved for the current head.",
            actionable=False,
            declared_type="re-enter",
            idempotency_key="approved-head-notice",
        )
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='merge_ready' "
            "WHERE work_unit_id=?",
            (self.unit_id,),
        )
        self.con.execute(
            "INSERT INTO sprint_events "
            "(sprint_id,event_type,actor_kind,payload) "
            "VALUES (?,'review.approved','participant',?)",
            (
                self.sprint_id,
                json.dumps(
                    {
                        "message_id": approval_notice.message_id,
                        "work_unit_id": self.unit_id,
                    }
                ),
            ),
        )
        self.con.commit()

        self.reader.current = pull_request(
            checks="PENDING",
            checks_failed=False,
            head_sha="b" * 40,
        )
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(
            "merge_ready",
            self.con.execute(
                "SELECT disposition FROM sprint_work_units WHERE work_unit_id=?",
                (self.unit_id,),
            ).fetchone()[0],
        )
        self.assertIsNone(
            self.con.execute(
                "SELECT read_at FROM wake_message WHERE message_id=?",
                (approval_notice.message_id,),
            ).fetchone()[0]
        )
        self.assertEqual(
            "pending",
            self.con.execute(
                "SELECT state FROM sprint_wake_outbox WHERE wake_id=?",
                (approval_notice.wake_id,),
            ).fetchone()[0],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events "
                "WHERE event_type='review.approval_invalidated'"
            ).fetchone()[0],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM wake_message "
                "WHERE receiver_shell_id=2 AND idempotency_key LIKE 'pr-%'"
            ).fetchone()[0],
        )

    def test_closed_without_merge_wakes_only_the_owning_developer(self):
        self.reader.current = pull_request(
            state="CLOSED", checks=None, checks_failed=False
        )
        self.register()

        active_recipients = [
            int(row[0])
            for row in self.con.execute(
                "SELECT m.receiver_shell_id FROM wake_message m "
                "JOIN sprint_wake_messages wm USING (message_id) "
                "WHERE m.idempotency_key LIKE 'pr-transition:%'"
            )
        ]
        self.assertEqual([1], active_recipients)
        self.assertEqual(
            [1],
            [
                int(row[0])
                for row in self.con.execute(
                    "SELECT receiver_shell_id FROM wake_message "
                    "WHERE idempotency_key LIKE 'pr-transition:%'"
                )
            ],
        )


class RecoveryAndFailureTest(SprintPRWatcherCase):
    def test_restart_and_unchanged_resume_emit_no_duplicate(self):
        self.register()
        before = tuple(
            self.con.execute(
                "SELECT (SELECT COUNT(*) FROM sprint_pr_transitions),"
                "(SELECT COUNT(*) FROM wake_message "
                "WHERE idempotency_key LIKE 'pr-transition:%'),"
                "(SELECT COUNT(*) FROM sprint_wake_messages wm "
                "JOIN wake_message m USING (message_id) "
                "WHERE m.idempotency_key LIKE 'pr-transition:%')"
            ).fetchone()
        )
        restarted = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=lambda _repository: self.reader,
        )
        self.assertTrue(restarted.poll_once(startup=True))

        lifecycle = sprint_domain.SprintLifecycleStore(self.con)
        lifecycle.transition(
            self.sprint_id,
            "paused",
            sprint_domain.LifecycleActor("participant", 1),
            reason="test",
        )
        calls_before_pause = len(self.reader.get_calls)
        self.assertTrue(restarted.poll_once())
        self.assertEqual(calls_before_pause + 1, len(self.reader.get_calls))
        lifecycle.transition(
            self.sprint_id,
            "armed",
            sprint_domain.LifecycleActor("planner", 3),
        )
        self.assertTrue(restarted.poll_once())

        after = tuple(
            self.con.execute(
                "SELECT (SELECT COUNT(*) FROM sprint_pr_transitions),"
                "(SELECT COUNT(*) FROM wake_message "
                "WHERE idempotency_key LIKE 'pr-transition:%'),"
                "(SELECT COUNT(*) FROM sprint_wake_messages wm "
                "JOIN wake_message m USING (message_id) "
                "WHERE m.idempotency_key LIKE 'pr-transition:%')"
            ).fetchone()
        )
        self.assertEqual(before, after)

    def test_paused_change_is_observed_immediately_and_deduplicated(self):
        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.register()
        lifecycle = sprint_domain.SprintLifecycleStore(self.con)
        lifecycle.transition(
            self.sprint_id,
            "paused",
            sprint_domain.LifecycleActor("participant", 1),
            reason="test",
        )
        self.reader.current = pull_request()
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red"], self._states())
        paused_red_message = self.con.execute(
            "SELECT body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY message_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=red. Your paused Sprint PR went red; fix the failing "
            "checks now; do not wait for the Sprint to resume.",
            paused_red_message["body"],
        )

        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red", "green"], self._states())
        paused_message = self.con.execute(
            "SELECT body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY message_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=green. Your paused Sprint PR is green; judge readiness "
            "and wait for the Sprint to resume.",
            paused_message["body"],
        )
        self.assertNotIn("pass the baton", paused_message["body"])

        lifecycle.transition(
            self.sprint_id,
            "armed",
            sprint_domain.LifecycleActor("planner", 3),
        )
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red", "green"], self._states())
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red", "green"], self._states())

    def test_completed_sprint_does_not_gate_an_active_subscription(self):
        self.register()
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='completed',"
            "completed_at=datetime('now') WHERE sprint_id=?",
            (self.sprint_id,),
        )
        self.con.commit()
        lifecycle = sprint_domain.SprintLifecycleStore(self.con)
        lifecycle.transition(
            self.sprint_id,
            "completed",
            sprint_domain.LifecycleActor("planner", 3),
            terminal_outcome="delivered",
        )
        calls = len(self.reader.get_calls)
        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)

        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(calls + 1, len(self.reader.get_calls))
        self.assertEqual(0, self.reader.list_calls)
        message = self.con.execute(
            "SELECT body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY message_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=green. Your PR is green outside an active Sprint; merge "
            "only under a standing FnB directive that names it, otherwise wait "
            "for one.",
            message["body"],
        )

    def test_aborted_sprint_uses_non_sprint_notification_policy(self):
        self.register()
        self.con.execute(
            "INSERT INTO shells "
            "(shell_id,display_name,shortname,flavor,system_prompt,user_id) "
            "VALUES (4,'FnB','FNB','admin','prompt',1)"
        )
        self.con.commit()
        sprint_domain.SprintLifecycleStore(self.con).abort(
            self.sprint_id,
            sprint_domain.LifecycleActor("fnb", 4),
            reason="the implementation was abandoned",
            terminal_outcome="cancelled",
        )
        wake_count = self.con.execute(
            "SELECT COUNT(*) FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%'"
        ).fetchone()[0]
        self.reader.current = pull_request(
            state="CLOSED", checks=None, checks_failed=False
        )

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["red", "closed"], self._states())
        self.assertEqual(
            ["red", "closed"],
            [
                str(row[0])
                for row in self.con.execute(
                    "SELECT normalized_state FROM pr_subscription_transitions "
                    "ORDER BY transition_id"
                )
            ],
        )
        self.assertEqual(
            wake_count + 1,
            self.con.execute(
                "SELECT COUNT(*) FROM wake_message "
                "WHERE idempotency_key LIKE 'pr-transition:%'"
            ).fetchone()[0],
        )
        message = self.con.execute(
            "SELECT body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY message_id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=closed. Your PR was closed without merge outside an "
            "active Sprint; no action is needed unless the closure was unexpected.",
            message["body"],
        )

    def test_failure_is_durable_backs_off_and_never_invents_state(self):
        self.reader.current = GitHubReadError("rate limit reached")
        self.register()
        self.assertEqual([42], self.reader.get_calls)
        self.assertEqual([], self._states())
        failure = self.con.execute(
            "SELECT payload FROM sprint_events WHERE event_type='pr.poll_failed'"
        ).fetchone()
        payload = json.loads(failure["payload"])
        self.assertEqual(60.0, payload["backoff_seconds"])
        self.assertEqual("rate limit reached", payload["error"])

        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.clock[0] = 59.0
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual([42], self.reader.get_calls)
        self.assertEqual([], self._states())
        self.clock[0] = 60.0
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual([42, 42], self.reader.get_calls)
        self.assertEqual(["green"], self._states())
        active_recipient = self.con.execute(
            "SELECT m.receiver_shell_id FROM wake_message m "
            "JOIN sprint_wake_messages wm USING (message_id) "
            "WHERE m.idempotency_key LIKE 'pr-transition:%'"
        ).fetchone()
        self.assertEqual(1, int(active_recipient[0]))

    def test_consecutive_identical_poll_failures_coalesce_row_and_event(self):
        registration = self.register()
        subscription_id = int(
            self.con.execute(
                "SELECT subscription_id FROM pr_subscriptions "
                "WHERE sprint_registered_pr_id=?",
                (registration.registered_pr_id,),
            ).fetchone()[0]
        )
        self.reader.current = GitHubReadError("network down")

        self.assertTrue(self.watcher.poll_once())
        self.clock[0] = 10.0
        self.assertTrue(self.watcher.poll_once())

        failure = self.con.execute(
            "SELECT subscription_id,failure_count,backoff_seconds,trigger,"
            "error_detail,failed_at,repeat_count,last_seen_at "
            "FROM pr_subscription_poll_failures"
        ).fetchone()
        self.assertEqual(
            (subscription_id, 2, 20.0, "pulse", "network down", 2),
            (
                failure["subscription_id"],
                failure["failure_count"],
                failure["backoff_seconds"],
                failure["trigger"],
                failure["error_detail"],
                failure["repeat_count"],
            ),
        )
        self.assertGreaterEqual(failure["last_seen_at"], failure["failed_at"])
        events = self.con.execute(
            "SELECT payload FROM sprint_events "
            "WHERE event_type='pr.poll_failed' ORDER BY event_id"
        ).fetchall()
        self.assertEqual(1, len(events))
        self.assertEqual(
            {
                "backoff_seconds": 10.0,
                "error": "network down",
                "failure_count": 1,
                "pr_number": 42,
                "registered_pr_id": registration.registered_pr_id,
                "repository": "acme/repo",
                "subscription_id": subscription_id,
                "trigger": "pulse",
            },
            json.loads(events[0]["payload"]),
        )

    def test_error_detail_change_starts_new_failure_row_and_event(self):
        self.register()
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())

        self.clock[0] = 10.0
        self.reader.current = GitHubReadError("credentials expired")
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(
            [("network down", 1), ("credentials expired", 1)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT error_detail,repeat_count "
                    "FROM pr_subscription_poll_failures ORDER BY failure_id"
                )
            ],
        )
        self.assertEqual(
            [("network down", "pulse"), ("credentials expired", "pulse")],
            [
                (payload["error"], payload["trigger"])
                for payload in (
                    json.loads(row[0])
                    for row in self.con.execute(
                        "SELECT payload FROM sprint_events "
                        "WHERE event_type='pr.poll_failed' ORDER BY event_id"
                    )
                )
            ],
        )

    def test_trigger_change_starts_new_failure_row_and_event(self):
        self.reader.current = GitHubReadError("network down")
        self.register()

        self.clock[0] = 10.0
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(
            [("registration", 1), ("pulse", 1)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT trigger,repeat_count "
                    "FROM pr_subscription_poll_failures ORDER BY failure_id"
                )
            ],
        )
        self.assertEqual(
            ["registration", "pulse"],
            [
                json.loads(row[0])["trigger"]
                for row in self.con.execute(
                    "SELECT payload FROM sprint_events "
                    "WHERE event_type='pr.poll_failed' ORDER BY event_id"
                )
            ],
        )

    def test_success_between_identical_failures_starts_new_row_and_event(self):
        self.register()
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())

        self.clock[0] = 10.0
        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertTrue(self.watcher.poll_once())
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["red", "green"], self._states())
        self.assertEqual(
            [(1, 1), (1, 1)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT failure_count,repeat_count "
                    "FROM pr_subscription_poll_failures ORDER BY failure_id"
                )
            ],
        )
        self.assertEqual(
            2,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events WHERE event_type='pr.poll_failed'"
            ).fetchone()[0],
        )

    def test_failed_failure_write_does_not_desync_the_next_coalesce(self):
        registration = self.register()
        subscription_id = int(
            self.con.execute(
                "SELECT subscription_id FROM pr_subscriptions "
                "WHERE sprint_registered_pr_id=?",
                (registration.registered_pr_id,),
            ).fetchone()[0]
        )
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())
        original_write_transaction = sprint_pr_watcher.db_driver.write_transaction
        fail_once = [True]

        @contextmanager
        def flaky_write_transaction(con, label):
            if label == "sprint.pr.poll_failure" and fail_once[0]:
                fail_once[0] = False
                raise sqlite3.OperationalError("database is locked")
            with original_write_transaction(con, label):
                yield

        self.clock[0] = 10.0
        with mock.patch.object(
            sprint_pr_watcher.db_driver,
            "write_transaction",
            flaky_write_transaction,
        ):
            with self.assertRaisesRegex(sqlite3.OperationalError, "database is locked"):
                self.watcher.poll_once()
            self.assertTrue(self.watcher.poll_once())

        self.assertEqual(
            [(subscription_id, 2, 20.0, "network down", 2)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT subscription_id,failure_count,backoff_seconds,"
                    "error_detail,repeat_count FROM pr_subscription_poll_failures"
                )
            ],
        )
        events = self.con.execute(
            "SELECT payload FROM sprint_events "
            "WHERE event_type='pr.poll_failed' ORDER BY event_id"
        ).fetchall()
        self.assertEqual(1, len(events))
        self.assertEqual("network down", json.loads(events[0]["payload"])["error"])
        self.assertEqual(2, self.watcher._backoff[subscription_id].failures)

    def test_success_from_another_watcher_instance_splits_the_failure_episode(self):
        registration = self.register()
        subscription_id = int(
            self.con.execute(
                "SELECT subscription_id FROM pr_subscriptions "
                "WHERE sprint_registered_pr_id=?",
                (registration.registered_pr_id,),
            ).fetchone()[0]
        )
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())
        first_failure = self.con.execute(
            "SELECT last_seen_at FROM pr_subscription_poll_failures"
        ).fetchone()
        recovery_watcher = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=lambda _repository: self.reader,
            monotonic=lambda: self.clock[0],
        )

        with sprint_pr_watcher.db_driver.write_transaction(
            self.con, "test.resume_observation"
        ):
            receipt = recovery_watcher.observe_in_transaction(
                subscription_id,
                pull_request(checks="SUCCESS", checks_failed=False),
                trigger="resume",
                dispatch=False,
            )
        success_at = self.con.execute(
            "SELECT updated_at FROM pr_subscriptions WHERE subscription_id=?",
            (subscription_id,),
        ).fetchone()[0]
        self.assertEqual("green", receipt.normalized_state)
        self.assertGreater(success_at, first_failure["last_seen_at"])

        self.clock[0] = 10.0
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())

        failures = self.con.execute(
            "SELECT failure_count,repeat_count,failed_at,last_seen_at "
            "FROM pr_subscription_poll_failures ORDER BY failure_id"
        ).fetchall()
        self.assertEqual([(1, 1), (1, 1)], [(row[0], row[1]) for row in failures])
        self.assertGreater(failures[1]["failed_at"], success_at)
        self.assertEqual(failures[1]["failed_at"], failures[1]["last_seen_at"])
        self.assertEqual(
            2,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events WHERE event_type='pr.poll_failed'"
            ).fetchone()[0],
        )

    def test_restart_during_failure_streak_keeps_one_row_and_event(self):
        registration = self.register()
        subscription_id = int(
            self.con.execute(
                "SELECT subscription_id FROM pr_subscriptions "
                "WHERE sprint_registered_pr_id=?",
                (registration.registered_pr_id,),
            ).fetchone()[0]
        )
        self.reader.current = GitHubReadError("network down")
        self.assertTrue(self.watcher.poll_once())
        restarted = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=lambda _repository: self.reader,
            monotonic=lambda: self.clock[0],
        )

        self.assertTrue(restarted.poll_once())

        self.assertEqual(
            [(subscription_id, 2, 20.0, 2)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT subscription_id,failure_count,backoff_seconds,"
                    "repeat_count FROM pr_subscription_poll_failures"
                )
            ],
        )
        self.assertEqual(
            1,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_events WHERE event_type='pr.poll_failed'"
            ).fetchone()[0],
        )
        self.assertEqual(2, restarted._backoff[subscription_id].failures)


class EngineWideSubscriptionTest(SprintPRWatcherCase):
    def test_non_sprint_subscription_observes_and_wakes_owning_dev(self):
        receipt = self.watcher.subscribe(
            owner_shell_id=1,
            repository="Acme/Repo",
            pr_number=42,
        )

        self.assertTrue(receipt.created)
        self.assertEqual(
            [(receipt.subscription_id, "red", "a" * 40)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT subscription_id,normalized_state,observed_head_sha "
                    "FROM pr_subscription_transitions"
                )
            ],
        )
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT COUNT(*) FROM sprint_pr_transitions"
            ).fetchone()[0],
        )
        message = self.con.execute(
            "SELECT receiver_shell_id,sprint_id,to_participant_id,declared_type,body "
            "FROM wake_message WHERE idempotency_key LIKE 'pr-transition:%'"
        ).fetchone()
        self.assertEqual(
            (1, None, None, "re-enter"),
            tuple(message)[:4],
        )
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=red. Your PR went red outside an active Sprint; fix it if "
            "it still needs attention, otherwise no action is needed.",
            message["body"],
        )

    def test_no_subscriptions_performs_zero_github_calls(self):
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual([], self.reader.get_calls)
        self.assertEqual([], self.repositories)

    def test_closed_subscription_quiesces_until_resubscribed_after_reopen(self):
        self.reader.current = pull_request(
            state="CLOSED", checks=None, checks_failed=False
        )
        first = self.watcher.subscribe(
            owner_shell_id=1,
            repository="acme/repo",
            pr_number=42,
        )
        calls = len(self.reader.get_calls)

        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual(calls, len(self.reader.get_calls))

        second = self.watcher.subscribe(
            owner_shell_id=1,
            repository="acme/repo",
            pr_number=42,
        )
        self.assertFalse(second.created)
        self.assertEqual(first.subscription_id, second.subscription_id)
        self.assertEqual(calls + 1, len(self.reader.get_calls))
        self.assertEqual(
            [("closed", "a" * 40), ("green", "a" * 40)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT normalized_state,observed_head_sha "
                    "FROM pr_subscription_transitions ORDER BY transition_id"
                )
            ],
        )

        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(calls + 2, len(self.reader.get_calls))
        # Reopened green outside a Sprint is actionable again: the FnB merges
        # on green, so the owner hears the closed fact and then the green one.
        self.assertEqual(
            ["closed", "green"],
            [
                re.search(r"event=([a-z_]+)", str(row[0])).group(1)
                for row in self.con.execute(
                    "SELECT body FROM wake_message "
                    "WHERE idempotency_key LIKE 'pr-transition:%' "
                    "ORDER BY message_id"
                )
            ],
        )

    def test_merged_subscription_is_quiescent_on_pulse(self):
        self.reader.current = pull_request(
            state="MERGED", checks=None, checks_failed=False
        )
        self.watcher.subscribe(
            owner_shell_id=1,
            repository="acme/repo",
            pr_number=42,
        )
        calls = len(self.reader.get_calls)

        self.assertFalse(self.watcher.poll_once())
        self.assertEqual(calls, len(self.reader.get_calls))
        self.assertEqual(
            [("merged", "a" * 40)],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT normalized_state,observed_head_sha "
                    "FROM pr_subscription_transitions ORDER BY transition_id"
                )
            ],
        )

    def test_deleted_shell_cannot_own_a_subscription(self):
        self.con.execute("UPDATE shells SET is_deleted=1 WHERE shell_id=2")
        self.con.commit()
        with self.assertRaisesRegex(
            sprint_domain.SprintInvariantError,
            "live shell",
        ):
            self.watcher.subscribe(
                owner_shell_id=2,
                repository="acme/repo",
                pr_number=42,
            )

        self.assertEqual(
            0,
            self.con.execute("SELECT COUNT(*) FROM pr_subscriptions").fetchone()[0],
        )
        self.assertEqual([], self.reader.get_calls)

    def test_sprint_registration_can_attach_an_existing_subscription(self):
        with sprint_pr_watcher.db_driver.write_transaction(
            self.con, "test.subscribe"
        ):
            generic = self.watcher.subscriptions.subscribe(
                owner_shell_id=1,
                repository="acme/repo",
                pr_number=42,
            )

        registered = self.register()

        linked = self.con.execute(
            "SELECT subscription_id,sprint_registered_pr_id "
            "FROM pr_subscriptions WHERE repository='acme/repo' AND pr_number=42"
        ).fetchone()
        self.assertEqual(generic.subscription_id, linked["subscription_id"])
        self.assertEqual(registered.registered_pr_id, linked["sprint_registered_pr_id"])
        self.assertEqual([42], self.reader.get_calls)


class WatcherHeartbeatTest(SprintPRWatcherCase):
    def service(self) -> sprint_pr_watcher.SprintPRWatcherService:
        return sprint_pr_watcher.SprintPRWatcherService(
            ROOT / "unused.db",
            repo_root=ROOT,
        )

    def test_zero_subscription_start_pulse_records_current_and_history(self):
        heartbeat = sprint_pr_watcher.WatcherHeartbeat(
            self.con,
            interval_seconds=5,
        )

        self.assertFalse(
            self.service()._pulse(self.watcher, heartbeat, startup=True)
        )

        current = self.con.execute(
            "SELECT name,interval_s FROM daemon_heartbeats "
            "WHERE name='sprint-pr-watcher'"
        ).fetchone()
        history = self.con.execute(
            "SELECT name,subscriptions_scanned FROM daemon_heartbeat_history "
            "ORDER BY heartbeat_id"
        ).fetchall()
        self.assertEqual(("sprint-pr-watcher", 5), tuple(current))
        self.assertEqual([("sprint-pr-watcher", 0)], [tuple(row) for row in history])
        self.assertEqual([], self.reader.get_calls)
        # Discovery lists once per pass; no subscription means no exact read.
        self.assertEqual([None], self.repositories)

    def test_each_repository_group_beats_with_cumulative_scan_count(self):
        with sprint_pr_watcher.db_driver.write_transaction(
            self.con, "test.heartbeat-subscriptions"
        ):
            self.watcher.subscriptions.subscribe(
                owner_shell_id=1,
                repository="acme/one",
                pr_number=42,
            )
            self.watcher.subscriptions.subscribe(
                owner_shell_id=1,
                repository="acme/two",
                pr_number=43,
            )
        self.reader.by_number = {
            42: pull_request(number=42),
            43: pull_request(number=43),
        }
        ticks = iter((0.0, 61.0, 122.0))
        heartbeat = sprint_pr_watcher.WatcherHeartbeat(
            self.con,
            interval_seconds=5,
            monotonic=lambda: next(ticks),
        )

        self.assertTrue(
            self.service()._pulse(self.watcher, heartbeat, startup=True)
        )

        history = self.con.execute(
            "SELECT subscriptions_scanned FROM daemon_heartbeat_history "
            "WHERE name='sprint-pr-watcher' ORDER BY heartbeat_id"
        ).fetchall()
        self.assertEqual([0, 1, 2], [row[0] for row in history])
        self.assertEqual(["acme/one", "acme/two", None], self.repositories)

    def test_history_uses_sixty_second_cadence_between_start_rows(self):
        ticks = iter((0.0, 5.0, 5.0, 60.0, 60.0))
        heartbeat = sprint_pr_watcher.WatcherHeartbeat(
            self.con,
            interval_seconds=5,
            monotonic=lambda: next(ticks),
        )
        service = self.service()

        service._pulse(self.watcher, heartbeat, startup=True)
        service._pulse(self.watcher, heartbeat, startup=False)
        self.assertEqual(
            1,
            self.con.execute(
                "SELECT COUNT(*) FROM daemon_heartbeat_history "
                "WHERE name='sprint-pr-watcher'"
            ).fetchone()[0],
        )

        service._pulse(self.watcher, heartbeat, startup=False)
        self.assertEqual(
            [0, 0],
            [
                row[0]
                for row in self.con.execute(
                    "SELECT subscriptions_scanned "
                    "FROM daemon_heartbeat_history "
                    "WHERE name='sprint-pr-watcher' ORDER BY heartbeat_id"
                )
            ],
        )

    def test_service_restart_appends_history_without_erasing_prior_gap(self):
        with sprint_pr_watcher.db_driver.write_transaction(
            self.con, "test.prior-heartbeat"
        ):
            self.con.execute(
                "INSERT INTO daemon_heartbeat_history "
                "(name,beat_at,subscriptions_scanned) "
                "VALUES ('sprint-pr-watcher','2026-08-01 00:00:00',9)"
            )
        heartbeat = sprint_pr_watcher.WatcherHeartbeat(
            self.con,
            interval_seconds=5,
        )

        self.service()._pulse(self.watcher, heartbeat, startup=True)

        history = self.con.execute(
            "SELECT beat_at,subscriptions_scanned FROM daemon_heartbeat_history "
            "WHERE name='sprint-pr-watcher' ORDER BY heartbeat_id"
        ).fetchall()
        self.assertEqual(("2026-08-01 00:00:00", 9), tuple(history[0]))
        self.assertEqual(0, history[1]["subscriptions_scanned"])
        self.assertNotEqual(history[0]["beat_at"], history[1]["beat_at"])


class BatchAndNormalizationTest(SprintPRWatcherCase):
    def test_multiple_registered_prs_share_one_repository_list_read(self):
        self.reader.by_number = {42: pull_request(number=42)}
        self.register(number=42)
        self.reader.by_number[43] = pull_request(number=43)
        self.register(number=43)
        get_count = len(self.reader.get_calls)

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(1, self.reader.list_calls)
        self.assertEqual(get_count, len(self.reader.get_calls))
        self.assertEqual(
            [(42, "red"), (43, "red")],
            [
                tuple(row)
                for row in self.con.execute(
                    "SELECT p.pr_number,t.normalized_state "
                    "FROM sprint_registered_prs p "
                    "JOIN sprint_pr_transitions t USING (registered_pr_id) "
                    "ORDER BY p.pr_number"
                )
            ],
        )

    def test_batch_read_restores_missing_base_sha_only_for_subscriptions(self):
        self.reader.by_number = {
            42: pull_request(number=42),
            43: pull_request(number=43),
        }
        self.register(number=42)
        self.register(number=43)
        self.reader.listed_by_number = {
            number: replace(item, base_sha=None)
            for number, item in self.reader.by_number.items()
        }
        get_count = len(self.reader.get_calls)

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(1, self.reader.list_calls)
        self.assertEqual([42, 43], self.reader.get_calls[get_count:])
        self.assertEqual(
            [(42, "c" * 40), (43, "c" * 40)],
            [
                (
                    int(row["pr_number"]),
                    json.loads(row["evidence"])["base_sha"],
                )
                for row in self.con.execute(
                    "SELECT registered.pr_number,transition.evidence "
                    "FROM sprint_registered_prs registered "
                    "JOIN sprint_pr_transitions transition "
                    "USING (registered_pr_id) ORDER BY registered.pr_number"
                )
            ],
        )

    def test_normalized_state_precedence_is_literal(self):
        closed_with_merge_evidence = replace(
            pull_request(state="CLOSED", checks=None, checks_failed=False),
            merged_at="2026-07-31T20:00:00Z",
            merge_sha="b" * 40,
        )
        cases = (
            (pull_request(state="MERGED", checks="FAILURE"), "merged"),
            (closed_with_merge_evidence, "merged"),
            (pull_request(state="CLOSED", checks="SUCCESS"), "closed"),
            (pull_request(), "red"),
            (pull_request(checks="SUCCESS", checks_failed=False), "green"),
            (pull_request(checks="PENDING", checks_failed=False), "pending"),
            (pull_request(checks=None, checks_failed=False), "created"),
        )
        for observed, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(expected, sprint_pr_watcher.normalize_state(observed))

    def test_service_default_is_the_five_second_subscription_pulse(self):
        service = sprint_pr_watcher.SprintPRWatcherService(
            ROOT / "unused.db", repo_root=ROOT
        )
        self.assertEqual(5.0, service.pulse_seconds)
        self.assertEqual(60.0, service.history_seconds)


class OwnerMergedAndGreenWakeTest(SprintPRWatcherCase):
    """Spec #188: merged owner facts everywhere; non-Sprint green only after red."""

    def _wake_events(self) -> list[str]:
        events = []
        for row in self.con.execute(
            "SELECT body FROM wake_message "
            "WHERE idempotency_key LIKE 'pr-transition:%' ORDER BY message_id"
        ):
            events.append(re.search(r"event=([a-z_]+)", str(row[0])).group(1))
        return events

    def _last_wake(self) -> sqlite3.Row:
        return self.con.execute(
            "SELECT receiver_shell_id,declared_type,idempotency_key,body "
            "FROM wake_message WHERE idempotency_key LIKE 'pr-transition:%' "
            "ORDER BY message_id DESC LIMIT 1"
        ).fetchone()

    def test_merged_outside_sprint_wakes_owner_with_merge_evidence(self):
        receipt = self.watcher.subscribe(
            owner_shell_id=1, repository="acme/repo", pr_number=42
        )
        self.assertEqual(["red"], self._wake_events())
        self.reader.current = pull_request(
            state="MERGED", checks="SUCCESS", checks_failed=False
        )

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["red", "merged"], self._wake_events())
        wake = self._last_wake()
        self.assertEqual((1, "re-enter"), tuple(wake)[:2])
        transition_key = self.con.execute(
            "SELECT transition_key FROM pr_subscription_transitions "
            "WHERE normalized_state='merged'"
        ).fetchone()[0]
        self.assertEqual(
            f"pr-transition:{transition_key}:shell:1", wake["idempotency_key"]
        )
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=merged, merge_sha="
            + "b" * 40
            + ". Your PR was merged outside an active Sprint; verify the remote "
            "merged fact, follow the git skill's after-merge cleanup on the exact "
            "Active Session base, delete only the proven-merged local feature "
            "branch, and update current state.",
            wake["body"],
        )
        self.assertEqual(
            0,
            self.con.execute("SELECT COUNT(*) FROM sprint_pr_transitions").fetchone()[0],
        )

        # Terminal: the pulse no longer reads GitHub, and a registration replay
        # re-observes the same merged state without a second fact.
        calls = len(self.reader.get_calls)
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual(calls, len(self.reader.get_calls))
        replay = self.watcher.subscribe(
            owner_shell_id=1, repository="acme/repo", pr_number=42
        )
        self.assertFalse(replay.created)
        self.assertEqual(receipt.subscription_id, replay.subscription_id)
        self.assertEqual(calls + 1, len(self.reader.get_calls))
        self.assertEqual(["red", "merged"], self._wake_events())
        self.assertEqual(
            2,
            self.con.execute(
                "SELECT COUNT(*) FROM pr_subscription_transitions"
            ).fetchone()[0],
        )

    def test_merged_in_armed_sprint_wakes_owner_with_handoff_instruction(self):
        self.register()
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='merge_ready' "
            "WHERE work_unit_id=?",
            (self.unit_id,),
        )
        self.con.commit()
        self.reader.current = pull_request(
            state="MERGED", checks="SUCCESS", checks_failed=False
        )

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["red", "merged"], self._wake_events())
        wake = self._last_wake()
        self.assertEqual(1, wake["receiver_shell_id"])
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=merged, merge_sha="
            + "b" * 40
            + ". Your active Sprint PR was merged; inspect the registered PR and "
            "follow the sprint_dev post-merge cleanup/handoff. Do not wait for "
            "another PR fact or ask the Planner to relay it.",
            wake["body"],
        )
        # The existing Sprint merge projection is untouched by the owner fact.
        self.assertEqual(
            "completed",
            self.con.execute(
                "SELECT disposition FROM sprint_work_units WHERE work_unit_id=?",
                (self.unit_id,),
            ).fetchone()[0],
        )
        self.assertEqual(["red", "merged"], self._states())

    def test_merged_in_completed_sprint_uses_the_outside_sprint_text(self):
        self.register()
        self.con.execute(
            "UPDATE sprint_work_units SET disposition='completed',"
            "completed_at=datetime('now') WHERE sprint_id=?",
            (self.sprint_id,),
        )
        self.con.commit()
        sprint_domain.SprintLifecycleStore(self.con).transition(
            self.sprint_id,
            "completed",
            sprint_domain.LifecycleActor("planner", 3),
            terminal_outcome="delivered",
        )
        self.reader.current = pull_request(
            state="MERGED", checks="SUCCESS", checks_failed=False
        )

        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["red", "merged"], self._wake_events())
        self.assertEqual(
            "GitHub PR event: repository=acme/repo, number=42, head_sha="
            + "a" * 40
            + ", event=merged, merge_sha="
            + "b" * 40
            + ". Your PR was merged outside an active Sprint; verify the remote "
            "merged fact, follow the git skill's after-merge cleanup on the exact "
            "Active Session base, delete only the proven-merged local feature "
            "branch, and update current state.",
            self._last_wake()["body"],
        )

    def test_green_outside_sprint_wakes_on_first_green_and_on_recovery(self):
        self.reader.current = pull_request(checks="PENDING", checks_failed=False)
        self.watcher.subscribe(owner_shell_id=1, repository="acme/repo", pr_number=42)
        self.assertEqual([], self._wake_events())

        # Outside a Sprint the FnB merges on green, so the first green is the
        # actionable fact — not only a red->green recovery.
        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green"], self._wake_events())
        self.assertIn(
            "event=green. Your PR is green outside an active Sprint; merge only "
            "under a standing FnB directive that names it",
            self._last_wake()["body"],
        )

        self.reader.current = pull_request()
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red"], self._wake_events())

        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual(["green", "red", "green"], self._wake_events())

        # Every observation is durable, pending included.
        self.assertEqual(
            ["pending", "green", "red", "green"],
            [
                str(row[0])
                for row in self.con.execute(
                    "SELECT normalized_state FROM pr_subscription_transitions "
                    "ORDER BY transition_id"
                )
            ],
        )

    def test_green_in_armed_sprint_still_wakes_after_pending(self):
        self.reader.current = pull_request(checks="PENDING", checks_failed=False)
        self.register()
        self.assertEqual([], self._wake_events())

        self.reader.current = pull_request(checks="SUCCESS", checks_failed=False)
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["green"], self._wake_events())
        self.assertIn(
            "Your active Sprint PR is green; judge readiness",
            self._last_wake()["body"],
        )


class DiscoveryRetryMigrationTest(unittest.TestCase):
    def test_existing_watermark_is_preserved_without_seeding_history(self):
        migration = SCRIPTS.parent / "migrations" / "0299_pr_discovery_retries.sql"
        with closing(sqlite3.connect(":memory:")) as con:
            apply_schema(con, through="0298_review_materiality.sql")
            con.execute(
                "INSERT INTO pr_discovery_watermarks (repository,pr_number) "
                "VALUES ('acme/repo',42)"
            )
            con.executescript(migration.read_text())
            self.assertEqual(
                [], con.execute("SELECT * FROM pr_discovery_retries").fetchall()
            )
            con.execute("INSERT INTO pr_discovery_retries VALUES ('acme/repo',9)")
            con.executescript(migration.read_text())
            self.assertEqual(
                [("acme/repo", 42, 9)],
                con.execute(
                    "SELECT repository,w.pr_number,r.pr_number "
                    "FROM pr_discovery_watermarks w JOIN pr_discovery_retries r "
                    "USING (repository)"
                ).fetchall(),
            )
            self.assertEqual([], con.execute("PRAGMA foreign_key_check").fetchall())


class TrailerDiscoveryTest(SprintPRWatcherCase):
    """Every PR a shell authored is subscribed to that shell, from its commit trailer."""

    def setUp(self) -> None:
        super().setUp()
        self.authors: dict[str, str | None] = {}
        self.attribution_calls: list[str] = []

        def commit_shell(sha: str) -> str | None:
            self.attribution_calls.append(sha)
            if sha not in self.authors:
                raise LookupError(f"commit {sha} is not local")
            return self.authors[sha]

        self.watcher = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=self.watcher.reader_factory,
            monotonic=lambda: self.clock[0],
            commit_shell=commit_shell,
            discovery_seconds=60.0,
        )

    def _subscriptions(self) -> list[tuple]:
        return [
            tuple(row)
            for row in self.con.execute(
                "SELECT owner_shell_id,repository,pr_number FROM pr_subscriptions "
                "ORDER BY subscription_id"
            )
        ]

    def _wakes(self) -> list[tuple]:
        return [
            (int(row["receiver_shell_id"]), str(row["body"]))
            for row in self.con.execute(
                "SELECT receiver_shell_id,body FROM wake_message "
                "WHERE idempotency_key LIKE 'pr-transition:%' ORDER BY message_id"
            )
        ]

    def _list(self, *prs: PullRequest) -> None:
        self.reader.listed_by_number = {pr.number: pr for pr in prs}
        self.reader.by_number = {pr.number: pr for pr in prs}

    def _watermark(self) -> int | None:
        row = self.con.execute(
            "SELECT pr_number FROM pr_discovery_watermarks WHERE repository='acme/repo'"
        ).fetchone()
        return None if row is None else int(row[0])

    def test_open_pr_is_subscribed_to_its_author_and_wakes_owner(self):
        self.authors = {"d" * 40: "dev1"}
        self._list(pull_request(number=7, head_sha="d" * 40))

        self.assertEqual(1, self.watcher.discover_once(force=True))

        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())
        self.assertEqual([None], self.repositories[:1])
        [(receiver, body)] = self._wakes()
        self.assertEqual(1, receiver)
        self.assertIn("number=7", body)
        self.assertIn("event=red", body)
        self.assertEqual(7, self._watermark())

        # Already subscribed: the next pass changes nothing.
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())

    def _discover_green(self) -> PullRequest:
        pr = pull_request(checks="SUCCESS", checks_failed=False)
        self.authors = {"a" * 40: "dev1"}
        self._list(pr)
        self.assertEqual(1, self.watcher.discover_once(force=True))
        self.assertTrue(self.watcher.poll_once())
        self.assertEqual([], self._states())
        return pr

    def _request_review(self, registered_pr_id: int):
        return self.watcher.review_loop.request_review(
            self.sprint_id, registered_pr_id, 1,
            intent="submit", idempotency_key="after-discovery",
        )

    def test_link_confirms_discovered_green_once_without_another_owner_wake(self):
        green = self._discover_green()
        self._list(replace(green, base_sha="d" * 40))
        registration = self.register()
        self.assertTrue(self.watcher.poll_once())
        self.assertTrue(self.watcher.poll_once())

        self.assertEqual(["green"], self._states())
        [generic] = self.con.execute("SELECT * FROM pr_subscription_transitions")
        [linked] = self.con.execute("SELECT * FROM sprint_pr_transitions")
        self.assertEqual(generic["transition_key"], linked["transition_key"])
        self.assertEqual(green.head_sha, linked["observed_head_sha"])
        self.assertEqual(green.base_sha, json.loads(generic["evidence"])["base_sha"])
        self.assertEqual("d" * 40, json.loads(linked["evidence"])["base_sha"])
        [event] = self.con.execute(
            "SELECT payload FROM sprint_events WHERE event_type='pr.transition'"
        )
        self.assertEqual(generic["transition_id"], json.loads(event[0])["transition_id"])
        self.assertTrue(self._request_review(registration.registered_pr_id).created)
        self.assertEqual([1], [receiver for receiver, _ in self._wakes()])

    def test_link_waits_for_successful_poll_after_registration_read_failure(self):
        green = self._discover_green()
        self.reader.current = GitHubReadError("offline")
        registration = self.register()
        self.assertEqual([], self._states())
        with self.assertRaisesRegex(sprint_domain.SprintInvariantError, "no observation"):
            self._request_review(registration.registered_pr_id)

        self.reader.current = green
        self.clock[0] = 60.0
        self.watcher.poll_once()
        self.watcher.poll_once()
        self.assertEqual(["green"], self._states())
        self.assertEqual(1, len(self._wakes()))

    def test_link_during_generic_read_waits_for_a_post_link_observation(self):
        green = self._discover_green()

        def link_while_reading(number):
            self.watcher.registration.register(
                self.sprint_id, owner_shell_id=1, repository="acme/repo",
                pr_number=number, work_unit_ids=(self.unit_id,), notify_service=False,
            )
            return green

        with mock.patch.object(self.reader, "get", side_effect=link_while_reading):
            self.watcher.poll_once()
        self.assertEqual([], self._states())
        self._list(replace(green, checks="PENDING"))
        self.watcher.poll_once()
        self.assertEqual(["pending"], self._states())

    def test_link_batch_rechecks_listed_green_before_first_sprint_observation(self):
        green = self._discover_green()
        self.reader.current = GitHubReadError("offline")
        registration = self.register()
        self.clock[0] = 60.0
        self.reader.current = green
        other = pull_request(number=43)
        self._list(green, other)
        self.reader.by_number[42] = replace(green, checks="PENDING")
        self.watcher.subscribe(owner_shell_id=1, repository="acme/repo", pr_number=43)

        self.watcher.poll_once()
        self.watcher.poll_once()
        self.assertEqual(["pending"], self._states())
        with self.assertRaisesRegex(sprint_domain.SprintInvariantError, "pending"):
            self._request_review(registration.registered_pr_id)

    def test_link_records_only_the_new_red_head_and_review_stays_gated(self):
        self._discover_green()
        self._list(pull_request(head_sha="d" * 40))
        registration = self.register()
        self.watcher.poll_once()
        self.assertEqual(["red"], self._states())
        with self.assertRaisesRegex(sprint_domain.SprintInvariantError, "red @ ddddddd"):
            self._request_review(registration.registered_pr_id)
        self.assertEqual(2, len(self._wakes()))
        self.assertIn("event=red", self._wakes()[-1][1])

    def test_link_after_closure_stays_terminal_without_replaying_green(self):
        green = self._discover_green()
        self._list(replace(green, state="CLOSED"))
        self.watcher.poll_once()
        registration = self.register()
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual(["closed"], self._states())
        self.assertEqual(2, len(self._wakes()))
        with self.assertRaisesRegex(sprint_domain.SprintInvariantError, "closed"):
            self._request_review(registration.registered_pr_id)

    def test_link_cannot_revive_a_merged_subscription_with_stale_green(self):
        green = self._discover_green()
        self._list(replace(green, state="MERGED", merge_sha="b" * 40))
        self.watcher.poll_once()
        self._list(green)
        registration = self.register()
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual([], self._states())
        self.assertEqual(2, len(self._wakes()))
        with self.assertRaisesRegex(sprint_domain.SprintInvariantError, "no observation"):
            self._request_review(registration.registered_pr_id)

    def test_any_shell_flavor_owns_the_pr_it_authored(self):
        self.authors = {"e" * 40: "pln1"}
        self._list(pull_request(number=8, head_sha="e" * 40))

        self.assertEqual(1, self.watcher.discover_once(force=True))

        self.assertEqual([(3, "acme/repo", 8)], self._subscriptions())
        self.assertEqual([3], [receiver for receiver, _ in self._wakes()])

    def test_unattributed_or_unknown_author_is_not_subscribed(self):
        self.authors = {"d" * 40: None, "e" * 40: "ghost"}
        self._list(
            pull_request(number=7, head_sha="d" * 40),
            pull_request(number=8, head_sha="e" * 40),
        )

        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual([], self._subscriptions())

        # A definitive "no shell trailer" answer is cached per head commit.
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(1, self.attribution_calls.count("d" * 40))

    def _restart_watcher(self) -> None:
        self.watcher = sprint_pr_watcher.SprintPRWatcher(
            self.con,
            repo_root=ROOT,
            reader_factory=self.watcher.reader_factory,
            monotonic=lambda: self.clock[0],
            commit_shell=self.watcher.commit_shell,
        )

    def test_commit_not_yet_local_is_retried_next_pass(self):
        self._list(pull_request(number=7, head_sha="d" * 40))

        self.assertEqual(0, self.watcher.discover_once(force=True))
        self._restart_watcher()
        self.authors = {"d" * 40: "dev1"}
        self.assertEqual(1, self.watcher.discover_once(force=True))

        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(1, len(self._wakes()))

    def test_missing_open_head_then_merge_survives_restart_without_history(self):
        self._list(pull_request(number=4, state="CLOSED"))
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(4, self._watermark())

        pr = pull_request(number=9, head_sha="d" * 40)
        self._list(pr)
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(9, self._watermark())
        self._restart_watcher()

        self.authors = {"d" * 40: "dev1", "a" * 40: "pln1"}
        self._list(
            replace(pr, state="MERGED", merge_sha="b" * 40),
            pull_request(number=8, state="MERGED"),
            pull_request(number=4, state="CLOSED"),
        )
        self.assertEqual(1, self.watcher.discover_once(force=True))
        self._restart_watcher()
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertFalse(self.watcher.poll_once())
        self.assertEqual([(1, "acme/repo", 9)], self._subscriptions())
        [(receiver, body)] = self._wakes()
        self.assertEqual(1, receiver)
        self.assertIn("event=merged", body)
        self.assertIn("merge_sha=" + "b" * 40, body)
        self.assertEqual(["d" * 40] * 2, self.attribution_calls)

    def test_retry_uses_current_head_across_gaps_and_later_watermarks(self):
        # Even on the first pass an open PR is eligible, unlike historic merges.
        self._list(pull_request(number=7), pull_request(number=9, state="MERGED"))
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.authors = {"e" * 40: "pln1"}
        self._list(pull_request(number=12, state="MERGED", head_sha="e" * 40))
        self.assertEqual(1, self.watcher.discover_once(force=True))
        self.assertEqual(12, self._watermark())

        self._restart_watcher()
        self._list(
            pull_request(number=7, state="CLOSED", head_sha="d" * 40),
            pull_request(number=9, state="MERGED"),
            pull_request(number=11, state="CLOSED"),
        )
        self.authors["a" * 40] = "pln1"
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.authors["d" * 40] = "dev1"
        self.assertEqual(1, self.watcher.discover_once(force=True))
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(
            [(3, "acme/repo", 12), (1, "acme/repo", 7)], self._subscriptions()
        )
        self.assertEqual(2, len(self._wakes()))
        self.assertIn("event=closed", self._wakes()[-1][1])
        self.assertEqual(12, self._watermark())

    def test_definitive_unowned_results_retire_only_their_own_retries(self):
        self._list(pull_request(number=4, state="CLOSED"))
        self.watcher.discover_once(force=True)
        self._list(
            pull_request(number=7, state="MERGED", head_sha="d" * 40),
            pull_request(number=8, head_sha="e" * 40),
            pull_request(number=9, state="MERGED", head_sha="f" * 40),
        )
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.authors = {"d" * 40: None, "e" * 40: "ghost"}
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self._restart_watcher()
        self.authors = {"a" * 40: "pln1", "f" * 40: "dev1"}
        self._list(
            pull_request(number=7, state="MERGED"),
            pull_request(number=8, state="CLOSED"),
            pull_request(number=9, state="MERGED", head_sha="f" * 40),
        )
        self.assertEqual(1, self.watcher.discover_once(force=True))
        self.assertEqual([(1, "acme/repo", 9)], self._subscriptions())
        self.assertEqual(1, len(self._wakes()))
        self.assertEqual(
            [], self.con.execute("SELECT * FROM pr_discovery_retries").fetchall()
        )

    def test_watermark_cannot_advance_if_missing_head_retry_write_fails(self):
        self._list(pull_request(number=4, state="CLOSED"))
        self.watcher.discover_once(force=True)
        self.con.execute(
            "CREATE TEMP TRIGGER reject_retry BEFORE INSERT ON pr_discovery_retries "
            "BEGIN SELECT RAISE(ABORT, 'retry failed'); END"
        )
        self._list(replace(pull_request(number=9), head_sha=None))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "retry failed"):
            self.watcher.discover_once(force=True)
        self.assertEqual(4, self._watermark())
        self.assertEqual([], self._subscriptions())

    def test_first_pass_never_replays_merged_history(self):
        self.authors = {"d" * 40: "dev1", "e" * 40: "dev1"}
        merged = pull_request(number=5, state="MERGED", head_sha="d" * 40,
                              checks=None, checks_failed=False)
        self._list(merged, pull_request(number=4, head_sha="e" * 40))

        self.assertEqual(1, self.watcher.discover_once(force=True))

        self.assertEqual([(1, "acme/repo", 4)], self._subscriptions())
        self.assertEqual(5, self._watermark())

    def test_pr_opened_and_merged_between_passes_still_wakes_owner(self):
        self.authors = {"d" * 40: "dev1", "e" * 40: "dev1"}
        self._list(pull_request(number=4, state="CLOSED", head_sha="d" * 40,
                                checks=None, checks_failed=False))
        self.assertEqual(0, self.watcher.discover_once(force=True))
        self.assertEqual(4, self._watermark())

        merged = pull_request(number=9, state="MERGED", head_sha="e" * 40,
                              checks=None, checks_failed=False)
        self._list(merged)
        self.assertEqual(1, self.watcher.discover_once(force=True))

        self.assertEqual([(1, "acme/repo", 9)], self._subscriptions())
        [(receiver, body)] = self._wakes()
        self.assertEqual(1, receiver)
        self.assertIn("event=merged", body)
        self.assertEqual(9, self._watermark())

    def test_discovery_is_interval_bound_and_survives_read_failure(self):
        self.authors = {"a" * 40: "dev1"}
        self.reader.current = GitHubReadError("rate limit reached")

        self.assertEqual(0, self.watcher.discover_once())
        self.assertEqual(1, self.reader.list_calls)
        self.assertEqual([], self._subscriptions())

        pr = pull_request(number=7)
        self.reader.current = pr
        self._list(pr)
        self.clock[0] = 30.0
        self.assertEqual(0, self.watcher.discover_once())
        self.assertEqual(1, self.reader.list_calls)

        self.clock[0] = 61.0
        self.assertEqual(1, self.watcher.discover_once())
        self.assertEqual(2, self.reader.list_calls)
        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())

    def test_discovery_never_steals_an_existing_subscription(self):
        self.authors = {"a" * 40: "pln1"}
        self.reader.current = pull_request(number=7)
        self.watcher.subscribe(owner_shell_id=1, repository="acme/repo", pr_number=7)
        self._list(self.reader.current)

        self.assertEqual(0, self.watcher.discover_once(force=True))

        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())
        self.assertEqual(1, len(self._wakes()))

    def test_service_pulse_runs_discovery_even_when_polling_fails(self):
        self.authors = {"a" * 40: "dev1"}
        self._list(pull_request(number=7))
        heartbeat = sprint_pr_watcher.WatcherHeartbeat(self.con, interval_seconds=5)
        service = sprint_pr_watcher.SprintPRWatcherService(
            ROOT / "unused.db", repo_root=ROOT
        )

        with mock.patch.object(
            self.watcher, "poll_once", side_effect=RuntimeError("poisoned row")
        ), self.assertRaises(RuntimeError):
            service._pulse(self.watcher, heartbeat, startup=True)

        self.assertEqual([(1, "acme/repo", 7)], self._subscriptions())


class CommitShellShortnameTest(unittest.TestCase):
    def test_reads_first_shell_trailer_from_local_commit(self):
        import shutil
        import subprocess
        import tempfile

        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        env = {
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x",
            "HOME": str(root), "PATH": "/usr/bin:/bin",
        }

        def git(*args) -> str:
            return subprocess.run(
                ["git", "-C", str(root), *args], check=True,
                capture_output=True, text=True, env=env,
            ).stdout.strip()

        git("init", "-q", "-b", "main")
        git("commit", "-q", "--allow-empty", "-m", "operator commit")
        bare = git("rev-parse", "HEAD")
        git(
            "commit", "-q", "--allow-empty", "-m",
            "shell commit\n\n"
            "Co-Authored-By: Code-02 <DEV4@subfloor.local>\n"
            "Co-Authored-By: Review-01 <REV1@subfloor.local>",
        )
        attributed = git("rev-parse", "HEAD")

        self.assertEqual(
            "dev4", sprint_pr_watcher.commit_shell_shortname(root, attributed)
        )
        self.assertIsNone(sprint_pr_watcher.commit_shell_shortname(root, bare))
        with self.assertRaises(LookupError):
            sprint_pr_watcher.commit_shell_shortname(root, "f" * 40)


if __name__ == "__main__":
    unittest.main()


class CliSeatOwnerWakeTest(SprintPRWatcherCase):
    """Flag #823: PR owner facts for a CLI owner reach its inbox, never a
    browser turn; a GUI owner keeps its browser wake (decision #424)."""

    ADMIN, CLI_DEV, GUI_DEV = 9, 7, 8

    def setUp(self) -> None:
        super().setUp()
        self.con.executemany(
            "INSERT INTO shells "
            "(shell_id,display_name,shortname,flavor,system_prompt,user_id) "
            "VALUES (?,?,?,?,'prompt',1)",
            (
                (self.ADMIN, "Admin", "admin", "admin"),
                (self.CLI_DEV, "Dev Seven", "DEV7", "dev"),
                (self.GUI_DEV, "Dev Eight", "DEV8", "dev"),
            ),
        )
        self.con.commit()
        self.seats = {"DEV7": ["tui"], "DEV8": ["gui"]}
        self.probed: list[str] = []

    def deliver(self):
        import sprint_message_delivery as delivery

        observed: list[str] = []

        def probe(shortname):
            self.probed.append(shortname)
            return self.seats.get(shortname, [])

        outcome = delivery.SprintWakeDeliveryService(
            self.con, process_seats=probe
        ).deliver_once(
            "cli-seat-worker",
            lambda conversation, _prompt, _key: (
                observed.append(conversation) or "native-run"
            ),
        )
        return outcome, observed

    def inbox(self, shell_id):
        return [
            tuple(row)
            for row in self.con.execute(
                "SELECT from_shell_id,kind,body FROM shell_messages "
                "WHERE to_shell_id=? ORDER BY message_id",
                (shell_id,),
            )
        ]

    def conversations(self, shell_id):
        return self.con.execute(
            "SELECT count(*) FROM conversations WHERE shell_id=?", (shell_id,)
        ).fetchone()[0]

    def test_admin_owner_facts_go_to_inbox_without_any_browser_chat(self):
        with mock.patch.dict("os.environ", {"SC_SEAT": "gui"}):
            self.watcher.subscribe(
                owner_shell_id=self.ADMIN, repository="acme/repo", pr_number=42
            )
            outcome, observed = self.deliver()
            self.reader.current = pull_request(
                state="MERGED", checks="SUCCESS", checks_failed=False
            )
            self.assertTrue(self.watcher.poll_once())
            merged, merged_observed = self.deliver()

        self.assertEqual(("inbox", "inbox"), (outcome.state, merged.state))
        self.assertEqual([], observed + merged_observed)
        self.assertEqual([], self.probed)  # Admin is CLI by flavor alone
        self.assertEqual(0, self.conversations(self.ADMIN))
        self.assertIsNone(
            self.con.execute(
                "SELECT 1 FROM active_shell_chats WHERE shell_id=?", (self.ADMIN,)
            ).fetchone()
        )
        inbox = self.inbox(self.ADMIN)
        self.assertEqual(2, len(inbox))
        self.assertEqual({(self.ADMIN, "shell")}, {row[:2] for row in inbox})
        self.assertIn("event=red", inbox[0][2])
        self.assertIn("event=merged", inbox[1][2])
        states = self.con.execute(
            "SELECT w.state,w.last_error,m.delivered_at FROM sprint_wake_outbox w "
            "JOIN sprint_wake_messages j USING(wake_id) "
            "JOIN wake_message m USING(message_id) "
            "WHERE m.receiver_shell_id=?",
            (self.ADMIN,),
        ).fetchall()
        self.assertEqual({"cancelled"}, {row[0] for row in states})
        self.assertTrue(
            all("CLI inbox" in row[1] and "(admin seat)" in row[1] for row in states)
        )
        self.assertTrue(all(row[2] for row in states))
        self.assertEqual(
            0,
            self.con.execute(
                "SELECT count(*) FROM sprint_wake_attempts a JOIN sprint_wake_outbox w "
                "USING(wake_id) WHERE w.receiver_shell_id=?",
                (self.ADMIN,),
            ).fetchone()[0],
        )
        # Settled once: nothing left to retry or boot later.
        self.assertIsNone(self.deliver()[0])

    def test_cli_dev_owner_fact_goes_to_inbox_and_gui_dev_owner_gets_browser(self):
        self.watcher.subscribe(
            owner_shell_id=self.CLI_DEV, repository="acme/repo", pr_number=42
        )
        cli_outcome, cli_observed = self.deliver()
        self.reader.by_number[43] = pull_request(number=43)
        self.watcher.subscribe(
            owner_shell_id=self.GUI_DEV, repository="acme/repo", pr_number=43
        )
        gui_outcome, gui_observed = self.deliver()

        self.assertEqual("inbox", cli_outcome.state)
        self.assertEqual([], cli_observed)
        self.assertEqual(0, self.conversations(self.CLI_DEV))
        self.assertEqual(1, len(self.inbox(self.CLI_DEV)))
        self.assertIn("number=42", self.inbox(self.CLI_DEV)[0][2])

        self.assertEqual("delivered", gui_outcome.state)
        self.assertEqual(1, len(gui_observed))
        self.assertEqual(1, self.conversations(self.GUI_DEV))
        self.assertEqual([], self.inbox(self.GUI_DEV))
        self.assertEqual(["DEV7", "DEV8"], self.probed)

    def test_dormant_dev_owner_keeps_headless_browser_delivery(self):
        self.seats = {}
        self.watcher.subscribe(
            owner_shell_id=self.CLI_DEV, repository="acme/repo", pr_number=42
        )
        outcome, observed = self.deliver()

        self.assertEqual("delivered", outcome.state)
        self.assertEqual(1, len(observed))
        self.assertEqual([], self.inbox(self.CLI_DEV))
