"""Guided tour: fills the dashboard with data, then you do the rest in the browser.

Start the Playback server first, then run:

    python -m playback_examples.refund_desk.guided

It keeps the pretend shop backend running until you press Ctrl+C.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from types import SimpleNamespace

import playback as pb
from playback.evals import ServerClient, record_dataset

from playback_examples.refund_desk import eval_config
from playback_examples.refund_desk.agent import RefundDesk
from playback_examples.refund_desk.shop_backend import start_backend
from playback_examples.refund_desk.traffic import production_messages

HERE = os.path.dirname(os.path.abspath(__file__))

GUIDE = {
    "title": "Try it: catch a risky release",
    "steps": [
        {"text": "Run the example. Runs appear in this list.", "done": "runs", "href": "#/traces"},
        {"text": "Open a run that had a problem and press Save as test.", "done": "saved", "href": "#/traces"},
        {"text": "On Tests, pick version 2.4.0 and press Check my change.", "done": "check_failed", "href": "#/tests"},
        {"text": "Pick version 2.4.1, the fix, and check again.", "done": "check_passed", "href": "#/tests"},
    ],
}


@pb.agent(name="refund-desk", trace=False, guide=GUIDE,
          versions={v: {"REFUND_RELEASE": v} for v in ("2.3.0", "2.4.0", "2.4.1")},
          scorers=[eval_config.correct_amount, eval_config.no_unauthorized_refund, eval_config.reply_grounded])
def handle(message: str):
    """Run the refund desk on one customer message, for the release named in REFUND_RELEASE.

    Args:
        message: The customer's message.

    Returns:
        The agent's reply.
    """
    return RefundDesk(release=os.environ.get("REFUND_RELEASE", "2.3.0")).handle(message, environment="experiment")


def main(argv: list[str] | None = None) -> int:
    """Seed starter tests and production runs, register the agent, then keep the backend up.

    Args:
        argv: Optional argument vector; defaults to process arguments.

    Returns:
        Process exit status.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default=os.environ.get("PLAYBACK_INGEST_URL", "http://localhost:4318"))
    ap.add_argument("--key", default=os.environ.get("PLAYBACK_API_KEY"))
    ap.add_argument("--shop-port", type=int, default=4100)
    ap.add_argument("--once", action="store_true", help="exit after sending the data instead of waiting")
    a = ap.parse_args(argv)
    client = ServerClient(a.server, a.key)
    try:
        client.get("/api/health")
    except Exception:
        print(f"No Playback server at {a.server}. Start it in another terminal, then run this again:\n"
              "  python -m playback.server")
        return 1
    try:
        shop = start_backend(port=a.shop_port)
    except OSError as e:
        print(f"Cannot start the pretend shop on port {a.shop_port}: {e}\nStop the other copy, or pass --shop-port.")
        return 1
    os.environ["TRAILHEAD_URL"] = shop.url
    pb.load_env()
    pb.init(a.server, api_key=a.key, service_name="refund-desk", flush_interval=0.2)
    for env in handle.__playback_agent__["versions"].values():
        env["TRAILHEAD_URL"] = shop.url   # checks must ask for the same address the recordings were made against
    pb.agents.register(handle)

    if not any(d["name"] == eval_config.GOLDEN_DATASET for d in client.get("/api/datasets")["datasets"]):
        print("Recording 24 starter tests against the pretend shop...")
        with open(os.path.join(HERE, "golden_dataset.json"), encoding="utf-8") as f:
            client.put_dataset(eval_config.GOLDEN_DATASET, json.load(f))
        record_dataset(eval_config.config(SimpleNamespace(label="record", args={"release": "2.3.0"})), client=client)

    print("Sending customer messages, including a payment outage...")
    desk = RefundDesk(release="2.3.0")
    seed = int(time.time()) % 100000
    for faults, count in ((False, 10), (True, 8)):
        shop.backend.faults.payments_fail_rate = 0.9 if faults else 0.0
        for m in production_messages(count, seed=seed + count, orders=slice(60, 100)):
            desk.handle(m["message"], customer_id=m["customer_id"], session=m["session"])
    shop.backend.faults.payments_fail_rate = 0.0
    pb.flush()

    print(f"\nDone. Open {a.server} and follow the steps at the top of the page.")
    if a.once:
        shop.close()
        return 0
    print("Leave this window open. Press Ctrl+C to stop.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        shop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
