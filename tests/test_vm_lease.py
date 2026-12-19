"""Host-wide VM lease shared by forks on one libvirt domain."""

from __future__ import annotations

import datetime as dt
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))

import vm  # noqa: E402
import vm_broker  # noqa: E402
import vm_lease  # noqa: E402

SAVED = {"domain": "win-test", "snapshot": "clean", "ssh_host": "h", "ssh_user": "u",
         "ssh_key_path": "/k", "ssh_port": 22}


class LeaseTests(unittest.TestCase):
    def test_one_fork_at_a_time_and_own_claims_extend(self):
        ok, first = vm_lease.claim("win-test", "rst-c", "sc vm start", 10)
        self.assertTrue(ok)
        ok, holder = vm_lease.claim("win-test", "gantt-it", "sc vm exec")
        self.assertFalse(ok)
        self.assertEqual(holder["owner"], "rst-c")
        ok, again = vm_lease.claim("win-test", "rst-c", "sc vm exec", 60)
        self.assertTrue(ok)
        self.assertGreater(again["expires"], first["expires"])
        self.assertEqual(again["task"], "sc vm start")  # auto claims keep the task
        ok, shorter = vm_lease.claim("win-test", "rst-c", "x", 1)
        self.assertEqual(shorter["expires"], again["expires"])  # never shortened

    def test_other_domains_are_independent(self):
        self.assertTrue(vm_lease.claim("win-a", "rst-c", "t")[0])
        self.assertTrue(vm_lease.claim("win-b", "gantt-it", "t")[0])

    def test_expired_lease_is_taken_and_logged(self):
        vm_lease.claim("win-test", "rst-c", "crashed")
        path = vm_lease._path("win-test")
        lease = json.loads(path.read_text())
        lease["expires"] = (vm_lease._now() - dt.timedelta(minutes=1)).isoformat()
        path.write_text(json.dumps(lease))
        self.assertTrue(vm_lease.read("win-test")["expired"])
        ok, mine = vm_lease.claim("win-test", "gantt-it", "t")
        self.assertTrue(ok)
        self.assertEqual(mine["owner"], "gantt-it")
        log = (vm_lease.directory() / "lease.log").read_text()
        self.assertIn("expired\trst-c\tcrashed\ttaken by gantt-it", log)

    def test_give_only_by_holder(self):
        vm_lease.claim("win-test", "rst-c", "t")
        self.assertFalse(vm_lease.give("win-test", "gantt-it"))
        self.assertTrue(vm_lease.give("win-test", "rst-c"))
        self.assertIsNone(vm_lease.read("win-test"))
        self.assertTrue(vm_lease.give("win-test", "gantt-it"))  # idempotent when free

    def test_rejects_path_like_domain(self):
        with self.assertRaises(ValueError):
            vm_lease.claim("../etc", "rst-c", "t")

    def test_length_is_bounded(self):
        ok, lease = vm_lease.claim("win-test", "rst-c", "t", 100000)
        until = dt.datetime.fromisoformat(lease["expires"])
        self.assertLessEqual(until - vm_lease._now(), dt.timedelta(minutes=vm_lease.LONGEST_MINUTES))


class BrokerLeaseTests(unittest.TestCase):
    """Two forks' brokers on one domain, driven over the real socket client."""

    def setUp(self):
        self.sock = Path(__file__).resolve().parent / "_test_vm_lease.sock"
        self._orig_socket = vm.SOCKET
        vm.SOCKET = self.sock
        self.srv = vm_broker.UnixHTTPServer(str(self.sock), vm_broker.Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.enterContext(mock.patch.object(vm, "read", return_value=SAVED))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        vm.SOCKET = self._orig_socket
        self.sock.unlink(missing_ok=True)

    def as_fork(self, name):
        return mock.patch.object(vm_lease, "fork_owner", return_value=name)

    def test_second_fork_is_refused_before_the_verb_runs(self):
        with self.as_fork("rst-c"), mock.patch.object(vm, "do_start", return_value={"ok": True}):
            self.assertTrue(vm.broker_call("POST", "/start")["ok"])
        with self.as_fork("gantt-it"), mock.patch.object(vm, "do_reset") as reset:
            r = vm.broker_call("POST", "/reset", {"running": True})
        reset.assert_not_called()
        self.assertEqual(r["error"], "vm_leased")
        self.assertEqual(r["holder"], "rst-c")
        self.assertIn("win-test is in use by rst-c", r["output"])

    def test_stop_and_reset_off_release(self):
        for path, body, fn in [("/stop", {}, "do_stop"), ("/reset", {"running": False}, "do_reset")]:
            with self.subTest(path=path):
                with self.as_fork("rst-c"), mock.patch.object(vm, fn, return_value={"ok": True}):
                    vm.broker_call("POST", "/lease/take", {"task": "test", "minutes": 30})
                    self.assertTrue(vm.broker_call("POST", path, body)["ok"])
                self.assertIsNone(vm_lease.read("win-test"))

    def test_reset_running_keeps_the_lease(self):
        with self.as_fork("rst-c"), mock.patch.object(vm, "do_reset", return_value={"ok": True}):
            vm.broker_call("POST", "/reset", {"running": True})
        self.assertEqual(vm_lease.read("win-test")["owner"], "rst-c")

    def test_failed_stop_keeps_the_lease(self):
        with self.as_fork("rst-c"), mock.patch.object(vm, "do_stop", return_value={"ok": False}):
            vm.broker_call("POST", "/stop", {})
        self.assertEqual(vm_lease.read("win-test")["owner"], "rst-c")

    def test_lease_verbs_and_client_envelope(self):
        with self.as_fork("rst-c"):
            taken = vm.run_lease("take", task="revit beam test", minutes=90)
            self.assertTrue(taken["ok"])
            self.assertEqual(taken["result"]["lease"]["task"], "revit beam test")
            self.assertIn("(this fork)", vm._human_result(vm.run_lease("status")))
        with self.as_fork("gantt-it"):
            refused = vm.run_lease("take", task="other")
            self.assertEqual(refused["error"]["code"], "vm_leased")
            self.assertFalse(vm.run_lease("give")["ok"])
            exec_refused = vm.run_operation("exec", command="dir")
            self.assertEqual(exec_refused["error"]["code"], "vm_leased")
        with self.as_fork("rst-c"):
            self.assertTrue(vm.run_lease("give", note="clean")["ok"])
            self.assertIn("is free", vm._human_result(vm.run_lease("status")))

    def test_mcp_up_claims_a_session_lease(self):
        with self.as_fork("rst-c"), mock.patch.object(vm, "do_mcp_up", return_value={"ok": True}):
            self.assertTrue(vm.broker_call("POST", "/mcp/up")["ok"])
        lease = vm_lease.read("win-test")
        left = dt.datetime.fromisoformat(lease["expires"]) - vm_lease._now()
        self.assertGreater(left, dt.timedelta(minutes=vm_lease.SESSION_MINUTES - 2))
        with self.as_fork("gantt-it"), mock.patch.object(vm, "do_mcp_up") as up:
            self.assertEqual(vm.broker_call("POST", "/mcp/up")["error"], "vm_leased")
        up.assert_not_called()


if __name__ == "__main__":
    unittest.main()
