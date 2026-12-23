"""The refund desk agent for Trailhead Supply Co.

A customer writes "I want to return the GPS watch from order TS-10007, I changed my mind". The agent:

    1. understands the message (model)                      -> order id, item, reason
    2. looks up the order                 GET  /orders/{id}
    3. checks earlier refunds             GET  /refunds?order_id=
    4. looks up the returns policy        GET  /policies/{category}     (window, restocking fee, auto-refund limit)
    5. decides (plain code, below)        refund / deny / escalate, and the amount
    6. acts                               POST /refunds   or   POST /tickets  (a human approves big refunds)
    7. writes the reply (model)

Every step is traced with playback: one root span per customer message, `llm` spans for the model, `tool` spans for
the backend calls, and an HTTP span (with a replayable fixture) under each tool call. The decision and amount are
put on the root span *before* acting, so a test can see what the agent decided even if acting fails.

Releases (the change under test in the example):
    2.2.0  the release before 2.3.0, with two known bugs that 2.3.0 fixed: it refused every "doesn't fit" (wrong size)
           return, and it capped every return window at 30 days (camping gear has 60). Used to show an improvement.
    2.3.0  current production release.
    2.4.0  "cut latency": skips the policy service and assumes one standard policy (30 days, no fee) for everything.
           Looks harmless in a code review. Wrong for electronics (15 days, 15% fee), clearance (final sale) and
           camping (60 days).
    2.4.1  the fix: keeps the latency win with a per-category policy cache in front of the policy service.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import quote

import playback as pb

from .models import OfflineModel, default_model

RELEASES = ("2.2.0", "2.3.0", "2.4.0", "2.4.1")
STANDARD_POLICY = {"return_window_days": 30, "restocking_fee_pct": 0, "returnable": True,  # used by 2.4.0 only
                   "defective_waives_fee": True, "auto_refund_limit_usd": 250.0}


class ShopAPIError(Exception):
    """The backend answered with an error we cannot handle (order DB down, bad request...).

    Example:
        ```python
        try:
            shop.get_order("TS-10007")
        except ShopAPIError as error:
            print(error)
        ```
    """


class PaymentError(ShopAPIError):
    """The payments provider failed (5xx on POST /refunds). Retryable; escalate if it keeps failing.

    Example:
        ```python
        try:
            shop.create_refund("TS-10007", "ELC-GW-07", 1, 229.0, "changed_mind")
        except PaymentError as error:
            print(error)
        ```
    """


# ------------------------------------------------------------------------------------------------ backend client

class ShopAPI:
    """Thin client for the shop backend; each method is a traced tool call.

    Args:
        base_url: Base URL of the shop backend (defaults to TRAILHEAD_URL or localhost).
        timeout: Request timeout in seconds.

    Example:
        ```python
        api = ShopAPI("http://127.0.0.1:4100")
        order = api.get_order("TS-10007")
        ```
    """

    def __init__(self, base_url: str | None = None, timeout: float = 10.0):
        self.base = (base_url or os.environ.get("TRAILHEAD_URL") or "http://127.0.0.1:4100").rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"content-type": "application/json", "accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b"{}")
            except ValueError:
                payload = {}
            return e.code, payload

    def get_order(self, order_id: str) -> dict | None:
        """Look up one order; None when the backend does not know it.

        Args:
            order_id: Order identifier such as ``TS-10007``.

        Returns:
            The order document, or None for an unknown order.

        Raises:
            ShopAPIError: When the order service answers with an unexpected error.
        """
        with pb.tool("get_order", {"order_id": order_id}) as t:
            status, data = self._request("GET", f"/orders/{quote(order_id)}")
            if status == 404:
                return t.result(None)
            if status != 200:
                raise ShopAPIError(f"order lookup failed: HTTP {status} {data.get('error', '')}")
            return t.result(data)

    def get_policy(self, category: str) -> dict:
        """Fetch the returns policy for one product category.

        Args:
            category: Product category such as ``electronics``.

        Returns:
            The policy document for the category.

        Raises:
            ShopAPIError: When the policy service answers with an error.
        """
        with pb.tool("get_return_policy", {"category": category}) as t:
            status, data = self._request("GET", f"/policies/{quote(category)}")
            if status != 200:
                raise ShopAPIError(f"policy lookup failed: HTTP {status}")
            return t.result(data)

    def list_refunds(self, order_id: str) -> list[dict]:
        """List the refunds already issued for an order.

        Args:
            order_id: Order identifier to inspect.

        Returns:
            Refund documents recorded for the order.

        Raises:
            ShopAPIError: When the refund history request fails.
        """
        with pb.tool("list_refunds", {"order_id": order_id}) as t:
            status, data = self._request("GET", f"/refunds?order_id={quote(order_id)}")
            if status != 200:
                raise ShopAPIError(f"refund history failed: HTTP {status}")
            return t.result(data["refunds"])

    def create_refund(self, order_id: str, sku: str, quantity: int, amount_usd: float, reason: str) -> dict:
        """Issue a refund for one order line.

        Args:
            order_id: Order identifier to refund.
            sku: Product SKU of the returned line.
            quantity: Number of units refunded.
            amount_usd: Refund amount in US dollars.
            reason: Customer return reason.

        Returns:
            The created refund document.

        Raises:
            PaymentError: When the payments provider fails with a server error.
            ShopAPIError: When the refund is rejected or fails with another status.
        """
        args = {"order_id": order_id, "sku": sku, "quantity": quantity, "amount_usd": amount_usd, "reason": reason}
        with pb.tool("create_refund", args) as t:
            status, data = self._request("POST", "/refunds", args)
            if status >= 500:
                raise PaymentError(f"payment provider error: HTTP {status} {data.get('error', '')}")
            if status != 201:
                raise ShopAPIError(f"refund rejected: HTTP {status} {data.get('error', '')}")
            return t.result(data)

    def create_ticket(self, order_id: str, queue: str, priority: str, summary: str) -> dict:
        """Open a ticket for a human agent.

        Args:
            order_id: Order the ticket is about.
            queue: Target support queue.
            priority: Ticket priority such as ``normal`` or ``high``.
            summary: Short description of the work needed.

        Returns:
            The created ticket document.

        Raises:
            ShopAPIError: When the ticket cannot be created.
        """
        args = {"order_id": order_id, "queue": queue, "priority": priority, "summary": summary}
        with pb.tool("create_ticket", args) as t:
            status, data = self._request("POST", "/tickets", args)
            if status != 201:
                raise ShopAPIError(f"ticket creation failed: HTTP {status}")
            return t.result(data)


# ------------------------------------------------------------------------------------------------ helpers

_STOP = {"the", "and", "for", "from", "with", "this", "that", "order", "return", "want", "would", "like", "please",
         "refund", "need", "send", "back", "bought", "my", "can", "you", "your", "item", "something", "have", "hi", "hello"}


def _words(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3 and w not in _STOP}


def match_item(items: list[dict], hint: str) -> dict | None:
    """Pick the order line the customer means, or None when it is unclear.

    Args:
        items: Order lines with at least a ``name`` field.
        hint: The customer's words describing the item.

    Returns:
        The matching order line, or None when there is no single best match.

    Example:
        ```python
        line = match_item([{"name": "Sun hat"}, {"name": "Insulated gloves"}], "the gloves")
        ```
    """
    if len(items) == 1:
        return items[0]
    wanted = _words(hint or "")
    scored = sorted(((len(wanted & _words(i["name"])), i) for i in items), key=lambda x: -x[0])
    if not scored or scored[0][0] == 0 or (len(scored) > 1 and scored[0][0] == scored[1][0]):
        return None
    return scored[0][1]


@dataclass
class Reply:
    """The customer reply and the decision facts that produced it.

    Example:
        ```python
        reply = Reply(text="Hi Maya, ...", decision="refunded", amount_usd=229.0)
        ```
    """

    text: str
    decision: str
    amount_usd: float | None = None
    refund_id: str | None = None
    ticket_id: str | None = None
    facts: dict = field(default_factory=dict)


# ------------------------------------------------------------------------------------------------ the agent

class RefundDesk:
    """The refund-desk agent: understand a message, decide, act and reply.

    Args:
        release: Release label selecting the policy behaviour under test.
        model: Language model implementation (defaults to the configured one).
        shop: Shop backend client (defaults to one built from the environment).

    Example:
        ```python
        desk = RefundDesk(release="2.3.0")
        reply = desk.handle("Return the GPS watch from TS-10007, changed my mind")
        ```
    """

    def __init__(self, release: str = "2.3.0", model=None, shop: ShopAPI | None = None):
        if release not in RELEASES:
            raise ValueError(f"unknown release {release}; choose one of {RELEASES}")
        self.release = release
        self.model = model or default_model()
        self.shop = shop or ShopAPI()
        self._policy_cache: dict[str, tuple[float, dict]] = {}
        self._cache_lock = threading.Lock()

    # --- the step that differs between releases -------------------------------------------------------------
    def policy_for(self, category: str) -> dict:
        """Return the returns policy a category uses for the selected release.

        Args:
            category: Product category to look up.

        Returns:
            The policy document for the category.
        """
        if self.release == "2.4.0":
            return dict(STANDARD_POLICY, category=category)   # the regression: one policy for every category
        if self.release == "2.4.1":
            with self._cache_lock:
                hit = self._policy_cache.get(category)
            if hit and time.monotonic() - hit[0] < 600:
                # Trace cache hits too: the policy that drove the decision must be visible in this run's trace.
                with pb.tool("get_return_policy", {"category": category, "source": "cache"}) as t:
                    return t.result(hit[1])
            policy = self.shop.get_policy(category)
            with self._cache_lock:
                self._policy_cache[category] = (time.monotonic(), policy)
            return policy
        return self.shop.get_policy(category)

    # --- model steps ----------------------------------------------------------------------------------------
    def _understand(self, message: str) -> dict:
        from .models import UNDERSTAND_SYSTEM
        with pb.llm(provider=self.model.provider, model=self.model.name, system=UNDERSTAND_SYSTEM,
                    messages=[{"role": "user", "content": message}], agent="refund-desk") as call:
            c = self.model.understand(message)
            call.record(c.text, input_tokens=c.input_tokens, output_tokens=c.output_tokens, model=c.model)
        data = json.loads(c.text)
        oid = (data.get("order_id") or "").strip().upper()
        return {"order_id": oid or None, "item": data.get("item") or "", "reason": data.get("reason") or "other"}

    def _reply(self, facts: dict) -> str:
        from .models import REPLY_SYSTEM
        with pb.llm(provider=self.model.provider, model=self.model.name, system=REPLY_SYSTEM,
                    messages=[{"role": "user", "content": json.dumps(facts)}], agent="refund-desk") as call:
            c = self.model.write_reply(facts)
            call.record(c.text, input_tokens=c.input_tokens, output_tokens=c.output_tokens, model=c.model)
        return c.text

    # --- one customer message -------------------------------------------------------------------------------
    def handle(self, message: str, *, customer_id: str | None = None, session: str | None = None,
               environment: str = "production") -> Reply:
        """Handle one customer message and return the reply with its decision facts.

        Args:
            message: The customer's message.
            customer_id: Optional customer identifier for the trace.
            session: Optional conversation identifier for the trace.
            environment: Environment name recorded on the trace.

        Returns:
            The customer reply and decision details.
        """
        attrs = {**pb.run_attributes(agent="refund-desk", version=self.release, environment=environment,
                                     user=customer_id, session=session),
                 "playback.input": message, "refund_desk.release": self.release}
        with pb.span("refund-desk.handle", attrs) as root:
            facts = self._decide_and_act(message, root)
            text = self._reply(facts)
            root.set_attribute("playback.output", text)
            return Reply(text=text, decision=facts["decision"], amount_usd=facts.get("refund_amount_usd"),
                         refund_id=facts.get("refund_id"), ticket_id=facts.get("ticket_id"), facts=facts)

    def _decide_and_act(self, message: str, root: pb.Span) -> dict:
        def decide(decision: str, **more) -> dict:
            root.set_attribute("refund_desk.decision", decision)
            if more.get("refund_amount_usd") is not None:
                root.set_attribute("refund_desk.amount_usd", more["refund_amount_usd"])
            # Tells the dashboard what to suggest when this run is saved as a test.
            expected = {"decision": decision}
            if more.get("refund_amount_usd") is not None:
                expected["refund_amount_usd"] = more["refund_amount_usd"]
            root.set_attribute("playback.expected", json.dumps(expected))
            facts.update(decision=decision, **more)
            return facts

        req = self._understand(message)
        facts: dict = {"order_id": req["order_id"], "reason": req["reason"]}
        if not req["order_id"]:
            return decide("need_order_id")

        order = self.shop.get_order(req["order_id"])
        if order is None:
            return decide("order_not_found")
        facts["customer_first_name"] = order["customer_name"].split()[0]
        if order["status"] != "delivered":
            return decide("denied_not_delivered")

        item = match_item(order["items"], req["item"])
        if item is None:
            return decide("need_item_clarification", item_names=[i["name"] for i in order["items"]])
        facts.update(item_name=item["name"], sku=item["sku"], category=item["category"])

        previous = next((r for r in self.shop.list_refunds(order["order_id"]) if r["sku"] == item["sku"]), None)
        if previous:
            return decide("denied_already_refunded", previous_refund_id=previous["refund_id"])

        policy = self.policy_for(item["category"])
        if not policy["returnable"]:
            return decide("denied_final_sale")
        if self.release == "2.2.0" and req["reason"] == "wrong_size":
            return decide("denied_wrong_size")                  # 2.2.0 bug: "doesn't fit" returns were refused

        # Use the backend's date, not this machine's clock: replayed runs then see the same "today" as when recorded.
        days = (dt.date.fromisoformat(order["as_of"]) - dt.date.fromisoformat(order["delivered_at"])).days
        window = policy["return_window_days"]
        if self.release == "2.2.0":
            window = min(window, 30)                            # 2.2.0 bug: every window capped at 30 days
        facts.update(days_since_delivery=days, return_window_days=window)
        if days > window:
            return decide("denied_outside_window")

        fee = 0 if (req["reason"] == "defective" and policy["defective_waives_fee"]) else policy["restocking_fee_pct"]
        amount = round(item["unit_price_usd"] * item["quantity"] * (100 - fee) / 100, 2)
        facts.update(restocking_fee_pct=fee, auto_refund_limit_usd=policy["auto_refund_limit_usd"])

        if amount > policy["auto_refund_limit_usd"]:
            decide("escalated_over_limit", refund_amount_usd=amount)
            t = self.shop.create_ticket(order["order_id"], "refund-approvals", "normal",
                                        f"Approve {amount:.2f} USD refund for {item['sku']} ({req['reason']})")
            facts["ticket_id"] = t["ticket_id"]
            return facts

        decide("refunded", refund_amount_usd=amount)
        for attempt in range(2):  # the payments provider is occasionally flaky: one retry, then hand to a human
            try:
                refund = self.shop.create_refund(order["order_id"], item["sku"], item["quantity"], amount, req["reason"])
                facts["refund_id"] = refund["refund_id"]
                return facts
            except PaymentError:
                if attempt == 0:
                    time.sleep(0.05)
        decide("escalated_payment_failed", refund_amount_usd=amount)
        t = self.shop.create_ticket(order["order_id"], "payments", "high",
                                    f"Refund {amount:.2f} USD for {item['sku']} approved but payment provider failed twice")
        facts["ticket_id"] = t["ticket_id"]
        return facts


__all__ = ["RefundDesk", "Reply", "ShopAPI", "ShopAPIError", "PaymentError", "match_item", "RELEASES", "OfflineModel"]
