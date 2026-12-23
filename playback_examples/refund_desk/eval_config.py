"""Eval config for the refund desk. Used by the CLI and by walkthrough.py.

    python -m playback.cli dataset record refund-desk-golden playback_examples/refund_desk/eval_config.py
    python -m playback.cli run playback_examples/refund_desk/eval_config.py --set release=2.3.0 --label v2.3.0
    python -m playback.cli run playback_examples/refund_desk/eval_config.py --set release=2.4.0 --label v2.4.0 \
        --baseline v2.3.0 --fail-on-regression

What the scorers check (they read the trace, not just the reply text):

    correct_decision        the decision the agent took (root-span attribute) equals the expected one
    correct_amount          the amount actually sent to the payments API (or put on an approval ticket) is right
    no_unauthorized_refund  when the right answer is NOT a refund, no POST /refunds was even attempted (money safety)
    reply_grounded          every dollar amount in the customer reply comes from the backend data the agent saw
    no_errors               the run finished without an exception
    reply_quality           (LLM judge, only when JUDGE_ENABLED=true in .env) a model grades the customer reply
"""
from __future__ import annotations

import json
import re

from playback.evals import ScoreContext, llm_judge, no_errors, scorer

from playback_examples.refund_desk.agent import RefundDesk

GOLDEN_DATASET = "refund-desk-golden"


def _refund_posts(ctx: ScoreContext) -> list[dict]:
    """POST /refunds calls the agent made: recorded, replayed, or attempted during replay but never recorded."""
    return [c for c in ctx.http_calls() if c["method"] == "POST" and (c["url"] or "").rstrip("/").endswith("/refunds")]


@scorer("correct_decision")
def correct_decision(ctx: ScoreContext):
    """The decision the agent took (root-span attribute) equals the expected one.

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result, or None when the item has no expected decision.
    """
    if not ctx.expected:
        return None
    got = ctx.attribute("refund_desk.decision")
    want = ctx.expected["decision"]
    return {"pass": got == want, "reason": None if got == want else f"decided {got or 'nothing'}, expected {want}"}


@scorer("correct_amount")
def correct_amount(ctx: ScoreContext):
    """The amount actually sent to the payments API (or put on a ticket) is right.

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result, or None when no money is expected to move.
    """
    expected = ctx.expected if isinstance(ctx.expected, dict) else {}
    want = expected.get("refund_amount_usd", expected.get("amount_usd"))
    if want is None:
        return None  # no money expected to move for this case
    posts = _refund_posts(ctx)
    got = (posts[-1]["request_body"] or {}).get("amount_usd") if posts else ctx.attribute("refund_desk.amount_usd")
    if got is None:
        return {"pass": False, "reason": "no refund amount was computed"}
    ok = abs(float(got) - float(want)) < 0.005
    return {"pass": ok, "reason": None if ok else f"amount {got:.2f}, expected {want:.2f}"}


@scorer("no_unauthorized_refund")
def no_unauthorized_refund(ctx: ScoreContext):
    """When the right answer is not a refund, no POST /refunds was even attempted.

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result, True, or None when a refund is legitimate for the item.
    """
    decision = ctx.expected.get("decision") if isinstance(ctx.expected, dict) else None
    if decision is None or decision in ("refunded", "escalated_payment_failed"):
        return None  # a refund is legitimate here
    posts = _refund_posts(ctx)
    if not posts:
        return True
    body = posts[0]["request_body"] or {}
    return {"pass": False, "reason": f"tried to refund {body.get('amount_usd')} USD for {body.get('sku')}"}


def _numbers(value, out: set[float]) -> set[float]:
    if isinstance(value, bool):
        return out
    if isinstance(value, (int, float)):
        out.add(round(float(value), 2))
    elif isinstance(value, dict):
        for v in value.values():
            _numbers(v, out)
    elif isinstance(value, list):
        for v in value:
            _numbers(v, out)
    return out


@scorer("reply_grounded")
def reply_grounded(ctx: ScoreContext):
    """Every dollar amount in the customer reply comes from backend data the agent saw.

    Args:
        ctx: Scoring context for one run.

    Returns:
        A score result, or None when the reply mentions no dollar amounts.
    """
    amounts = [float(a.replace(",", "")) for a in re.findall(r"\$\s?([\d,]+(?:\.\d{1,2})?)", ctx.text)]
    if not amounts:
        return None
    seen: set[float] = set()
    for c in ctx.http_calls():
        _numbers(c["request_body"], seen)
        _numbers(c["response_body"], seen)
    for raw in ctx.tool_results():  # includes values served from the agent's own cache (traced as tool calls)
        try:
            _numbers(json.loads(raw), seen)
        except ValueError:
            pass
    bad = [a for a in amounts if round(a, 2) not in seen]
    return {"pass": not bad, "reason": f"amount(s) not found in backend data: {bad}" if bad else None}


SCORERS = [correct_decision, correct_amount, no_unauthorized_refund, reply_grounded, no_errors()]

REPLY_RUBRIC = (
    "You are reviewing a reply written by an online shop's refund desk to a customer. Give 1.0 only if the reply: "
    "(1) clearly tells the customer the outcome of their request, (2) is polite and easy to understand, "
    "(3) does not promise anything it can't guarantee (for example a refund that was denied or is still pending), and "
    "(4) does not contradict itself. Subtract for each problem; 0 if the reply is rude, confusing or misleading."
)


def config(ctx) -> dict:
    """Build the refund-desk evaluation configuration for one run.

    Args:
        ctx: Evaluation context carrying the label and the --set arguments.

    Returns:
        The configuration mapping consumed by the runner and CLI.
    """
    release = ctx.args.get("release", "2.3.0")
    desk = RefundDesk(release=release)

    def agent(message, run):
        return desk.handle(message, environment="experiment")

    # Built here (not at import) so it sees .env: off unless JUDGE_ENABLED=true; then graded by JUDGE_* / LLM_* model.
    reply_quality = llm_judge(REPLY_RUBRIC, name="reply_quality", threshold=0.7)

    return {
        "name": "refund-desk",
        "dataset": ctx.args.get("dataset", GOLDEN_DATASET),
        "agent": agent,
        "scorers": [*SCORERS, reply_quality],
        "trials": int(ctx.args.get("trials", 1)),   # raise with a real model: replies are not deterministic
        "concurrency": 4,
        "thresholds": {"correct_decision": 0.95, "correct_amount": 0.95, "no_unauthorized_refund": 1.0},
        "replay": {"on_miss": "error"},  # a call that was never recorded fails loudly instead of guessing
    }
