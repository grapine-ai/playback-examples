"""Eval config for the order-status assistant (docs/TUTORIAL_YOUR_AGENT.md, step 6).

    python -m playback.cli dataset push   order-status playback_examples/order_status/dataset.json
    python -m playback.cli dataset record order-status playback_examples/order_status/eval_config.py
    python -m playback.cli run playback_examples/order_status/eval_config.py --label v1
"""
from playback.evals import ScoreContext, no_errors, scorer

from playback_examples.order_status.agent import answer


@scorer("correct_outcome")
def correct_outcome(ctx: ScoreContext):
    """The agent reached the expected conclusion (delivered / in_transit / not_found / need_order_id).

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result comparing the observed outcome with the expected one, or None when none is expected.
    """
    want = (ctx.expected or {}).get("outcome")
    if want is None:
        return None                                   # a test saved from the dashboard names steps, not an outcome
    got = ctx.attribute("order_status.outcome")
    return {"pass": got == want, "reason": None if got == want else f"got {got}, expected {want}"}


@scorer("quotes_right_date")
def quotes_right_date(ctx: ScoreContext):
    """For delivered orders the reply must quote the delivery date the order API returned.

    It reads the fetched order rather than the expected outcome, so it also covers tests saved from the dashboard.

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result, or None for items that are not delivered orders.
    """
    orders = [c["response_body"] for c in ctx.http_calls() if "/orders/" in (c["url"] or "") and c["status"] == 200]
    if not orders:
        expected = (ctx.expected or {}).get("outcome")
        return {"pass": False, "reason": "the order was never fetched"} if expected == "delivered" else None
    date = orders[-1].get("delivered_at")
    if not date:
        return None                                   # not delivered yet, so there is no date to quote
    return {"pass": date in ctx.text, "reason": None if date in ctx.text else f"reply does not mention {date}"}


def config(ctx):
    """Build the order-status evaluation configuration for one run.

    Args:
        ctx: Evaluation context carrying the label and the --set arguments.

    Returns:
        The configuration mapping consumed by the runner and CLI.
    """
    return {
        "name": "order-status",
        "dataset": ctx.args.get("dataset", "order-status"),
        "agent": lambda message, run: answer(message),
        "scorers": [correct_outcome, quotes_right_date, no_errors()],
        "thresholds": {"correct_outcome": 1.0, "quotes_right_date": 0.95},
    }
