"""Realistic production traffic for the refund desk: customer messages about shop orders.

Messages are generated from the backend's generated order book (TS-2xxxx), never from the golden-dataset orders,
so production refunds do not change the cases the tests were recorded on.
"""
from __future__ import annotations

import random

from .shop_backend import generated_orders

TEMPLATES = [
    "Hi, I'd like to return the {item} from order {oid}. I changed my mind.",
    "The {item} I got in order {oid} stopped working after a week. Can I get a refund?",
    "Order {oid}: the {item} is the wrong size. How do I return it?",
    "Can I send back my {item}? Order number {oid}.",
    "hello, {item} from {oid} arrived but I don't need it anymore. refund please",
    "My {item} ({oid}) is broken out of the box. I want my money back.",
]
NO_ORDER = [
    "How do I return a jacket I bought last month?",
    "I want a refund for my tent but I lost the order number.",
]


def production_messages(n: int, seed: int = 11, orders: slice = slice(None)) -> list[dict]:
    """Generate customer messages about orders in the shop's order book.

    Args:
        n: Number of messages to generate.
        seed: Random seed for reproducible traffic.
        orders: Slice picking which part of the order book customers come from.

    Returns:
        Customer messages with customer and session identifiers.
    """
    rng = random.Random(seed)
    orders = generated_orders()[orders]
    out = []
    for i in range(n):
        if rng.random() < 0.05:
            out.append({"message": rng.choice(NO_ORDER), "customer_id": f"C-{rng.randint(5000, 5999)}"})
            continue
        oid, cid, _, items, _ = rng.choice(orders)
        item_name = items[0][1].lower()
        out.append({"message": rng.choice(TEMPLATES).format(item=item_name, oid=oid), "customer_id": cid})
    for i, m in enumerate(out):
        m["session"] = f"chat-{seed}-{i:04d}"
    return out
