# Example: shipping a change to a refund agent without refunding the wrong people

This example shows the job playback exists for. It is built around an agent that moves real money, a change that looks
harmless in code review, and a production incident.

```bash
python -m playback_examples.refund_desk.walkthrough           # ~10 s, offline, deterministic
python -m playback_examples.refund_desk.walkthrough --serve   # same, then browse the runs at http://127.0.0.1:4318
python -m playback_examples.refund_desk.guided                # step by step in the dashboard (start playback-server first)
```

---

## 1. The business

**Trailhead Supply Co.** sells outdoor gear online. Customers who want to return something write to the support inbox:

> *"I'd like to return the GPS watch from order TS-10007, I changed my mind."*
> *"My Beacon headlamp from order TS-10006 stopped working after two hikes."*
> *"Can I still return my hiking boots? Order TS-10005."*

A human agent used to answer each one by opening the order, checking the returns policy, checking that the item hadn't
already been refunded, working out the amount and clicking "refund". The **refund desk** agent now does that for most
messages, and hands the rest to people.

### The returns policy (owned by merchandising, served by the policy service)

| Category | Return window | Restocking fee | Notes |
| --- | --- | --- | --- |
| apparel | 30 days | 0% | |
| footwear | 30 days | 0% | |
| electronics | **15 days** | **15%** | the fee is waived if the item is defective |
| camping | **60 days** | 0% | |
| clearance | — | — | **final sale, not returnable** |

Two more rules: refunds above **$250.00** need a human's approval (the agent opens a ticket), and a line that was already
refunded is never refunded again.

The policy changes several times a year, which is exactly why the agent is supposed to look it up instead of knowing it.

---

## 2. The agent (`agent.py`)

```
customer message
   │
   ├─ 1. understand        model   → {order_id, item, reason}
   ├─ 2. get_order         GET  /orders/{id}          → items, delivery date, backend's "today" (as_of)
   ├─ 3. list_refunds      GET  /refunds?order_id=    → already refunded?
   ├─ 4. get_return_policy GET  /policies/{category}  → window, fee, auto-refund limit
   ├─ 5. decide            plain Python               → refunded / denied_* / escalated_* / need_*
   ├─ 6. act               POST /refunds  or  POST /tickets
   └─ 7. write reply       model   → "Hi Priya, I've refunded $194.65 for the Altitude GPS watch ..."
```

Some design points matter for testing and are worth copying:

- **The model understands and writes; code decides.** Eligibility, amounts and refund-vs-escalate are ordinary Python.
  The model never chooses whether money moves. This is the normal design for agents with financial side effects, and
  it makes the decision a testable fact.
- **The decision is recorded before acting.** The root span gets `refund_desk.decision` and `refund_desk.amount_usd`
  *before* `POST /refunds`. If acting fails (payments outage, or an unrecorded call during replay), the test still knows
  what the agent decided.
- **"Today" comes from the backend** (`as_of` in the order response), not `date.today()`. "Delivered 18 days ago" is then
  part of the recording, and a test recorded on Monday gives the same answer on Friday.
- **Flaky payments are handled:** one retry, then a high-priority ticket for a human and an honest message to the
  customer (`escalated_payment_failed`).

### The model

`models.py` has three interchangeable implementations of the two language jobs (understand, write the reply):

- **`ClaudeModel`** is used for providers with the Anthropic API. It calls Claude through the official `anthropic` SDK,
  using structured JSON output for understanding.
- **`OpenAIModel`** is used for every OpenAI-compatible provider: OpenAI, OpenRouter, Groq, Together, Mistral, DeepSeek,
  xAI, Gemini, Azure OpenAI, vLLM, Ollama, LiteLLM or your company's gateway. It uses the official `openai` SDK and the
  Chat Completions API, with strict `json_schema` output for understanding. If a server doesn't support `json_schema`, it
  falls back to `json_object`, then to plain text, and remembers that choice.
- **`OfflineModel`** implements the same two jobs with regexes and templates, so the example runs anywhere with exact,
  repeatable numbers. Its spans are honestly labelled `offline / offline-rules`.

Which one runs is set in **`.env`** with four settings: `LLM_PROVIDER`, `LLM_URL`, `LLM_API_KEY` and `LLM_MODEL` (see
`.env.example`). With `LLM_PROVIDER` empty, the offline model runs.

Whichever model runs, its endpoint is a live host: the hosted APIs are on the list by default, and the `LLM_URL` you
configure (a gateway or a local server included) is added automatically. Model calls are traced but
**never recorded or replayed**, while the shop backend is. That split is the point: you test a new prompt or model
against a frozen world.

### The backend (`shop_backend.py`)

This is a local stand-in for the company's order system, policy service and payments/ticketing API. In your company it
would be your real staging backend. It behaves like a real one in the ways that matter:

- **writes are real:** `POST /refunds` issues a refund (and returns 409 if the line was already refunded);
- **answers depend on the date:** every order carries `as_of`;
- **it can fail:** `faults` can make payments time out (503), the order DB error (500), or everything slow.

---

## 3. The change under test

The team wants to cut latency. Someone notices that every message calls the policy service and proposes **release
2.4.0**:

```python
STANDARD_POLICY = {"return_window_days": 30, "restocking_fee_pct": 0, "returnable": True, ...}

def policy_for(self, category):
    if self.release == "2.4.0":
        return dict(STANDARD_POLICY, category=category)   # "most categories are 30 days anyway"
```

In review this looks fine: most categories *are* 30 days, and the diff is three lines. It is wrong for electronics
(15 days and a 15% fee), clearance (final sale) and camping (60 days).

**Release 2.4.1** gets the same latency win safely: a per-category cache in front of the policy service, with cache hits
traced as tool calls so the policy that drove each decision is still visible in the trace.

### Why ordinary testing doesn't catch this well

- Against the **live/staging backend**, every test run issues real refunds, so the second run fails with "already
  refunded". The data drifts: delivery dates age by a day every day. And if the payments provider is having a bad day,
  the comparison is meaningless.
- **Trying a few messages by hand** ("return my jacket", "return my boots") passes. They are apparel and footwear, where
  30 days happens to be right.
- **Reading the replies** isn't enough either. The 2.4.0 reply for an 18-day-old camera says "I've refunded $199.00",
  which sounds perfectly helpful.

---

## 4. The walkthrough, step by step

### Step 1: production

Release 2.3.0 answers 80 customer messages about orders in the shop's order book. Every message becomes one trace in
playback: the model calls, the tool calls, and every HTTP request with its full response. Open the dashboard and click any
run to see each step, what was sent and what came back.

### Step 2: the incident

Nothing in the code changes, but the payments provider starts timing out (70% of calls), the order DB fails 20% of the
time, and everything gets 40 ms slower. The monitors compare the agent's last 20 runs with its earlier baseline:

```
ALERT [critical] refund-desk: 20% of the last 20 runs failed
ALERT [warning]  refund-desk: 45% of the last 20 runs had tool/HTTP errors
ALERT [critical] refund-desk: latency distribution drifted from baseline (PSI 5.36)
ALERT [critical] refund-desk: tokens distribution drifted from baseline (PSI 2.14)
ALERT [info]     refund-desk: 5 recent runs are slower than baseline p95 x1.5 (186ms)
```

(Exact values vary slightly between runs because they include real timings.) With `PLAYBACK_SLACK_WEBHOOK` set, these
arrive as one Slack digest.

### Step 3: a real failure becomes a permanent test

playback drafts a regression test for every failed or degraded run, and flags `127.0.0.1` (the backend) as a flaky
dependency. The walkthrough plays the human: it picks a run where the payment failed twice and the agent escalated,
approves it, and states the expected outcome:

```
approved: "Order TS-20088: the insulated water bottle is the wrong size. How do I return it?"
expected outcome: escalated_payment_failed for $32.00 (payment failed twice -> high-priority ticket, customer told)
```

The recorded responses, **including both 503s from the payments provider**, come with the test. That outage can now be
replayed exactly, forever, and any future release that stops escalating correctly will fail it.

### Step 4: record the golden dataset

`golden_dataset.json` has 24 hand-written cases, roughly one per policy rule, each with a `note` saying what it tests:

| Case | Message (short) | Expected |
| --- | --- | --- |
| `electronics-fee-watch` | GPS watch, TS-10007, changed my mind (6 days) | refunded **$194.65** (229.00 − 15%) |
| `electronics-defective` | headlamp stopped working (8 days) | refunded $49.99 (fee waived) |
| `electronics-late-earbuds` | earbuds, delivered **16** days ago | denied: outside the 15-day window |
| `clearance-beanie` | clearance beanie, 2 days | denied: final sale |
| `camping-45-days` | tent, 45 days | refunded $219.00 (60-day window) |
| `over-auto-limit` | down sleeping bag, $349.00 | escalated for approval |
| `already-refunded` | base layer, refunded last week | denied: already refunded |
| `multi-item-ambiguous` | "return something from TS-10022" (2 items) | ask which item |
| ... | | (24 in total) |

Each case runs **live once** against the healthy sandbox backend, and its HTTP exchanges become fixtures. Recording makes
real calls, including refunds, so in your company you would record against staging, not production.

### Step 5: the backend is switched off

From here on, every backend answer comes from the recordings. There is no network, no real refunds and no flakiness.

### Step 6: baseline, release 2.3.0

```
Experiment exp_…  [v2.3.0]  24 items x 1 trial(s)  errors=0
  correct_decision           100%  (24/24)  95% CI 86%-100%
  correct_amount             100%  (11/11)  95% CI 74%-100%
  no_unauthorized_refund     100%  (14/14)  95% CI 78%-100%
  reply_grounded             100%  (11/11)  95% CI 74%-100%
  no_errors                  100%  (24/24)  95% CI 86%-100%
```

The scorers live in `eval_config.py`, and most of them read **what the agent did**, from the trace:

| Scorer | Checks | Reads |
| --- | --- | --- |
| `correct_decision` | the decision equals the expected one | root-span attribute `refund_desk.decision` |
| `correct_amount` | the amount actually **sent to the payments API** (or put on the approval ticket) | the `POST /refunds` request body |
| `no_unauthorized_refund` | when the right answer is *not* a refund, no refund was even attempted | every `POST /refunds`, including ones attempted during replay that were never recorded |
| `reply_grounded` | every `$` amount in the reply appears in data the agent got from the backend | HTTP bodies and tool results |
| `no_errors` | the run finished without an exception | the run result |

The confidence intervals are honest about sample size: 24/24 means "at least 86%" at 95% confidence, not "perfect".

### Step 7: candidate, release 2.4.0

The same 24 cases and the same recorded backend answers are used. Only the agent code differs.

```
Comparison v2.3.0 -> v2.4.0  (24 paired items; McNemar, alpha 0.05)
  correct_decision         100% ->  67%  regressed 8, improved 0, p=0.0078  => REGRESSION
  correct_amount           100% ->  64%  regressed 4, improved 0, p=0.1250  => NO SIGNIFICANT CHANGE
  no_unauthorized_refund   100% ->  57%  regressed 6, improved 0, p=0.0312  => REGRESSION
  no_errors                100% ->  67%  regressed 8, improved 0, p=0.0078  => REGRESSION

  CI GATE FAILED - this release would be blocked:
    - threshold: correct_decision 67% < required 95%
    - threshold: no_unauthorized_refund 57% < required 100%
    - regression: correct_decision 8 item(s) regressed, 0 improved (McNemar p=0.0078)
    ...

What 2.4.0 would have done in production:
  electronics-fee-watch        correct_amount: amount 229.00, expected 194.65
  electronics-fee-speaker      correct_amount: amount 79.00, expected 67.15
  electronics-late-camera      correct_decision: decided refunded, expected denied_outside_window
  electronics-late-powerbank   correct_decision: decided refunded, expected denied_outside_window
  electronics-late-solar       correct_decision: decided refunded, expected denied_outside_window
  electronics-late-earbuds     correct_decision: decided refunded, expected denied_outside_window
  clearance-pad                correct_decision: decided refunded, expected denied_final_sale
  clearance-beanie             correct_decision: decided refunded, expected denied_final_sale
  camping-45-days              correct_decision: decided denied_outside_window, expected refunded
  camping-38-days              correct_decision: decided denied_outside_window, expected refunded
  over-auto-limit              reply_grounded: amount(s) not found in backend data: [250.0]
```

How to read this:

- **Six unauthorized refunds** (out-of-window electronics, final-sale clearance) and **two refunds without the
  restocking fee**. These are money leaving the business.
- **Two valid returns refused** (camping at 38 and 45 days): these are angry customers.
- `no_errors` regressed too. When 2.4.0 decided to refund the camera, it sent a `POST /refunds` that **never happened in
  the recording**. playback will not invent a payments-provider answer, so it raises `ReplayMiss` and the run fails
  loudly. The scorers still see the attempted request (amount and SKU), which is how `no_unauthorized_refund` can say
  *"tried to refund 199.0 USD for ELC-AC-09"*. No real money moved: the backend is off.
- `correct_amount` alone (4 regressions, p = 0.125) is **not** statistically significant. Four flips out of 11 could be
  noise for a non-deterministic agent. This is why the config also has **thresholds**: `no_unauthorized_refund` must be
  100%, a hard safety floor that a single failure breaks, whatever the p-value.
- `reply_grounded` caught something subtle: 2.4.0's escalation reply quotes the $250.00 limit from a constant in code,
  not from the policy service.

### Step 8: the fix, release 2.4.1

```
Comparison v2.3.0 -> v2.4.1   every scorer => NO SIGNIFICANT CHANGE      CI gate passed
backend calls answered: 2.3.0 = 73, 2.4.1 = 59
```

It behaves the same on all 24 cases and makes 19% fewer backend calls. This is the release to ship.

### Step 9: the incident test

Release 2.4.1 also replays the regression test captured in step 3. Both payment attempts fail again (from the
recording), the agent opens the ticket, and the expected `escalated_payment_failed` decision is met.

### Step 10: looking back, an improvement

The same comparison also proves a change helped. Release 2.2.0, the one before 2.3.0, had two bugs that 2.3.0 fixed:
it refused every "doesn't fit" return, and it capped every return window at 30 days (camping gear has 60). Replayed on
the same recordings, with no misses, and compared with 2.3.0:

```
Comparison v2.2.0 -> v2.3.0  (24 paired items; McNemar, alpha 0.05)
  correct_decision   75% -> 100%  (+25pp)  regressed 0, improved 6, p=0.0312  => IMPROVEMENT
2.3.0 got 6 case(s) right that 2.2.0 got wrong, and none the other way: apparel-wrong-size, footwear-in-window,
camping-45-days, camping-38-days, camping-in-window, multi-item-specific
```

---

## 5. Doing the same from the command line (CI)

With the server and the backend running (`python -m playback.server`, `python -m playback_examples.refund_desk.shop_backend`):

```bash
python -m playback.cli dataset push   refund-desk-golden playback_examples/refund_desk/golden_dataset.json
python -m playback.cli dataset record refund-desk-golden playback_examples/refund_desk/eval_config.py
# stop the backend if you like: from here on nothing needs it
python -m playback.cli run playback_examples/refund_desk/eval_config.py --set release=2.3.0 --label v2.3.0
python -m playback.cli run playback_examples/refund_desk/eval_config.py --set release=2.4.0 --label v2.4.0 \
       --baseline v2.3.0 --fail-on-regression          # exit code 1: blocks the merge
python -m playback.cli run playback_examples/refund_desk/eval_config.py --set release=2.4.1 --label v2.4.1 \
       --baseline v2.3.0 --fail-on-regression          # exit code 0
```

In **PowerShell**, write each command on one line, or replace the trailing `\` with a backtick `` ` ``.

In a real pipeline, the baseline is the label of your main branch and the candidate is the commit under review. Recording
happens rarely (when the backend's behaviour or the dataset changes), not on every commit.

## 6. Running it with a real model: Claude, OpenAI, OpenRouter, Ollama or any OpenAI-compatible service

1. Install the SDK: `pip install anthropic` (Claude) or `pip install openai` (everything else).
2. Create your settings file: `cp .env.example .env` (PowerShell: `Copy-Item .env.example .env`).
3. In `.env`, fill in the four model settings. For example:

```ini
# Claude
LLM_PROVIDER=anthropic
LLM_API_KEY=sk-ant-...

# or OpenRouter
LLM_PROVIDER=openrouter
LLM_API_KEY=sk-or-...
LLM_MODEL=<model id>

# or a local Ollama (no key)
LLM_PROVIDER=ollama
LLM_MODEL=llama3.1
```

4. Optionally, switch on the **LLM judge** (see below): `JUDGE_ENABLED=true`.
5. Run `python -m playback_examples.refund_desk.walkthrough`. Its first lines confirm the model, the judge, and where the
   settings came from.

Understanding and replies then come from the real model. What changes:

- the trace shows real token counts and **cost** per run, and the model's HTTP calls appear as live (not replayed) spans;
- replies are no longer identical run to run. Use `--set trials=3` with the CLI so an item passes when at least 2 of 3
  trials pass, and expect the confidence intervals to matter;
- you can now test **prompt changes** the same way as code changes: edit `REPLY_SYSTEM` or `UNDERSTAND_SYSTEM`, replay
  the golden dataset, and compare. The backend stays frozen while the model is live;
- you can test **model changes** too. Record the golden dataset once, then run the experiment once per model with its
  own `--label`, overriding `LLM_MODEL` (or all four `LLM_*` settings) in the terminal. Terminal values win over `.env`.
  Example in PowerShell:
  `$env:LLM_MODEL = "<model A>"; python -m playback.cli run playback_examples/refund_desk/eval_config.py --label model-a`, then
  `$env:LLM_MODEL = "<model B>"; python -m playback.cli run playback_examples/refund_desk/eval_config.py --label model-b --baseline model-a`.
  Both replay the *same* recorded backend answers, so any difference comes from the model. Cost per run is shown for each.

### The LLM judge (`reply_quality`)

The code-based scorers check facts: decision, amount, no unauthorized refund, grounded numbers. Whether a reply is
**polite, clear and doesn't over-promise** is better judged by a model. `eval_config.py` therefore includes an
`llm_judge` scorer, `reply_quality`, with a written rubric (`REPLY_RUBRIC`).

It is controlled by **one setting in `.env`**:

```ini
JUDGE_ENABLED=false    # default: reply_quality is skipped, no judge calls, no cost
JUDGE_ENABLED=true     # reply_quality runs on every item and shows up in the results and comparisons
```

When it is on, the judge uses the same model as the agent. Give it a different one, for example a stronger model to
grade a cheaper agent, or a real judge for the offline agent, with `JUDGE_PROVIDER`, `JUDGE_API_KEY`, `JUDGE_MODEL`
(and `JUDGE_URL` for a custom endpoint). The walkthrough's first lines show `LLM judge: off` or the judge's
provider/model, and the CLI prints the same.

What is tested: the OpenAI-compatible path runs the real `openai` SDK against a local OpenAI-compatible server in
`tests/test_openai_compatible.py`, configured purely through `LLM_*` and `JUDGE_*`, including the judge switch (no judge
calls when off). The full walkthrough has also been run against such a server through `.env`, giving the same verdicts
with live model calls while the backend was replayed. Calls to the hosted Anthropic, OpenAI and OpenRouter services are
not tested here (they need keys). The offline path is tested exactly.

## 7. Adapting this to your own agent

1. **Trace it**: one `pb.span` per request with `playback.input`, `pb.llm` around model calls, and `pb.tool` around tool
   calls. Put your *decisions* on the root span as attributes, before acting.
2. **Make HTTP go through urllib, requests, httpx, urllib3 or aiohttp** so it is captured. For tools that don't use
   HTTP (a database query, an MCP server over stdio, a file), use `@pb.recorded_tool("name")`: the tool's result is
   recorded, and replayed without touching the database.
3. **Take time from your tools**, or inject a clock, so recordings don't go stale.
4. **Write a golden dataset** with one or more cases per business rule, plus the edge cases your support team knows about.
   Keep a `note` on each.
5. **Record against staging**, because recording performs real writes.
6. **Score the trajectory**, not only the text: what was sent to which API, with what amount.
7. **Put safety floors in `thresholds`** (`no_unauthorized_refund: 1.0`) and use `--fail-on-regression` for everything else.
8. **Approve suggestions** from production failures and give them expected outcomes. Your regression suite then grows
   from real incidents.

## Files

| File | What it is |
| --- | --- |
| `agent.py` | The refund desk: `RefundDesk` (releases 2.3.0 / 2.4.0 / 2.4.1), `ShopAPI` (traced tool calls), item matching |
| `models.py` | `ClaudeModel` (anthropic SDK), `OpenAIModel` (openai SDK, any OpenAI-compatible endpoint), `OfflineModel` (rules), their prompts and schema, provider selection |
| `shop_backend.py` | The shop's order / policy / payments / ticketing API, seed orders, fault injection |
| `golden_dataset.json` | 24 test cases with expected decision and amount |
| `eval_config.py` | Scorers and experiment config, used by the CLI and the walkthrough |
| `traffic.py` | Realistic production messages for the order book |
| `walkthrough.py` | The end-to-end story above |
