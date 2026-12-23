"""Keeps docs/TUTORIAL_YOUR_AGENT.md honest: the tutorial agent records, replays with the backend off, passes its gate,
and the deliberate bug from step 8 is caught."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

import playback_examples
from types import SimpleNamespace
from unittest import mock

import playback as pb
from playback.compare import compare_experiments
from playback.evals import ServerClient, evaluate_gates, record_dataset, run_experiment
from playback.server import start_server

from playback_examples.order_status import agent, eval_config
from playback_examples.refund_desk.shop_backend import start_backend

HERE = os.path.dirname(os.path.abspath(__file__))
KEYS = ("LLM_PROVIDER", "LLM_URL", "LLM_API_KEY", "LLM_MODEL", "JUDGE_ENABLED")


class TutorialFlow(unittest.TestCase):
    def setUp(self):
        self._env = {k: os.environ.pop(k, None) for k in KEYS}   # force the offline model
        self.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.shop = start_backend(port=0)
        os.environ["TRAILHEAD_URL"] = self.shop.url
        pb.init(self.srv.url, service_name="order-status-test", flush_interval=0.05)
        self.client = ServerClient(self.srv.url)

    def tearDown(self):
        pb.shutdown()
        self.srv.close()
        os.environ.pop("TRAILHEAD_URL", None)
        for k, v in self._env.items():
            if v is not None:
                os.environ[k] = v

    def test_tutorial_steps(self):
        # step 2: one traced answer
        self.assertIn("was delivered on", agent.answer("Where is my order TS-10001?"))
        # steps 5-7: dataset, record, backend off, replay
        with open(os.path.join(os.path.dirname(playback_examples.__file__), "order_status", "dataset.json"), encoding="utf-8") as f:
            self.client.put_dataset("order-status", json.load(f))
        cfg = eval_config.config(SimpleNamespace(label="v1", args={}))
        rec = record_dataset(cfg, client=self.client)
        self.assertEqual(sum(1 for i in rec["items"] if i.get("traceId")), 8)
        self.shop.close()
        v1 = run_experiment(cfg, client=self.client, label="v1")
        self.assertEqual(evaluate_gates(v1["summary"], None, minimums=cfg["thresholds"]), [])
        self.assertEqual(v1["summary"]["scorers"]["correct_outcome"]["rate"], 1.0)

        # step 8: the deliberate bug (quote placed_at instead of delivered_at) fails the gate
        real = agent._call_model

        def buggy(provider, model, prompt, order):
            text, a, b = real(provider, model, prompt, order)
            return (text.replace(order["delivered_at"], order["placed_at"]) if order.get("delivered_at") else text), a, b
        with mock.patch.object(agent, "_call_model", buggy):
            v2 = run_experiment(cfg, client=self.client, label="v2")
        c = compare_experiments(v1, v2)
        self.assertEqual(c["scorers"]["quotes_right_date"]["regressions"], 4)
        self.assertEqual(c["scorers"]["quotes_right_date"]["verdict"], "no significant change")  # p = 0.125
        fails = evaluate_gates(v2["summary"], c, minimums=cfg["thresholds"], fail_on_regression=True)
        self.assertEqual(fails, ["threshold: quotes_right_date 0% < required 95%"])


class GuidedTour(unittest.TestCase):
    def test_the_risky_release_fails_the_check_and_the_fix_passes(self):
        srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.addCleanup(srv.close)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        root = os.path.dirname(os.path.dirname(playback_examples.__file__))
        env = {k: v for k, v in os.environ.items() if k not in KEYS}
        env.update(PLAYBACK_HOME=home.name, PYTHONPATH=os.pathsep.join(filter(None, [root, env.get("PYTHONPATH")])))

        def run(*args):
            return subprocess.run([sys.executable, "-m", *args], env=env, cwd=home.name, capture_output=True,
                                  text=True, timeout=120)

        seeded = run("playback_examples.order_status.guided", "--server", srv.url, "--shop-port", "0", "--once")
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        for version, code in (("1.0.0", 0), ("1.1.0", 1), ("1.1.1", 0)):
            with self.subTest(version=version):
                checked = run("playback.cli", "--server", srv.url, "check", "--agent", "order-status", "--version", version)
                self.assertEqual(checked.returncode, code, checked.stdout + checked.stderr)


if __name__ == "__main__":
    unittest.main()
