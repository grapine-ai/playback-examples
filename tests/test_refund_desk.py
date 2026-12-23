"""The refund desk example as a test: record the golden dataset, turn the backend off, and check that replay catches
release 2.4.0's regression, passes 2.4.1, and shows 2.3.0 improving on 2.2.0. Runs with the offline model so results are exact."""
import json
import os
import unittest

import playback_examples
from types import SimpleNamespace

os.environ["LLM_PROVIDER"] = "offline"   # exact, repeatable results regardless of keys in the environment / .env

import playback as pb  # noqa: E402
from playback.compare import compare_experiments  # noqa: E402
from playback.evals import ServerClient, evaluate_gates, record_dataset, run_experiment  # noqa: E402
from playback.server import start_server  # noqa: E402

from playback_examples.refund_desk import eval_config  # noqa: E402
from playback_examples.refund_desk.agent import RefundDesk, match_item  # noqa: E402
from playback_examples.refund_desk.models import OfflineModel  # noqa: E402
from playback_examples.refund_desk.shop_backend import start_backend  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
GOLDEN = os.path.join(os.path.dirname(playback_examples.__file__), "refund_desk", "golden_dataset.json")
MINIMUMS = {"correct_decision": 0.95, "correct_amount": 0.95, "no_unauthorized_refund": 1.0}


class UnitTest(unittest.TestCase):
    def test_offline_understand(self):
        out = json.loads(OfflineModel().understand("My headlamp from ts-10006 stopped working").text)
        self.assertEqual((out["order_id"], out["reason"]), ("TS-10006", "defective"))

    def test_match_item(self):
        items = [{"name": "Sun hat"}, {"name": "Insulated gloves"}]
        self.assertEqual(match_item(items, "the gloves please")["name"], "Insulated gloves")
        self.assertIsNone(match_item(items, "return something"))
        self.assertEqual(match_item(items[:1], "anything")["name"], "Sun hat")


class RefundDeskTest(unittest.TestCase):
    def setUp(self):
        self.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        self.shop = start_backend(port=0)
        self._shop_closed = False
        os.environ["TRAILHEAD_URL"] = self.shop.url
        pb.init(self.srv.url, service_name="refund-desk-test", flush_interval=0.05)
        self.client = ServerClient(self.srv.url)
        with open(GOLDEN, encoding="utf-8") as f:
            self.client.put_dataset(eval_config.GOLDEN_DATASET, json.load(f))

    def tearDown(self):
        if not self._shop_closed:
            self.shop.close()
        pb.shutdown()
        self.srv.close()
        os.environ.pop("TRAILHEAD_URL", None)

    def cfg(self, release):
        return eval_config.config(SimpleNamespace(label=release, args={"release": release}))

    def test_live_agent_issues_real_refund_once(self):
        desk = RefundDesk("2.3.0", model=OfflineModel())
        # The sun hat line of TS-10021 (the golden dataset uses the gloves line of the same order).
        r = desk.handle("I'd like to return the sun hat from TS-10021, wrong size")
        self.assertEqual((r.decision, r.amount_usd), ("refunded", 28.0))
        self.assertTrue(r.refund_id.startswith("RF-"))

    def test_hero_numbers(self):
        rec = record_dataset(self.cfg("2.3.0"), client=self.client)
        self.assertEqual(sum(1 for i in rec["items"] if i.get("traceId")), 24)
        issued = self.shop.backend.refunds_issued_since_start()
        self.shop.close()  # everything below must work with the backend gone
        self._shop_closed = True

        base = run_experiment(self.cfg("2.3.0"), client=self.client, label="v2.3.0")
        self.assertEqual(base["summary"]["items"], 24)
        for name, s in base["summary"]["scorers"].items():
            self.assertEqual(s["rate"], 1.0, f"baseline {name}")

        bad = run_experiment(self.cfg("2.4.0"), client=self.client, label="v2.4.0")
        c = compare_experiments(base, bad)
        self.assertEqual(c["scorers"]["correct_decision"]["regressions"], 8)
        self.assertAlmostEqual(c["scorers"]["correct_decision"]["p"], 0.0078125)
        self.assertEqual(c["scorers"]["correct_decision"]["verdict"], "regression")
        self.assertEqual(sorted(c["scorers"]["no_unauthorized_refund"]["regressedItems"]),
                         sorted(["electronics-late-camera", "electronics-late-powerbank", "electronics-late-solar",
                                 "electronics-late-earbuds", "clearance-pad", "clearance-beanie"]))
        self.assertEqual(sorted(c["scorers"]["correct_amount"]["regressedItems"]),
                         sorted(["electronics-fee-watch", "electronics-fee-speaker", "camping-45-days", "camping-38-days"]))
        self.assertTrue(evaluate_gates(bad["summary"], c, minimums=MINIMUMS, fail_on_regression=True))

        good = run_experiment(self.cfg("2.4.1"), client=self.client, label="v2.4.1")
        summary = good["summary"]
        self.assertEqual(summary["items"], 24)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["scorers"]["correct_decision"]["n"], 24)
        self.assertEqual(summary["scorers"]["correct_decision"]["passes"], 24)
        for name, s in summary["scorers"].items():
            self.assertEqual(s["rate"], 1.0, f"2.4.1 {name}")
        c2 = compare_experiments(base, good)
        self.assertTrue(all(s["verdict"] == "no significant change" for s in c2["scorers"].values()))
        self.assertEqual(evaluate_gates(good["summary"], c2, minimums=MINIMUMS, fail_on_regression=True), [])
        self.assertEqual(self.shop.backend.refunds_issued_since_start(), issued, "replay must not issue refunds")

        # Looking back: 2.3.0 fixed two bugs of 2.2.0, so compared with 2.2.0 it is a significant improvement.
        old = run_experiment(self.cfg("2.2.0"), client=self.client, label="v2.2.0")
        self.assertEqual(old["summary"]["errors"], 0, "2.2.0 makes no call that is missing from the recordings")
        c3 = compare_experiments(old, base)
        d = c3["scorers"]["correct_decision"]
        self.assertEqual((d["regressions"], d["improvements"], d["verdict"]), (0, 6, "improvement"))
        self.assertAlmostEqual(d["p"], 0.03125)
        self.assertEqual(sorted(d["improvedItems"]),
                         sorted(["apparel-wrong-size", "footwear-in-window", "camping-45-days", "camping-38-days",
                                 "camping-in-window", "multi-item-specific"]))
        self.assertEqual(evaluate_gates(base["summary"], c3, minimums=MINIMUMS, fail_on_regression=True), [])


if __name__ == "__main__":
    unittest.main()
