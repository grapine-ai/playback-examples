<p align="center">
  <img src="https://raw.githubusercontent.com/grapine-ai/playback-examples/main/.github/assets/banner.png" alt="Playback playback-examples" width="100%">
</p>

<div align="center">

[![Tests](https://github.com/grapine-ai/playback-examples/actions/workflows/tests.yml/badge.svg)](https://github.com/grapine-ai/playback-examples/actions/workflows/tests.yml) [![Release](https://img.shields.io/github/v/release/grapine-ai/playback-examples)](https://github.com/grapine-ai/playback-examples/releases) [![PyPI](https://img.shields.io/pypi/v/playback-examples)](https://pypi.org/project/playback-examples/) [![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/downloads/) [![License](https://img.shields.io/badge/license-Apache--2.0-green)](https://github.com/grapine-ai/playback-examples/blob/main/LICENSE)

<p><a href="#learn-the-dashboard-guided">Guided tour</a> · <a href="#run-the-story-about-10-seconds">Full story</a> · <a href="https://docs.getplayback.dev">Documentation</a> · <a href="https://github.com/grapine-ai/playback">SDK</a> · <a href="https://github.com/grapine-ai/playback-examples/blob/main/CHANGELOG.md">Changelog</a></p>

</div>

Runnable, end-to-end examples for [Playback](https://github.com/grapine-ai/playback), the self-hosted toolkit for
testing LLM agents by replaying their world (tool and HTTP calls) while the model stays live.

Both examples run **offline with no API key**: the agent uses a deterministic rules model unless you configure a real one.

Documentation: https://docs.getplayback.dev

## Learn the dashboard (guided)

Start the server in one terminal, then the example in a second one:

```bash
pip install playback-examples          # also installs playback
playback-server
```

```bash
python -m playback_examples.refund_desk.guided
```

Open <http://127.0.0.1:4318> and follow the four steps at the top: look at a run, save it as a test, check the risky
release 2.4.0 and check the fix 2.4.1.

## Run the story (about 10 seconds)

```bash
python -m playback_examples.refund_desk.walkthrough --serve
```

`--serve` keeps the dashboard up afterwards at <http://127.0.0.1:4318>, so you can open the production runs and the
incident. Experiment results are printed in the terminal. Without `--serve` the walkthrough prints the story and exits.
It stores its data in `./playback-demo-data` (use `--keep` to keep data from earlier runs).

The refund-desk agent works for an outdoor-gear shop. In the walkthrough it:

1. handles 80 production messages with release 2.3.0;
2. goes through an incident (payments timeouts, a flaky order database) and raises alerts;
3. turns one failed run into a permanent regression test;
4. records a 24-case golden dataset once against a healthy sandbox backend, then **switches the backend off**;
5. replays release 2.4.0, which skips the policy service to cut latency: **8 regressions, McNemar p = 0.0078, the CI
   gate fails**;
6. replays release 2.4.1, which fixes it: 24/24 pass, no regression, the gate passes.

More detail: [playback_examples/refund_desk/README.md](https://github.com/grapine-ai/playback-examples/blob/main/playback_examples/refund_desk/README.md).

## Show it in a hosted Playback app

```bash
python -m playback_examples.refund_desk.walkthrough --server https://your-playback-app --key pb_...
```

## The second example: build your own in minutes

`playback_examples/order_status/` is a small "where is my order?" agent with a dataset and an eval config. Start
there when you want to copy a minimal pattern for your own agent. It has the same guided tour: with `playback-server`
running, start

```bash
python -m playback_examples.order_status.guided
```

and follow the steps: release 1.1.0 tells customers the wrong delivery date, and 1.1.1 fixes it. Its pretend shop
uses port 4101, so both tours can run at once (the refund desk uses 4100).

To ask it a single question instead, also start the pretend shop (`python -m playback_examples.refund_desk.shop_backend`),
then run `python -m playback_examples.order_status.agent "Where is my order TS-10001?"`.

## Clone instead of installing

```bash
git clone https://github.com/grapine-ai/playback-examples
cd playback-examples
pip install -e .
python -m unittest discover -s tests -t .
```

Clone it if you want to edit the agents and rerun the experiments. Copy `.env.example` to `.env` to use a real model
(Claude, OpenAI, OpenRouter, Ollama and others).

## Contributing and security

See [CONTRIBUTING.md](https://github.com/grapine-ai/playback-examples/blob/main/CONTRIBUTING.md). Do not open a public issue for a security problem: email
security@grapine.ai (see [SECURITY.md](https://github.com/grapine-ai/playback-examples/blob/main/SECURITY.md)).

## License

[Apache-2.0](https://github.com/grapine-ai/playback-examples/blob/main/LICENSE). See [NOTICE](https://github.com/grapine-ai/playback-examples/blob/main/NOTICE). Copyright [Grapine Intelligence](https://www.grapine.ai). Contact: oss@grapine.ai
