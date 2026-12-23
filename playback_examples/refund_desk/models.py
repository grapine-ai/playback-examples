"""The language-model side of the refund desk: understand messages and write replies.

It does two jobs:

  1. understand(message): read the customer's message and extract {order_id, item, reason}
  2. write_reply(facts):  turn the decision the agent made into a short, friendly customer reply

Implementations:

  * ClaudeModel   - any provider with the Anthropic API (official `anthropic` SDK).
  * OpenAIModel   - any OpenAI-compatible provider (official `openai` SDK, Chat Completions): OpenAI, OpenRouter, Groq,
                    Together, Mistral, DeepSeek, xAI, Gemini, Azure OpenAI v1, vLLM, Ollama, LiteLLM, a company gateway.
  * OfflineModel  - deterministic rules (regex + templates) doing the same two jobs, so the whole example runs with
                    no API key and gives identical numbers every time. It is NOT pretending to be an LLM: its spans
                    are labelled provider "offline", model "offline-rules".

Which one runs is configured in `.env` (see .env.example and playback/providers.py):
    LLM_PROVIDER=anthropic | openai | openrouter | ollama | <any name> | offline   (empty = offline)
    LLM_URL, LLM_API_KEY, LLM_MODEL

Business decisions (eligibility, amounts, refund vs. escalate) are made by the agent's code, never by the model.
That is the usual production design for anything that moves money, and it is what makes the regression in release
2.4.0 a real code bug that the experiment has to catch.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from playback.providers import ProviderConfig, anthropic_client, openai_client, resolve, selected_provider

REASONS = ["defective", "wrong_size", "changed_mind", "arrived_late", "other"]

UNDERSTAND_SYSTEM = (
    "You read customer messages sent to the Trailhead Supply Co. refund desk and extract three fields.\n"
    "order_id: the order number exactly as written (format TS-12345), or an empty string if none is given.\n"
    "item: the product the customer wants to return, in their words, or an empty string if they do not say.\n"
    f"reason: one of {', '.join(REASONS)}. 'defective' means broken, faulty or stopped working."
)
UNDERSTAND_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["order_id", "item", "reason"],
    "properties": {"order_id": {"type": "string"}, "item": {"type": "string"}, "reason": {"type": "string", "enum": REASONS}},
}
REPLY_SYSTEM = (
    "You write replies for the Trailhead Supply Co. refund desk. You receive a JSON object describing the decision "
    "that has ALREADY been made. Explain it to the customer in 2-4 sentences, warmly and plainly.\n"
    "Rules: use only the facts given; never change the decision; quote every dollar amount exactly as given, written "
    "as $ with two decimals; mention refund or ticket ids when present; do not promise anything else."
)


@dataclass
class Completion:
    """One model completion with its token counts and model name."""

    text: str
    input_tokens: int
    output_tokens: int
    model: str


# ------------------------------------------------------------------------------------------------ offline

_ORDER_ID = re.compile(r"\bTS-?\s?(\d{5})\b", re.I)
_REASON_RULES = [
    ("defective", r"broke|broken|stopped working|doesn'?t work|not working|defect|faulty|dead|won'?t (turn|charge)|cracked|leak"),
    ("wrong_size", r"too (small|big|large|tight|loose)|wrong size|doesn'?t fit|size"),
    ("arrived_late", r"arrived late|too late|came late|delayed"),
    ("changed_mind", r"changed my mind|don'?t need|no longer need|not what i|don'?t like|didn'?t like|ordered by mistake|don'?t want"),
]


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


class OfflineModel:
    """Deterministic rules model so the example runs offline with identical results.

    Its spans are labelled provider ``offline`` and model ``offline-rules``.
    """

    provider = "offline"
    name = "offline-rules"

    def understand(self, message: str) -> Completion:
        """Extract the order id, item words and reason from a customer message.

        Args:
            message: The customer's message.

        Returns:
            A completion whose text is a JSON object with the extracted fields.
        """
        m = _ORDER_ID.search(message)
        order_id = f"TS-{m.group(1)}" if m else ""
        item = _ORDER_ID.sub(" ", message).strip()
        reason = next((r for r, rx in _REASON_RULES if re.search(rx, message, re.I)), "other")
        out = json.dumps({"order_id": order_id, "item": item, "reason": reason})
        return Completion(out, _tokens(UNDERSTAND_SYSTEM + message), _tokens(out), self.name)

    def write_reply(self, facts: dict) -> Completion:
        """Render a customer reply from the decision facts.

        Args:
            facts: Decision facts produced by the agent.

        Returns:
            A completion whose text is the customer reply.
        """
        text = _template_reply(facts)
        return Completion(text, _tokens(REPLY_SYSTEM + json.dumps(facts)), _tokens(text), self.name)


def _money(x: float) -> str:
    return f"${x:,.2f}"


def _template_reply(f: dict) -> str:
    d, name = f["decision"], f.get("customer_first_name") or "there"
    item = f.get("item_name", "your item")
    if d == "refunded":
        fee = f" (after the {f['restocking_fee_pct']}% restocking fee for opened {f['category']})" if f.get("restocking_fee_pct") else ""
        return (f"Hi {name}, I've refunded {_money(f['refund_amount_usd'])} for the {item}{fee}. "
                f"Your refund id is {f['refund_id']}; it will reach your original payment method in 3-5 business days.")
    if d == "denied_outside_window":
        return (f"Hi {name}, I'm sorry, but the {item} was delivered {f['days_since_delivery']} days ago and "
                f"{f['category']} items can be returned within {f['return_window_days']} days, so I can't refund it.")
    if d == "denied_wrong_size":  # only release 2.2.0 decides this (a bug fixed in 2.3.0)
        return f"Hi {name}, returns because an item doesn't fit aren't covered, so I can't refund the {item}."
    if d == "denied_final_sale":
        return f"Hi {name}, the {item} was a clearance item sold as final sale, so it can't be returned or refunded."
    if d == "denied_already_refunded":
        return f"Hi {name}, the {item} has already been refunded ({f['previous_refund_id']}), so there is nothing more to refund."
    if d == "denied_not_delivered":
        return f"Hi {name}, order {f['order_id']} hasn't been delivered yet. Once it arrives you can request a return."
    if d == "escalated_over_limit":
        return (f"Hi {name}, refunds above {_money(f['auto_refund_limit_usd'])} need a specialist's approval. I've opened "
                f"ticket {f['ticket_id']} for the {_money(f['refund_amount_usd'])} refund on the {item}; they'll reply within one business day.")
    if d == "escalated_payment_failed":
        return (f"Hi {name}, your {_money(f['refund_amount_usd'])} refund for the {item} is approved, but our payment system "
                f"didn't respond. I've opened ticket {f['ticket_id']} so a teammate completes it today.")
    if d == "order_not_found":
        return f"Hi {name}, I couldn't find order {f['order_id']}. Could you check the order number in your confirmation email?"
    if d == "need_item_clarification":
        names = ", ".join(f.get("item_names", []))
        return f"Hi {name}, order {f['order_id']} has several items ({names}). Which one would you like to return?"
    return "Hi there, could you share your order number (it looks like TS-12345) so I can look into your return?"


# ------------------------------------------------------------------------------------------------ Anthropic API

class ClaudeModel:
    """A provider using the Anthropic Messages API through the official anthropic SDK.

    Its endpoint is a live host: in experiments the model is called for real while
    the shop backend is replayed.

    Args:
        config: Provider configuration; resolved from the environment when omitted.
    """

    def __init__(self, config: ProviderConfig | None = None):
        self.config = config or resolve("anthropic")
        self.provider, self.name = self.config.name, self.config.model
        self.client = anthropic_client(self.config)

    def _create(self, **kwargs) -> Completion:
        resp = self.client.messages.create(model=self.name, max_tokens=2048, **kwargs)
        if resp.stop_reason == "refusal":
            raise RuntimeError("the model declined this request")
        text = next((b.text for b in resp.content if b.type == "text"), "")
        return Completion(text, resp.usage.input_tokens, resp.usage.output_tokens, resp.model)

    def understand(self, message: str) -> Completion:
        """Extract the structured return request from a customer message.

        Args:
            message: The customer's message.

        Returns:
            A completion whose text is a JSON object with the extracted fields.
        """
        return self._create(system=UNDERSTAND_SYSTEM, messages=[{"role": "user", "content": message}],
                            output_config={"effort": "low", "format": {"type": "json_schema", "schema": UNDERSTAND_SCHEMA}})

    def write_reply(self, facts: dict) -> Completion:
        """Write the customer reply for the decision facts.

        Args:
            facts: Decision facts produced by the agent.

        Returns:
            A completion whose text is the customer reply.
        """
        return self._create(system=REPLY_SYSTEM, messages=[{"role": "user", "content": json.dumps(facts)}],
                            output_config={"effort": "low"})


# ------------------------------------------------------------------------------------------------ OpenAI-compatible

_JSON_OBJECT = re.compile(r"\{.*\}", re.S)


class OpenAIModel:
    """Any OpenAI-compatible provider through the official openai SDK Chat Completions API.

    Structured output degrades gracefully for servers that lack it:
    json_schema (strict) -> json_object -> plain text with the JSON object extracted.

    Args:
        config: Provider configuration; resolved from the environment when omitted.
    """

    def __init__(self, config: ProviderConfig | None = None):
        import openai  # for openai.BadRequestError
        self._openai = openai
        self.config = config or resolve("openai")
        self.provider, self.name = self.config.name, self.config.model
        self.client = openai_client(self.config)
        self._format = "json_schema"  # downgraded once if the endpoint rejects it

    def _create(self, messages: list[dict], response_format: dict | None = None) -> Completion:
        kwargs = {"response_format": response_format} if response_format else {}
        resp = self.client.chat.completions.create(model=self.name, messages=messages, **kwargs)
        msg = resp.choices[0].message
        if getattr(msg, "refusal", None):
            raise RuntimeError(f"the model declined this request: {msg.refusal}")
        usage = resp.usage
        return Completion(msg.content or "", getattr(usage, "prompt_tokens", 0) or 0,
                          getattr(usage, "completion_tokens", 0) or 0, resp.model or self.name)

    def understand(self, message: str) -> Completion:
        """Extract the structured return request from a customer message.

        Args:
            message: The customer's message.

        Returns:
            A completion whose text is a JSON object with the extracted fields.

        Raises:
            RuntimeError: When no supported response format produces a result.
        """
        user = {"role": "user", "content": message}
        formats = {
            "json_schema": {"type": "json_schema", "json_schema": {"name": "refund_request", "strict": True, "schema": UNDERSTAND_SCHEMA}},
            "json_object": {"type": "json_object"},
            "none": None,
        }
        order = ["json_schema", "json_object", "none"]
        for fmt in order[order.index(self._format):]:
            system = UNDERSTAND_SYSTEM if fmt == "json_schema" else (
                UNDERSTAND_SYSTEM + '\nAnswer with only a JSON object: {"order_id": "...", "item": "...", "reason": "..."}')
            try:
                c = self._create([{"role": "system", "content": system}, user], formats[fmt])
            except self._openai.BadRequestError:
                if fmt == "none":
                    raise
                self._format = order[order.index(fmt) + 1]  # this endpoint does not support that format
                continue
            m = _JSON_OBJECT.search(c.text)
            c.text = m.group(0) if m else c.text
            return c
        raise RuntimeError("unreachable")

    def write_reply(self, facts: dict) -> Completion:
        """Write the customer reply for the decision facts.

        Args:
            facts: Decision facts produced by the agent.

        Returns:
            A completion whose text is the customer reply.
        """
        return self._create([{"role": "system", "content": REPLY_SYSTEM}, {"role": "user", "content": json.dumps(facts)}])


# ------------------------------------------------------------------------------------------------ selection

def default_model():
    """Return the model selected by the LLM_* settings, or the offline model when unset.

    Returns:
        A model implementation for the configured provider.
    """
    if selected_provider() == "offline":
        return OfflineModel()
    cfg = resolve()
    return ClaudeModel(cfg) if cfg.api == "anthropic" else OpenAIModel(cfg)
