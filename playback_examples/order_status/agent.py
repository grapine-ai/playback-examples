"""Order-status assistant for Trailhead Supply Co. ("Where is my order?"), traced with playback.

This is the finished agent from docs/TUTORIAL_YOUR_AGENT.md. It is intentionally small so you can copy it as a template:

    customer message -> find the order id -> GET /orders/{id} (tool) -> model writes the reply

Run it once, from the repository root, with the shop backend and the playback server running:

    python -m playback_examples.refund_desk.shop_backend          # terminal 1: the shop API on :4100
    python -m playback.server                            # terminal 2: playback on :4318
    python -m playback_examples.order_status.agent "Where is my order TS-10001?"   # terminal 3

Model: whatever `.env` configures (LLM_PROVIDER, LLM_URL, LLM_API_KEY, LLM_MODEL; see .env.example), otherwise a
deterministic offline template so the tutorial runs without any key.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request

import playback as pb
from playback import providers

VERSION = "1.0.0"
RISKY_VERSION = "1.1.0"   # sends the model a trimmed order that puts the order date where the delivery date belongs
ORDER_ID = re.compile(r"\bTS[-\s]?(\d{5})\b", re.I)
SYSTEM = ("You are Trailhead Supply Co.'s order-status assistant. Using ONLY the order JSON you are given, tell the "
          "customer in one or two sentences where their order is. Quote dates exactly as they appear (YYYY-MM-DD).")


def shop_url() -> str:
    """Return the shop backend base URL from the environment.

    Returns:
        The configured backend URL without a trailing slash.
    """
    return os.environ.get("TRAILHEAD_URL", "http://127.0.0.1:4100").rstrip("/")


# ------------------------------------------------------------------------------------------------ tool

def get_order(order_id: str) -> dict | None:
    """Tool call. The HTTP request inside is captured by playback and becomes a replayable fixture.

    Args:
        order_id: Order identifier such as ``TS-10001``.

    Returns:
        The order document, or None when the backend reports it as not found.
    """
    with pb.tool("get_order", {"order_id": order_id}) as t:
        try:
            with urllib.request.urlopen(f"{shop_url()}/orders/{order_id}", timeout=10) as r:
                return t.result(json.loads(r.read()))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return t.result(None)
            raise


# ------------------------------------------------------------------------------------------------ model

def _provider() -> tuple[str, str]:
    """(provider, model) from .env / the environment: LLM_PROVIDER, LLM_URL, LLM_API_KEY, LLM_MODEL.
    "offline" when LLM_PROVIDER is empty."""
    name = providers.selected_provider()
    return (name, "offline-rules") if name == "offline" else (name, providers.resolve(name).model)


def _call_model(provider: str, model: str, prompt: str, order: dict) -> tuple[str, int, int]:
    """Returns (text, input_tokens, output_tokens)."""
    if provider != "offline":
        text, tokens_in, tokens_out, _ = providers.complete(providers.resolve(provider, model=model), SYSTEM, prompt)
        return text, tokens_in, tokens_out
    # offline: a fixed template, so the tutorial gives the same output on every machine
    first = order["customer_name"].split()[0]
    if order["status"] == "delivered":
        text = f"Hi {first}, order {order['order_id']} was delivered on {order['delivered_at']}."
    else:
        text = f"Hi {first}, order {order['order_id']} is on its way. It was placed on {order['placed_at']}."
    return text, len(SYSTEM + prompt) // 4, len(text) // 4


def release() -> str:
    """Return the release to behave as, so one example can show a bad change and its fix.

    Returns:
        ``ORDER_RELEASE`` from the environment, or the current version.
    """
    return os.environ.get("ORDER_RELEASE") or VERSION


def write_reply(order: dict) -> str:
    """Write the customer reply for one order.

    Args:
        order: The order document returned by the shop backend.

    Returns:
        The customer reply text.
    """
    provider, model = _provider()
    if release() == RISKY_VERSION and order.get("delivered_at"):
        order = {**order, "delivered_at": order["placed_at"]}
    prompt = json.dumps(order)
    with pb.llm(provider=provider, model=model, system=SYSTEM, messages=[{"role": "user", "content": prompt}]) as call:
        text, tokens_in, tokens_out = _call_model(provider, model, prompt, order)
        call.record(text, input_tokens=tokens_in, output_tokens=tokens_out)
    return text


# ------------------------------------------------------------------------------------------------ the agent

def answer(message: str, customer_id: str | None = None) -> str:
    """Answer one customer message. One call = one trace.

    Args:
        message: The customer's message.
        customer_id: Optional customer identifier for the trace.

    Returns:
        The customer reply text.
    """
    attrs = {**pb.run_attributes(agent="order-status", version=release(), user=customer_id), "playback.input": message}
    with pb.span("order-status.answer", attrs) as root:
        m = ORDER_ID.search(message)
        if not m:
            outcome, reply = "need_order_id", "Could you send me your order number? It looks like TS-12345."
        else:
            order = get_order(f"TS-{m.group(1)}")
            if order is None:
                outcome, reply = "not_found", f"I couldn't find order TS-{m.group(1)}. Could you double-check the number?"
            else:
                outcome, reply = order["status"], write_reply(order)
        root.set_attribute("order_status.outcome", outcome)   # what the agent concluded: tests check this
        root.set_attribute("playback.output", reply)
        return reply


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)
    pb.load_env()                               # settings from .env (keys, URLs, models); real env vars win
    pb.init(service_name="order-status")        # PLAYBACK_INGEST_URL, default http://localhost:4318
    print(answer(" ".join(sys.argv[1:]), customer_id="cli-user"))
    pb.flush()                                  # send the trace before the process exits
