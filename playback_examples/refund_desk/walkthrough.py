"""End-to-end walkthrough: ship a change to a production refund agent safely.

    python -m playback_examples.refund_desk.walkthrough            # ~30 s, offline, no API key needed
    python -m playback_examples.refund_desk.walkthrough --offline-check     # offline, in memory; prints: hero numbers OK
    python -m playback_examples.refund_desk.walkthrough --serve    # then keep the dashboard up at http://127.0.0.1:4318
    python -m playback_examples.refund_desk.walkthrough --server http://localhost:3000 --key pb_prod_...   # into a playback app
                                                          # project (its data is kept; nothing is deleted)

The story (see playback_examples/refund_desk/README.md for the long version):

  1. Production: the refund desk (release 2.3.0) handles 80 customer messages. Every run is traced.
  2. Incident: the payments provider starts timing out and the order DB gets flaky. Monitors raise alerts.
  3. One failed run becomes a permanent regression test (approve the drafted suggestion, set its expected outcome).
  4. The golden dataset (24 hand-written cases) is recorded once against a healthy sandbox backend.
  5. The backend is switched OFF. Everything after this runs against the recordings.
  6. Release 2.3.0 is replayed as the baseline.
  7. Release 2.4.0 ("skip the policy service to cut latency") is replayed: the CI gate FAILS. The experiment shows it
     would have refunded out-of-window electronics and final-sale items, and refused valid camping returns.
  8. Release 2.4.1 (policy cache) is replayed: no regression, gate PASSES, fewer backend calls.
  9. 2.4.1 also passes the regression test captured from the incident.
 10. Looking back: release 2.2.0 (two known bugs) is replayed and 2.3.0 is compared with it: a significant IMPROVEMENT.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import time
from types import SimpleNamespace

import playback as pb
from playback.compare import compare_experiments
from playback.evals import ServerClient, ServerError, evaluate_gates, record_dataset, run_experiment
from playback.evals.gates import print_comparison, print_summary
from playback.providers import ProviderConfigError, judge_enabled, resolve_judge
from playback.server import start_server

from . import eval_config
from .agent import RefundDesk
from .models import default_model
from .shop_backend import start_backend
from .traffic import production_messages

HERE = os.path.dirname(os.path.abspath(__file__))
BOLD, DIM, RED, GREEN, RESET = "\x1b[1m", "\x1b[2m", "\x1b[31m", "\x1b[32m", "\x1b[0m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    BOLD = DIM = RED = GREEN = RESET = ""


def step(n: int, title: str, why: str) -> None:
    """Print one numbered walkthrough section heading with its explanation.

    Args:
        n: Step number.
        title: Short step title.
        why: One-line explanation of what the step shows.
    """
    print(f"\n{BOLD}[{n}] {title}{RESET}\n{DIM}    {why}{RESET}")


def experiment(release: str, client: ServerClient, dataset: str = eval_config.GOLDEN_DATASET) -> dict:
    """Run one release as an experiment on the recorded dataset.

    Args:
        release: Release label selecting the agent behaviour.
        client: Server client used to run the experiment.
        dataset: Dataset name to evaluate against.

    Returns:
        The experiment result including its summary and backend call count.
    """
    cfg = eval_config.config(SimpleNamespace(label=f"v{release}", args={"release": release, "dataset": dataset}))
    res = run_experiment(cfg, client=client, label=f"v{release}", args={"release": release})
    print_summary(res["id"], res["summary"], f"v{release}")
    res["backend_calls"] = sum((t["replay"] or {}).get("hits", 0) for i in res["items"] for t in i["trials"])
    return res


class _RemoteServer:
    """Stands in for the in-process server when --server points at a running playback server or app."""

    def __init__(self, url: str, key: str | None):
        self.url = url.rstrip("/")
        self.client = ServerClient(self.url, key)

    def check_monitors(self) -> list[dict]:
        return self.client.post("/api/monitors/check")["new"]

    def close(self) -> None:
        pass


GATE_MINIMUMS = {"correct_decision": 0.95, "correct_amount": 0.95, "no_unauthorized_refund": 1.0}
OFFLINE_SETTINGS = (
    "LLM_PROVIDER", "LLM_URL", "LLM_API_KEY", "LLM_MODEL",
    "JUDGE_ENABLED", "JUDGE_PROVIDER", "JUDGE_URL", "JUDGE_API_KEY", "JUDGE_MODEL",
)
HERO_CASES = 24
HERO_REGRESSIONS = 8
HERO_P = 0.0078125


@contextlib.contextmanager
def _offline_settings():
    """Force the deterministic offline model with the judge off, restoring the user's settings afterwards."""
    saved = {k: os.environ.pop(k, None) for k in OFFLINE_SETTINGS}
    os.environ["LLM_PROVIDER"] = "offline"
    try:
        yield
    finally:
        for k in OFFLINE_SETTINGS:
            os.environ.pop(k, None)
            if saved[k] is not None:
                os.environ[k] = saved[k]


def _hero_240_problems(base: dict, cand_cmp: dict, fails_240: list[str]) -> list[str]:
    problems: list[str] = []
    items = (base.get("summary") or {}).get("items")
    if items != HERO_CASES:
        problems.append(f"2.4.0 baseline: expected {HERO_CASES} cases, got {items}")
    decision = ((cand_cmp or {}).get("scorers") or {}).get("correct_decision") or {}
    regressions = decision.get("regressions")
    if regressions != HERO_REGRESSIONS:
        problems.append(f"2.4.0: expected {HERO_REGRESSIONS} correct_decision regressions, got {regressions}")
    p = decision.get("p")
    if not isinstance(p, (int, float)) or abs(p - HERO_P) > 1e-9 or f"{p:.4f}" != "0.0078":
        problems.append(f"2.4.0: expected correct_decision p = 0.0078125 (formats as 0.0078), got {p}")
    if not fails_240:
        problems.append("2.4.0: expected the CI gate to fail, but it passed")
    return problems


def _hero_241_problems(fixed: dict, fails_241: list[str]) -> list[str]:
    problems: list[str] = []
    summary = fixed.get("summary") or {}
    if summary.get("items") != HERO_CASES:
        problems.append(f"2.4.1: expected {HERO_CASES} cases, got {summary.get('items')}")
    if summary.get("errors") != 0:
        problems.append(f"2.4.1: expected 0 errors, got {summary.get('errors')}")
    decision = (summary.get("scorers") or {}).get("correct_decision") or {}
    if decision.get("n") != HERO_CASES or decision.get("passes") != HERO_CASES:
        problems.append(
            f"2.4.1: expected {HERO_CASES}/{HERO_CASES} correct_decision, "
            f"got {decision.get('passes')}/{decision.get('n')}"
        )
    if fails_241:
        problems.append(f"2.4.1: expected the CI gate to pass, but it failed: {'; '.join(fails_241)}")
    return problems


def gate(res: dict, baseline: dict | None, client: ServerClient | None = None) -> tuple[dict | None, list[str]]:
    """Evaluate the CI gate for one experiment and print its outcome.

    Args:
        res: The candidate experiment result.
        baseline: Optional baseline experiment result to compare against.
        client: Optional server client used to record the gate decision.

    Returns:
        The paired comparison (or None) and the list of gate failure messages.
    """
    cmp_ = compare_experiments(baseline, res) if baseline else None
    if cmp_:
        print_comparison(cmp_)
    fails = evaluate_gates(res["summary"], cmp_, minimums=GATE_MINIMUMS, fail_on_regression=True)
    if client is not None:  # record the CI-style decision on the server (best effort; older servers ignore it)
        try:
            client.post(f"/api/experiments/{res['id']}/gate", {"baseline": baseline["id"] if baseline else None,
                                                               "passed": not fails, "fails": fails,
                                                               "failOnRegression": True, "minimums": GATE_MINIMUMS})
        except Exception:
            pass
    if fails:
        print(f"\n  {RED}CI GATE FAILED{RESET} - this release would be blocked:")
        for f in fails:
            print(f"    - {f}")
    else:
        print(f"\n  {GREEN}CI gate passed{RESET}")
    return cmp_, fails


def _run_walkthrough(a: argparse.Namespace, *, data_dir: str | None, env_file: str | None) -> int:
    from playback.server.app import PortInUseError
    if a.server:
        server = _RemoteServer(a.server, a.key)
    else:
        if data_dir is not None and not a.keep and os.path.exists(os.path.join(data_dir, "db.json")):
            shutil.rmtree(data_dir, ignore_errors=True)
            print(f"{DIM}(starting with an empty store in {data_dir}; pass --keep to keep earlier runs){RESET}")
        try:
            server = start_server(port=a.port, data_dir=data_dir, monitor_interval=0)
        except PortInUseError as e:
            print(f"error: {e}\n       Stop the other playback server, or run with --port <n>.", file=sys.stderr)
            return 1
    try:
        shop = start_backend(port=a.shop_port)
    except PortInUseError as e:
        server.close()
        print(f"error: {e}\n       Stop the other shop backend, or run with --shop-port <n>.", file=sys.stderr)
        return 1
    os.environ["TRAILHEAD_URL"] = shop.url
    pb.init(server.url, api_key=a.key, service_name="refund-desk", flush_interval=0.2)
    client = ServerClient(server.url, a.key)
    try:
        model = default_model()
        judge = resolve_judge() if judge_enabled() else None
    except ProviderConfigError as e:
        server.close()
        shop.close()
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Model: {model.provider}/{model.name}"
          + (f"  {DIM}(configure a real model in .env: copy .env.example to .env){RESET}" if model.provider == "offline"
             else f"  {DIM}(settings from {env_file or 'environment'}){RESET}"))
    print(f"LLM judge: {judge.name}/{judge.model}  {DIM}(grades replies as scorer reply_quality){RESET}" if judge
          else f"LLM judge: off  {DIM}(set JUDGE_ENABLED=true in .env to grade replies with a model){RESET}")
    print(f"Shop backend: {shop.url} (today = {shop.backend.as_of})   playback: {server.url}")

    try:
        # ------------------------------------------------------------------------------------------------ 1
        step(1, "Production: release 2.3.0 answers 80 customer messages",
             "Each message becomes one trace: model calls, tool calls, and every HTTP request with its response.")
        desk = RefundDesk(release="2.3.0", model=model)
        decisions: dict[str, int] = {}
        for m in production_messages(80, seed=11, orders=slice(0, 60)):
            r = desk.handle(m["message"], customer_id=m["customer_id"], session=m["session"])
            decisions[r.decision] = decisions.get(r.decision, 0) + 1
        print("    decisions: " + ", ".join(f"{k} {v}" for k, v in sorted(decisions.items(), key=lambda kv: -kv[1])))
        print(f"    refunds actually issued by the backend: {shop.backend.refunds_issued_since_start()}")

        # ------------------------------------------------------------------------------------------------ 2
        step(2, "Incident: payments provider times out, order DB flaky, everything slower (30 messages)",
             "Nothing in the code changed. Monitors compare the last 20 runs with the earlier baseline.")
        shop.backend.faults.payments_fail_rate = 0.7
        shop.backend.faults.orders_error_rate = 0.2
        shop.backend.faults.slow_ms = 40
        failed = 0
        for m in production_messages(30, seed=12, orders=slice(60, 100)):
            try:
                desk.handle(m["message"], customer_id=m["customer_id"], session=m["session"])
            except Exception:
                failed += 1  # the order DB was down: the run is recorded as an error trace
        shop.backend.faults.payments_fail_rate = shop.backend.faults.orders_error_rate = 0.0
        shop.backend.faults.slow_ms = 0
        pb.flush()
        print(f"    {failed} run(s) failed outright")
        for al in server.check_monitors():
            print(f"    ALERT [{al['severity']}] {al['message']}")

        # ------------------------------------------------------------------------------------------------ 3
        step(3, "Turn a real failure into a permanent test",
             "playback drafted a regression test per failed run. A human approves one and states the right outcome.")
        sugs = [s for s in client.get("/api/suggestions")["suggestions"] if s["type"] == "regression-test"]
        chosen = None
        for s in sugs:
            spans = client.get(f"/api/traces/{s['traceId']}")["spans"]
            root = next(sp for sp in spans if not sp.get("parentSpanId"))
            if root["attributes"].get("refund_desk.decision") == "escalated_payment_failed":
                chosen = (s, root)
                break
        print(f"    {len(sugs)} drafted regression tests; flaky dependencies flagged: "
              + ", ".join(s["title"] for s in client.get("/api/suggestions")["suggestions"] if s["type"] == "flaky-dependency"))
        if chosen:
            s, root = chosen
            approved = client.post(f"/api/suggestions/{s['id']}/approve")
            amount = root["attributes"].get("refund_desk.amount_usd")
            client.upsert_items("regressions", [{"id": approved["itemId"], "note": "payments outage during incident",
                                                 "expected": {"decision": "escalated_payment_failed", "refund_amount_usd": amount}}])
            print(f"    approved: \"{root['attributes']['playback.input']}\"")
            print(f"    expected outcome: escalated_payment_failed for ${amount:.2f} "
                  "(payment failed twice -> high-priority ticket, customer told)")
            print("    its recorded responses include both 503s, so this outage now replays the same way forever")

        # ------------------------------------------------------------------------------------------------ 4
        step(4, "Record the golden dataset against a healthy sandbox backend",
             "24 hand-written cases, one per policy rule. Each runs LIVE once; its HTTP exchanges become fixtures.")
        with open(os.path.join(HERE, "golden_dataset.json"), encoding="utf-8") as f:
            golden = json.load(f)
        v = client.put_dataset(eval_config.GOLDEN_DATASET, golden)
        print(f"    dataset {eval_config.GOLDEN_DATASET} v{v['version']}: {len(v['items'])} cases")
        cfg = eval_config.config(SimpleNamespace(label="record", args={"release": "2.3.0"}))
        rec = record_dataset(cfg, client=client)
        print(f"    {sum(1 for i in rec['items'] if i.get('traceId'))}/{len(rec['items'])} cases now carry recorded fixtures "
              f"(the sandbox issued {shop.backend.refunds_issued_since_start()} refunds in total so far)")

        # ------------------------------------------------------------------------------------------------ 5
        step(5, "Switch the shop backend OFF", "From here on, every backend answer comes from the recordings.")
        shop.close()
        print("    backend stopped: no network, no real refunds, no flakiness")

        # ------------------------------------------------------------------------------------------------ 6
        step(6, "Baseline: replay release 2.3.0", "Should reproduce the recorded behaviour exactly.")
        base = experiment("2.3.0", client)

        # ------------------------------------------------------------------------------------------------ 7
        step(7, "Candidate: release 2.4.0 (skips the policy service to cut latency)",
             "Same 24 cases, same recorded backend answers. Only the agent code differs.")
        cand = experiment("2.4.0", client)
        cmp_cand, fails_cand = gate(cand, base, client)
        print("\n    What 2.4.0 would have done in production:")
        for it in cand["items"]:
            t = it["trials"][0]
            bad = [f"{n}: {s['reason']}" for n, s in t["scores"].items() if not s["pass"] and n != "no_errors" and s.get("reason")]
            if bad:
                print(f"      {it['itemId']:<28} {bad[0]}")

        # ------------------------------------------------------------------------------------------------ 8
        step(8, "Fix: release 2.4.1 (per-category policy cache)", "Keeps the latency win without changing behaviour.")
        fixed = experiment("2.4.1", client)
        cmp_fixed, fails_fixed = gate(fixed, base, client)
        print(f"\n    backend calls answered: 2.3.0 = {base['backend_calls']}, 2.4.1 = {fixed['backend_calls']} "
              f"(the policy service is called once per category instead of once per message)")

        # ------------------------------------------------------------------------------------------------ 9
        if chosen:
            step(9, "2.4.1 against the regression test captured during the incident",
                 "The outage replays: both payment attempts fail, the agent must escalate.")
            reg = experiment("2.4.1", client, dataset="regressions")
            gate(reg, None, client)

        # ------------------------------------------------------------------------------------------------ 10
        step(10, "Looking back: was 2.3.0 an improvement on 2.2.0?",
             "2.2.0 refused 'doesn't fit' returns and capped every window at 30 days. Same 24 cases, same recordings.")
        old = experiment("2.2.0", client)
        cmp_old = compare_experiments(old, base)
        print_comparison(cmp_old)
        better = cmp_old["scorers"]["correct_decision"]["improvedItems"]
        print(f"\n    2.3.0 got {len(better)} case(s) right that 2.2.0 got wrong, and none the other way: "
              f"{', '.join(better)}")

        pb.shutdown()
        if a.offline_check:
            problems = _hero_240_problems(base, cmp_cand, fails_cand) + _hero_241_problems(fixed, fails_fixed)
            if problems:
                print("hero numbers check failed:", file=sys.stderr)
                for problem in problems:
                    print(f"  - {problem}", file=sys.stderr)
                return 1
            print("hero numbers OK")
            return 0
        print(f"\n{BOLD}Done.{RESET} Dashboard: {server.url}  (data in {data_dir})")
        if a.serve:
            print("Serving - Ctrl-C to stop.")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        else:
            print("Browse it with:  python -m playback.server   (or rerun with --serve)")
        return 0
    except ServerError as exc:
        if not a.server:
            raise
        print(f"error: playback server at {server.url}: {exc}", file=sys.stderr)
        return 2
    finally:
        pb.shutdown()
        try:
            shop.close()
        except Exception:
            pass
        server.close()


def main(argv: list[str] | None = None) -> int:
    """Run the walkthrough command line and return the process exit code.

    Args:
        argv: Optional argument vector; defaults to process arguments.

    Returns:
        Zero on success, or a non-zero exit code when the run or check fails.
    """
    env_file = pb.load_env()   # .env: model provider keys/URLs/models, server settings (real env vars win)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serve", action="store_true", help="keep the dashboard running afterwards")
    ap.add_argument("--keep", action="store_true", help="keep data from previous runs (default: start empty)")
    ap.add_argument("--offline-check", action="store_true",
                    help="run offline with ephemeral ports and an in-memory store, then check the hero numbers")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 4318)))
    ap.add_argument("--shop-port", type=int, default=int(os.environ.get("TRAILHEAD_PORT", 4100)))
    ap.add_argument("--server", help="use a running playback server or app at this URL instead of starting one")
    ap.add_argument("--key", help="API key for --server (a project key with scope write)")
    a = ap.parse_args(argv)
    if a.offline_check and (a.server or a.serve):
        ap.error("--offline-check cannot be combined with --server or --serve")
    if a.offline_check:
        a.keep = False
        a.port = 0
        a.shop_port = 0
        a.serve = False
        with _offline_settings():
            return _run_walkthrough(a, data_dir=None, env_file=env_file)
    if a.server:
        return _run_walkthrough(a, data_dir=a.server, env_file=env_file)
    data_dir = os.environ.get("PLAYBACK_DATA_DIR") or os.path.join(os.getcwd(), "playback-demo-data")
    return _run_walkthrough(a, data_dir=data_dir, env_file=env_file)


if __name__ == "__main__":
    sys.exit(main())
