"""Guided tour: fills the dashboard with data, then you do the rest in the browser.

Start the Playback server first, then run:

    python -m playback_examples.order_status.guided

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

from playback_examples.order_status import agent, eval_config
from playback_examples.refund_desk.shop_backend import start_backend

HERE = os.path.dirname(os.path.abspath(__file__))
DATASET = "order-status"
MESSAGES = [
    "Where is my order TS-10002?", "Has TS-10007 arrived?", "status of TS-10011 please",
    "Any news on TS-10020?", "Where is TS 10016?", "My order is TS-99999, where is it?",
    "Where is my parcel?", "Did TS-10022 get delivered?",
]

GUIDE = {
    "title": "Try it: catch a wrong delivery date",
    "steps": [
        {"text": "Run the example. Runs appear in this list.", "done": "runs", "href": "#/traces"},
        {"text": "Open a run that says an order was delivered and press Save as test.", "done": "saved", "href": "#/traces"},
        {"text": "On Tests, pick version 1.1.0 and press Check my change.", "done": "check_failed", "href": "#/tests"},
        {"text": "Pick version 1.1.1, the fix, and check again.", "done": "check_passed", "href": "#/tests"},
    ],
}


@pb.agent(name="order-status", trace=False, guide=GUIDE,
          versions={v: {"ORDER_RELEASE": v} for v in (agent.VERSION, agent.RISKY_VERSION, "1.1.1")},
          scorers=[eval_config.correct_outcome, eval_config.quotes_right_date])
def handle(message: str):
    """Answer one customer message, for the release named in ORDER_RELEASE.

    Args:
        message: The customer's message.

    Returns:
        The agent's reply.
    """
    return agent.answer(message)


def main(argv: list[str] | None = None) -> int:
    """Seed starter tests and runs, register the agent, then keep the backend up.

    Args:
        argv: Optional argument vector; defaults to process arguments.

    Returns:
        Process exit status.
    """
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default=os.environ.get("PLAYBACK_INGEST_URL", "http://localhost:4318"))
    ap.add_argument("--key", default=os.environ.get("PLAYBACK_API_KEY"))
    ap.add_argument("--shop-port", type=int, default=4101)   # the refund tour uses 4100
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
    pb.init(a.server, api_key=a.key, service_name="order-status", flush_interval=0.2)
    for env in handle.__playback_agent__["versions"].values():
        env["TRAILHEAD_URL"] = shop.url   # checks must ask for the same address the recordings were made against
    pb.agents.register(handle)

    if not any(d["name"] == DATASET for d in client.get("/api/datasets")["datasets"]):
        print("Recording 8 starter tests against the pretend shop...")
        with open(os.path.join(HERE, "dataset.json"), encoding="utf-8") as f:
            client.put_dataset(DATASET, json.load(f))
        record_dataset(eval_config.config(SimpleNamespace(label="record", args={})), client=client)

    print("Sending customer messages...")
    for n, message in enumerate(MESSAGES):
        agent.answer(message, customer_id=f"C-{3200 + n}")
    pb.flush()

    print(f"\nDone. Open {a.server}, choose order-status in the Agent picker if it is shown, and follow the steps.")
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
