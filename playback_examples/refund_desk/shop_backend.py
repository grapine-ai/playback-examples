"""Trailhead Supply Co. shop backend: orders, returns policies, payments and tickets.

The refund desk agent works against this local HTTP service. In your company this is your real backend (or its staging copy). Here it is a small local HTTP service so the example
runs anywhere. It behaves like a real one in the ways that matter for testing an agent:

  * it has state: issuing a refund is a WRITE (money leaves), and refunding the same line twice is rejected (409);
  * its answers depend on the date: "delivered 18 days ago" is only true today (`as_of` is in every order response);
  * it can fail: `faults` makes the payments provider time out, the order DB error, or everything slow.

Endpoints
    GET  /orders/{order_id}              order with line items, delivery date and `as_of` (the backend's today)
    GET  /policies/{category}            return window, restocking fee, auto-refund limit for a product category
    GET  /refunds?order_id=...           refunds already issued for an order
    POST /refunds                        issue a refund   {order_id, sku, quantity, amount_usd, reason}
    POST /tickets                        open a ticket for a human agent   {order_id, queue, priority, summary}

Run it on its own:  python -m playback_examples.refund_desk.shop_backend   (port 4100)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: F401  (ThreadingHTTPServer: type only)
from urllib.parse import parse_qs, urlsplit

# ------------------------------------------------------------------------------------------------ returns policy
# Owned by the merchandising team; the agent must look it up, not assume it.
AUTO_REFUND_LIMIT_USD = 250.00  # above this a human must approve the refund

POLICIES = {
    "apparel":     {"return_window_days": 30, "restocking_fee_pct": 0,  "returnable": True},
    "footwear":    {"return_window_days": 30, "restocking_fee_pct": 0,  "returnable": True},
    "electronics": {"return_window_days": 15, "restocking_fee_pct": 15, "returnable": True},
    "camping":     {"return_window_days": 60, "restocking_fee_pct": 0,  "returnable": True},
    "clearance":   {"return_window_days": 0,  "restocking_fee_pct": 0,  "returnable": False},  # final sale
}


def policy_payload(category: str) -> dict:
    """Build the returns policy response for one product category.

    Args:
        category: Product category key from the shop policies.

    Returns:
        The policy document served by the policy endpoint.
    """
    return {"category": category, **POLICIES[category], "defective_waives_fee": True,
            "auto_refund_limit_usd": AUTO_REFUND_LIMIT_USD}


# ------------------------------------------------------------------------------------------------ seed orders
# (order_id, customer_id, customer_name, [(sku, name, category, unit_price, qty)], delivered_days_ago | None=in transit)
# Orders TS-10001..TS-10022 back the golden dataset (golden_dataset.json). TS-2xxxx are generated production orders.
SEED_ORDERS = [
    ("TS-10001", "C-3101", "Maya Lopez",     [("APP-RJ-01", "Stormline rain jacket", "apparel", 129.00, 1)], 10),
    ("TS-10002", "C-3102", "Ben Carter",     [("APP-MH-02", "Merino hoodie", "apparel", 89.50, 1)], 25),
    ("TS-10003", "C-3103", "Ana Silva",      [("APP-FV-03", "Fleece vest", "apparel", 64.00, 1)], 41),
    ("TS-10004", "C-3104", "Tom Becker",     [("FTW-TR-04", "Ridge trail runners", "footwear", 139.95, 1)], 5),
    ("TS-10005", "C-3105", "Lena Novak",     [("FTW-HB-05", "Summit hiking boots", "footwear", 189.00, 1)], 33),
    ("TS-10006", "C-3106", "Omar Haddad",    [("ELC-HL-06", "Beacon headlamp", "electronics", 49.99, 1)], 8),
    ("TS-10007", "C-3107", "Priya Raman",    [("ELC-GW-07", "Altitude GPS watch", "electronics", 229.00, 1)], 6),
    ("TS-10008", "C-3108", "Jonas Berg",     [("ELC-BS-08", "Rugged bluetooth speaker", "electronics", 79.00, 1)], 12),
    ("TS-10009", "C-3109", "Chloe Martin",   [("ELC-AC-09", "Trail action camera", "electronics", 199.00, 1)], 18),
    ("TS-10010", "C-3110", "Diego Ruiz",     [("ELC-PB-10", "20000mAh power bank", "electronics", 59.00, 1)], 22),
    ("TS-10011", "C-3111", "Hana Sato",      [("ELC-SC-11", "Foldable solar charger", "electronics", 119.00, 1)], 27),
    ("TS-10012", "C-3112", "Sam Okafor",     [("ELC-WE-12", "Wireless sport earbuds", "electronics", 99.00, 1)], 16),
    ("TS-10013", "C-3113", "Ella Fischer",   [("CLR-SP-13", "Clearance sleeping pad", "clearance", 39.00, 1)], 4),
    ("TS-10014", "C-3114", "Noah Kim",       [("CLR-BN-14", "Clearance wool beanie", "clearance", 14.00, 1)], 2),
    ("TS-10015", "C-3115", "Grace Liu",      [("CMP-TN-15", "Ridgeline 2-person tent", "camping", 219.00, 1)], 45),
    ("TS-10016", "C-3116", "Ivan Petrov",    [("CMP-CS-16", "Backcountry camp stove", "camping", 74.50, 1)], 38),
    ("TS-10017", "C-3117", "Zoe Adams",      [("CMP-TP-17", "Carbon trekking poles", "camping", 59.95, 1)], 9),
    ("TS-10018", "C-3118", "Lucas Moreau",   [("CMP-SB-18", "Down sleeping bag", "camping", 349.00, 1)], 7),
    ("TS-10019", "C-3119", "Aisha Bello",    [("APP-BL-19", "Merino base layer", "apparel", 54.00, 1)], 6),
    ("TS-10020", "C-3120", "Ethan Wright",   [("FTW-CS-20", "Camp sandals", "footwear", 45.00, 1)], None),
    ("TS-10021", "C-3121", "Sofia Rossi",    [("APP-SH-21", "Sun hat", "apparel", 28.00, 1), ("APP-IG-21", "Insulated gloves", "apparel", 34.00, 1),
                                              ("APP-HS-21", "Hiking socks 3-pack", "apparel", 24.00, 1)], 11),
    ("TS-10022", "C-3122", "Kenji Watanabe", [("CMP-HM-22", "Ultralight hammock", "camping", 69.00, 1), ("CMP-WF-22", "Water filter", "camping", 42.00, 1)], 14),
]
# Refunds that already happened before today (a customer asking twice is a real, common case).
SEED_REFUNDS = [{"refund_id": "RF-40001", "order_id": "TS-10019", "sku": "APP-BL-19", "quantity": 1, "amount_usd": 54.00,
                 "reason": "wrong_size", "status": "issued"}]

_PRODUCTS = [  # used to generate the production order book
    ("Trail running shorts", "apparel", 42.00), ("Packable down jacket", "apparel", 159.00), ("Hiking pants", "apparel", 74.00),
    ("Waterproof hiking shoes", "footwear", 129.00), ("Approach shoes", "footwear", 119.00),
    ("Rechargeable lantern", "electronics", 39.00), ("Satellite communicator", "electronics", 299.00),
    ("Handheld GPS", "electronics", 189.00), ("Insulated water bottle", "camping", 32.00),
    ("Camp chair", "camping", 64.00), ("Bear canister", "camping", 79.00), ("3-season tent", "camping", 289.00),
    ("Clearance rain poncho", "clearance", 12.00),
]
_NAMES = ["Alex Kim", "Rosa Diaz", "Mark Chen", "Julia Weber", "Ravi Patel", "Nora Jensen", "Luis Gomez", "Emma Brown",
          "Kofi Mensah", "Sara Cohen", "Yuki Tanaka", "Paul Dubois", "Mia Schultz", "Arjun Mehta", "Clara Rossi"]


def generated_orders(n: int = 100, seed: int = 7) -> list[tuple]:
    """Generate synthetic production orders for the shop's order book.

    Args:
        n: Number of orders to generate.
        seed: Random seed so the order book is reproducible.

    Returns:
        Order tuples in the same shape as the seed orders.
    """
    rng = random.Random(seed)
    out = []
    for i in range(n):
        name, cat, price = rng.choice(_PRODUCTS)
        sku = f"{cat[:3].upper()}-{20000 + i}"
        cust = 4000 + rng.randrange(len(_NAMES))
        out.append((f"TS-{20001 + i}", f"C-{cust}", _NAMES[cust - 4000], [(sku, name, cat, price, 1)],
                    None if rng.random() < 0.05 else rng.randint(1, 70)))
    return out


# ------------------------------------------------------------------------------------------------ server

@dataclass
class Faults:
    """Failure and latency knobs used to simulate an incident on the backend."""

    payments_fail_rate: float = 0.0   # POST /refunds answers 503 "payment provider timeout"
    orders_error_rate: float = 0.0    # GET /orders answers 500
    slow_ms: int = 0                  # added latency on every call
    rng: random.Random = field(default_factory=lambda: random.Random(42))


class ShopBackend:
    """In-memory shop state and routing for the local HTTP service.

    Args:
        as_of: The backend's "today" used for delivery dates (defaults to today).
    """

    def __init__(self, as_of: dt.date | None = None):
        self.as_of = as_of or dt.date.fromisoformat(os.environ.get("TRAILHEAD_AS_OF", dt.date.today().isoformat()))
        self.orders: dict[str, dict] = {}
        for oid, cid, cname, items, delivered_ago in [*SEED_ORDERS, *generated_orders()]:
            delivered = self.as_of - dt.timedelta(days=delivered_ago) if delivered_ago is not None else None
            placed = (delivered or self.as_of) - dt.timedelta(days=4)
            self.orders[oid] = {
                "order_id": oid, "customer_id": cid, "customer_name": cname, "currency": "USD",
                "placed_at": placed.isoformat(), "delivered_at": delivered.isoformat() if delivered else None,
                "status": "delivered" if delivered else "in_transit",
                "items": [{"sku": s, "name": n, "category": c, "unit_price_usd": p, "quantity": q} for s, n, c, p, q in items],
            }
        self.refunds: list[dict] = [dict(r) for r in SEED_REFUNDS]
        self.tickets: list[dict] = []
        self.faults = Faults()
        self.calls = 0
        self.lock = threading.Lock()

    def refunds_issued_since_start(self) -> int:
        """Count refunds issued through this backend instance.

        Returns:
            Number of new refunds beyond the seed refunds.
        """
        return len(self.refunds) - len(SEED_REFUNDS)

    def handle(self, method: str, path: str, query: dict, body: dict | None) -> tuple[int, dict]:
        """Route one HTTP request to the shop state.

        Args:
            method: HTTP method such as ``GET`` or ``POST``.
            path: Request path starting with a slash.
            query: Parsed query string parameters.
            body: Parsed JSON request body, or None.

        Returns:
            The HTTP status code and JSON response payload.
        """
        with self.lock:
            self.calls += 1
            f = self.faults
            fail_orders = f.rng.random() < f.orders_error_rate
            fail_payment = f.rng.random() < f.payments_fail_rate
        if f.slow_ms:
            time.sleep(f.slow_ms / 1000)

        if method == "GET" and (m := re.fullmatch(r"/orders/([A-Za-z0-9-]+)", path)):
            if fail_orders:
                return 500, {"error": "order database unavailable"}
            order = self.orders.get(m.group(1).upper())
            if not order:
                return 404, {"error": "order not found"}
            return 200, {**order, "as_of": self.as_of.isoformat()}

        if method == "GET" and (m := re.fullmatch(r"/policies/([a-z]+)", path)):
            if m.group(1) not in POLICIES:
                return 404, {"error": "unknown category"}
            return 200, policy_payload(m.group(1))

        if method == "GET" and path == "/refunds":
            oid = (query.get("order_id") or "").upper()
            return 200, {"order_id": oid, "refunds": [r for r in self.refunds if r["order_id"] == oid]}

        if method == "POST" and path == "/refunds":
            b = body or {}
            order = self.orders.get(str(b.get("order_id", "")).upper())
            line = next((i for i in (order or {}).get("items", []) if i["sku"] == b.get("sku")), None)
            if not order or not line:
                return 422, {"error": "unknown order or sku"}
            if float(b.get("amount_usd", 0)) > line["unit_price_usd"] * line["quantity"] + 1e-9:
                return 422, {"error": "refund exceeds amount paid"}
            if fail_payment:
                return 503, {"error": "payment provider timeout"}
            with self.lock:
                if any(r["order_id"] == order["order_id"] and r["sku"] == line["sku"] for r in self.refunds):
                    return 409, {"error": "already refunded"}
                refund = {"refund_id": f"RF-{50001 + len(self.refunds)}", "order_id": order["order_id"], "sku": line["sku"],
                          "quantity": int(b.get("quantity", 1)), "amount_usd": round(float(b["amount_usd"]), 2),
                          "reason": b.get("reason", "other"), "status": "issued"}
                self.refunds.append(refund)
            return 201, refund

        if method == "POST" and path == "/tickets":
            b = body or {}
            with self.lock:
                t = {"ticket_id": f"TK-{7001 + len(self.tickets)}", "order_id": b.get("order_id"), "queue": b.get("queue", "support"),
                     "priority": b.get("priority", "normal"), "summary": b.get("summary", ""), "status": "open"}
                self.tickets.append(t)
            return 201, t

        return 404, {"error": f"no route for {method} {path}"}


def _handler(backend: ShopBackend):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _do(self):
            parts = urlsplit(self.path)
            n = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                body = json.loads(raw) if raw else None
            except ValueError:
                body = None
            status, payload = backend.handle(self.command, parts.path, {k: v[-1] for k, v in parse_qs(parts.query).items()}, body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _do
    return H


class RunningBackend:
    """A running shop backend HTTP server and its URL.

    Args:
        backend: The shop state served by the HTTP handler.
        httpd: The already-bound HTTP server instance.
    """

    def __init__(self, backend: ShopBackend, httpd: ThreadingHTTPServer):
        self.backend = backend
        self.httpd = httpd
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        """Stop the HTTP server and release its port."""
        self.httpd.shutdown()
        self.httpd.server_close()


def start_backend(port: int = 4100, as_of: dt.date | None = None) -> RunningBackend:
    """Start the shop backend on a local port.

    Args:
        port: TCP port to listen on (0 picks a free port).
        as_of: The backend's "today" used for delivery dates.

    Returns:
        The running backend handle with its URL.
    """
    from playback.server.app import bind_http_server  # refuses to share the port with another process
    backend = ShopBackend(as_of)
    return RunningBackend(backend, bind_http_server("127.0.0.1", port, _handler(backend)))


if __name__ == "__main__":
    import signal
    import sys
    from playback.env import load_env
    from playback.server.app import PortInUseError
    load_env()
    try:
        running_backend = start_backend(int(os.environ.get("TRAILHEAD_PORT", 4100)))
    except PortInUseError as e:
        print(f"error: {e}  (set TRAILHEAD_PORT to use another port)", file=sys.stderr)
        sys.exit(1)
    print(f"Trailhead Supply backend on {running_backend.url}  (as of {running_backend.backend.as_of})  e.g. GET {running_backend.url}/orders/TS-10007")
    # Signal handlers (like playback.server): a bare Event().wait() swallows Ctrl+C on Windows.
    done = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: done.set())
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, lambda *_: done.set())
    try:
        while not done.wait(0.5):
            pass
    finally:
        running_backend.close()
    print("backend stopped")
