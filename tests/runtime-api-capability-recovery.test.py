#!/usr/bin/env python3
"""Interrupted capability execution through the real dispatcher and SQLite.

Only the executor is a fixture. Its file records whether an effect happened.
No daemon transport or backend delivery is exercised.
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
from contextlib import closing
import multiprocessing
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "runtime-api"))

from dispatcher import RuntimeDispatcher
from ha_adapter import HumanActionAdapter, ha_action_id
from protocol import ProtocolError
from request_store import RequestStore

ACTION = "message.send"
EFFECT = {
    "action": ACTION,
    "resource": {"roomId": "!room:fixture"},
    "input": {"body": "fixture message"},
    "taskId": "fixture-task",
}
TIMEOUT = 15


def record_effect(root, params):
    with (root / "effects.log").open("a", encoding="utf-8") as ledger:
        ledger.write(params["idempotencyKey"] + "\n")
    return {"executed": True, "fixture": params["idempotencyKey"]}


def dispatcher(root, store, executor):
    return RuntimeDispatcher(store, HumanActionAdapter(str(root / "ha")),
                             "fixture-actor", {ACTION: executor})


def interruptible_call(root, params, effect_written, ready):
    def executor(call):
        if effect_written:
            record_effect(root, call)
        ready.send("executor reached")
        threading.Event().wait(TIMEOUT * 2)
        raise TimeoutError("the parent did not interrupt the worker")

    with ready, closing(RequestStore(str(root / "requests.sqlite"))) as store:
        asyncio.run(dispatcher(root, store, executor).handle("capability.execute", params))


@unittest.skipUnless(os.name == "posix", "checks POSIX SIGKILL")
class CapabilityRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="runtime-capability-recovery-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.database = str(self.root / "requests.sqlite")

    def approved(self, runtime):
        issue = asyncio.run(runtime.handle("approval.request", EFFECT))
        request_id = issue["requestId"]
        runtime.ha.resolve(ha_action_id(request_id), {"1": [1]}, "fixture-owner")
        reply = asyncio.run(runtime.handle("request.wait", {"requestId": request_id,
                                                            "timeoutS": 1}))
        self.assertEqual(reply["status"], "approved")
        return request_id

    def effects(self):
        ledger = self.root / "effects.log"
        return ledger.read_text(encoding="utf-8").splitlines() if ledger.exists() else []

    def kill_running_call(self, params, effect_written, expected_effects):
        context = multiprocessing.get_context("spawn")
        receive, send = context.Pipe(duplex=False)
        worker = context.Process(target=interruptible_call,
                                 args=(self.root, params, effect_written, send))
        with receive, send:
            worker.start()
            self.addCleanup(worker.close)
            send.close()
            try:
                self.assertTrue(receive.poll(TIMEOUT), "worker never reached the executor")
                self.assertEqual(receive.recv(), "executor reached")
                self.assertEqual(self.effects(), expected_effects)
                with closing(RequestStore(self.database)) as observer:
                    pending = observer.by_idempotency_key(params["idempotencyKey"])
                    self.assertEqual(pending["status"], "pending")
                    self.assertIsNotNone(observer.get(params["approvalRequestId"])["consumedAt"])
            finally:
                if worker.is_alive():
                    worker.kill()
                worker.join(TIMEOUT)
        self.assertEqual(worker.exitcode, -signal.SIGKILL)
        return pending["requestId"]

    def check_recovery(self, effect_written):
        def executor(params):
            return record_effect(self.root, params)

        with closing(RequestStore(self.database)) as store:
            runtime = dispatcher(self.root, store, executor)
            spent = self.approved(runtime)
            spare = self.approved(runtime)

        params = {**EFFECT, "approvalRequestId": spent, "idempotencyKey": "original"}
        expected_effects = ["original"] if effect_written else []
        request_id = self.kill_running_call(params, effect_written, expected_effects)

        with closing(RequestStore(self.database)) as store:
            restarted = dispatcher(self.root, store, executor)
            restarted.recover()
            reply = asyncio.run(restarted.handle("request.wait", {"requestId": request_id,
                                                                 "timeoutS": 1}))
            self.assertEqual(reply["status"], "failed")
            self.assertEqual(reply["resolvedBy"], "daemon-recovery")
            self.assertNotIn("timedOut", reply)
            self.assertEqual(reply["result"]["outcome"], "unknown")
            self.assertNotIn("executed", reply["result"])
            self.assertEqual(self.effects(), expected_effects)

            retry = {**params, "approvalRequestId": spare}
            expected_replay = {"requestId": request_id, "status": "failed",
                               "result": reply["result"], "idempotentReplay": True}
            for call in (params, retry):
                replay = asyncio.run(restarted.handle("capability.execute", call))
                self.assertEqual(replay, expected_replay)
            self.assertIsNone(store.get(spare)["consumedAt"])
            with self.assertRaisesRegex(ProtocolError, "already consumed"):
                asyncio.run(restarted.handle("capability.execute",
                                             {**params, "idempotencyKey": "fresh"}))
            self.assertEqual(self.effects(), expected_effects)

            fresh = asyncio.run(restarted.handle("capability.execute",
                                                 {**retry, "idempotencyKey": "fresh"}))
            self.assertEqual(fresh["status"], "completed")
            self.assertNotEqual(fresh["requestId"], request_id)
            self.assertIsNotNone(store.get(spare)["consumedAt"])
            self.assertEqual(self.effects(), expected_effects + ["fresh"])

    def test_killed_after_executor_entry_before_effect(self):
        self.check_recovery(effect_written=False)

    def test_killed_after_effect_before_settlement(self):
        self.check_recovery(effect_written=True)


if __name__ == "__main__":
    unittest.main()
