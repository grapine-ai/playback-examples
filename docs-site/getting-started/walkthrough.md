---
title: Refund-desk walkthrough
---

# Refund-desk walkthrough

This walkthrough follows the refund-desk example for Trailhead Supply Co. from a recorded golden dataset to a failed release gate and its fix.

## What you will see

This walkthrough runs the refund-desk example end to end, from a live sandbox recording to a failed release gate and its fix. You will see a golden dataset of return requests recorded once, then replayed without the shop backend. You will see release 2.4.0 fail the gate on regressions and release 2.4.1 pass with the same cases.

Everything is synthetic: Trailhead Supply Co. is a made-up shop, the backend is a local fake service on loopback, and every order and customer message is made up. The offline run needs no account, no API key and no network, and cannot reach a real system.

## Before you start

- Python 3.10 or newer.
- Install the example package: `pip install playback-examples` (it also installs `playback`).
- The offline commands below use the deterministic offline model, so they need no API key and no network.

## Run it offline

The transcript below is run and checked in CI. Commands are shown for a POSIX shell and run in a fresh temporary directory; following along by hand in a clone works the same way.

```transcript name=refund-offline
$ python -m playback_examples.refund_desk.walkthrough --offline-check
playback server listening on http://127.0.0.1:{{re:[0-9]+}}  (data: {{re:.*}}, auth OFF)
Model: offline/offline-rules  (configure a real model in .env: copy .env.example to .env)
LLM judge: off  (set JUDGE_ENABLED=true in .env to grade replies with a model)
Shop backend: http://127.0.0.1:{{re:[0-9]+}} (today = {{re:[0-9]{4}-[0-9]{2}-[0-9]{2}}})   playback: http://127.0.0.1:{{re:[0-9]+}}
...
[4] Record the golden dataset against a healthy sandbox backend
...
    dataset refund-desk-golden v1: 24 cases
    24/24 cases now carry recorded fixtures (the sandbox issued {{re:[0-9]+}} refunds in total so far)
...
[6] Baseline: replay release 2.3.0
...
Experiment {{re:exp_[0-9a-f]+}}  [v2.3.0]  24 items x 1 trial(s)  errors=0  mean latency {{re:[0-9]+ms}}  cost {{re:\$[0-9.]+}}
  correct_decision           100%  (24/24)  95% CI {{re:[0-9]+%-[0-9]+%}}
...
[7] Candidate: release 2.4.0 (skips the policy service to cut latency)
...
Experiment {{re:exp_[0-9a-f]+}}  [v2.4.0]  24 items x 1 trial(s)  errors={{re:[0-9]+}}  mean latency {{re:[0-9]+ms}}  cost {{re:\$[0-9.]+}}
...
  correct_decision           100% -> {{re:.*}}  regressed 8, improved 0, p=0.0078  => REGRESSION
...
[8] Fix: release 2.4.1 (per-category policy cache)
...
Experiment {{re:exp_[0-9a-f]+}}  [v2.4.1]  24 items x 1 trial(s)  errors=0  mean latency {{re:[0-9]+ms}}  cost {{re:\$[0-9.]+}}
  correct_decision           100%  (24/24)  95% CI {{re:[0-9]+%-[0-9]+%}}
...
hero numbers OK
```

## Read the output

The important numbers in the transcript are explained here in plain words:

| Number in the output | What it means |
| --- | --- |
| `24` golden cases | The example records 24 hand-written return requests once against the sandbox backend, and each becomes one dataset case with its recorded backend responses. |
| `regressed 8` | Replaying the 24 cases, release 2.4.0 made a different decision from the 2.3.0 baseline on 8 cases, and every one of those differences was a regression. |
| `p = 0.0078` | The paired McNemar test compares the two releases case by case; a p-value this small means the regression is unlikely to be chance. |
| `24/24` for 2.4.1 | Release 2.4.1 gets every one of the 24 cases right, matching the baseline. |

## Check the gate

The same recorded dataset also drives the command line experiments. The second command replays release 2.4.0 against the 2.3.0 baseline and asks the CLI to fail on regression, so the transcript ends with a failing exit code.

```transcript name=refund-gate timeout=180 service="playback-server --memory --port 4397" wait_port=4397
$ python - <<'EOF'
import json
import os
from pathlib import Path
from types import SimpleNamespace

import playback as pb
from playback.evals import ServerClient, record_dataset

from playback_examples.refund_desk import eval_config
from playback_examples.refund_desk.shop_backend import start_backend

shop = start_backend(port=4390)
try:
    os.environ["TRAILHEAD_URL"] = "http://127.0.0.1:4390"
    pb.init("http://127.0.0.1:4397", service_name="refund-desk", flush_interval=0.2)
    client = ServerClient("http://127.0.0.1:4397")
    golden = json.loads(
        Path(eval_config.__file__).with_name("golden_dataset.json").read_text(encoding="utf-8")
    )
    client.put_dataset(eval_config.GOLDEN_DATASET, golden)
    cfg = eval_config.config(SimpleNamespace(label="record", args={"release": "2.3.0"}))
    recorded = record_dataset(cfg, client=client)
    count = sum(1 for item in recorded["items"] if item.get("traceId"))
    pb.flush()
    print(f"{count} cases recorded")
finally:
    pb.shutdown()
    shop.close()
EOF
24 cases recorded
$ TRAILHEAD_URL=http://127.0.0.1:4390 playback-eval --server http://127.0.0.1:4397 run "$(python -c 'import playback_examples.refund_desk.eval_config as m; print(m.__file__)')" --set release=2.3.0 --label refund-2.3.0
LLM judge reply_quality: off (set JUDGE_ENABLED=true in .env to use it)
Running "refund-desk" [refund-2.3.0] on dataset "refund-desk-golden" (replay)...
...
Experiment {{re:exp_[0-9a-f]+}}  [refund-2.3.0]  24 items x 1 trial(s)  errors=0  mean latency {{re:[0-9]+ms}}  cost {{re:\$[0-9.]+}}
  correct_decision           100%  (24/24)  95% CI {{re:[0-9]+%-[0-9]+%}}
...
Gate passed.
$ TRAILHEAD_URL=http://127.0.0.1:4390 playback-eval --server http://127.0.0.1:4397 run "$(python -c 'import playback_examples.refund_desk.eval_config as m; print(m.__file__)')" --set release=2.4.0 --label refund-2.4.0 --baseline refund-2.3.0 --fail-on-regression
LLM judge reply_quality: off (set JUDGE_ENABLED=true in .env to use it)
Running "refund-desk" [refund-2.4.0] on dataset "refund-desk-golden" (replay)...
...
GATE FAILED:
...
Experiment {{re:exp_[0-9a-f]+}}  [refund-2.4.0]  24 items x 1 trial(s)  errors=8  mean latency {{re:[0-9]+ms}}  cost {{re:\$[0-9.]+}}
...
  correct_decision           100% -> {{re:.*}}  regressed 8, improved 0, p=0.0078  => REGRESSION
...
exit 1
```

## Run it against the cloud

To send the same walkthrough to a hosted Playback app instead of a local temporary server, pass the app URL and a demo project key:

```text
$ python -m playback_examples.refund_desk.walkthrough --server https://app.getplayback.dev --key $PLAYBACK_API_KEY
```

This needs a hosted account and a demo key, so it is not run in CI. It runs the same example and checks the same hero numbers as the offline run.

## Try changing something

Open `playback_examples/refund_desk/models.py` and reword the `refunded` customer reply in `_template_reply` (for example, change the sentence about how long a refund takes). Rerun the offline command. The decisions, amounts, refund ids and scorer results are unchanged because reply wording does not decide the outcome, so the offline check still prints `hero numbers OK`; only the reply text in traces and output differs.

## Next steps

- [How Playback works](../concepts/overview.md)
- [Gates and CI](../concepts/gates.md)
- [Experiments and statistics](../concepts/experiments.md)
- [Gate a pull request in CI](../guides/ci-gating.md)
- [Instrument your agent](../guides/instrument-your-agent.md)
- [playback-eval reference](../reference/cli/playback-eval.md)
