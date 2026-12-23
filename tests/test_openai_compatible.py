"""The OpenAI path, exercised for real through the official `openai` SDK against a local OpenAI-compatible server
(the same situation as vLLM / Ollama / a company gateway). No API key or network needed.

Checks: structured-output request shape and graceful fallback, token usage and cost, that the model endpoint stays
LIVE during replay while the shop backend is replayed, and the OpenAI-backed llm_judge."""
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import openai  # noqa: F401
    HAVE_OPENAI = True
except ImportError:
    HAVE_OPENAI = False

import playback as pb
from playback.evals import ScoreContext, llm_judge
from playback.server import start_server

from playback_examples.refund_desk.agent import RefundDesk
from playback_examples.refund_desk.models import UNDERSTAND_SYSTEM, OfflineModel
from playback_examples.refund_desk.shop_backend import start_backend
from tests.envtools import settings


class FakeOpenAI(BaseHTTPRequestHandler):
    """POST /v1/chat/completions. Answers like a model would, using the offline rules to produce the content."""
    protocol_version = "HTTP/1.1"
    requests: list[dict] = []
    reject_json_schema = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        FakeOpenAI.requests.append(body)
        fmt = (body.get("response_format") or {})
        if fmt.get("type") == "json_schema" and FakeOpenAI.reject_json_schema:
            return self._send(400, {"error": {"message": "response_format json_schema is not supported", "type": "invalid_request_error"}})
        system = next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
        user = body["messages"][-1]["content"]
        if fmt.get("json_schema", {}).get("name") == "judgement":
            content = json.dumps({"score": 0.9, "reason": "follows the policy"})
        elif system.startswith(UNDERSTAND_SYSTEM):
            content = OfflineModel().understand(user).text
        else:
            content = OfflineModel().write_reply(json.loads(user)).text
        self._send(200, {"id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": body["model"],
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": content, "refusal": None}}],
                         "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}})

    def _send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(HAVE_OPENAI, "openai SDK not installed")
class OpenAICompatibleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenAI)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.fake.server_address[1]}/v1"
        # Configured the way a user would in .env: LLM_PROVIDER=<any name>, LLM_URL, LLM_API_KEY, LLM_MODEL.
        cls.llm = {"LLM_PROVIDER": "fakellm", "LLM_URL": cls.base_url, "LLM_API_KEY": "test-key", "LLM_MODEL": "gpt-6.2-sol"}
        cls.srv = start_server(port=0, data_dir=None, quiet=True, monitor_interval=0)
        cls.shop = start_backend(port=0)
        pb.init(cls.srv.url, service_name="openai-test", flush_interval=0.05)

    @classmethod
    def tearDownClass(cls):
        pb.shutdown()
        pb.set_skip_hosts(pb.DEFAULT_SKIP_HOSTS)
        cls.shop.close()
        cls.srv.close()
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        FakeOpenAI.requests.clear()
        FakeOpenAI.reject_json_schema = False

    def model(self, name=None):
        from playback_examples.refund_desk.models import default_model
        with settings(**{**self.llm, **({"LLM_MODEL": name} if name else {})}):
            return default_model()               # exactly what the example does with these .env values

    def test_structured_output_request_and_live_host_registration(self):
        m = self.model()
        out = json.loads(m.understand("My headlamp from order TS-10006 stopped working").text)
        self.assertEqual((out["order_id"], out["reason"]), ("TS-10006", "defective"))
        req = FakeOpenAI.requests[-1]
        self.assertEqual(req["model"], "gpt-6.2-sol")
        self.assertEqual(req["response_format"]["type"], "json_schema")
        self.assertTrue(req["response_format"]["json_schema"]["strict"])
        self.assertEqual(m.provider, "fakellm")
        self.assertIn(f"127.0.0.1:{self.fake.server_address[1]}", pb.live_hosts())

    def test_falls_back_when_endpoint_lacks_json_schema(self):
        FakeOpenAI.reject_json_schema = True
        m = self.model()
        out = json.loads(m.understand("Return the GPS watch from TS-10007, changed my mind").text)
        self.assertEqual(out["order_id"], "TS-10007")
        self.assertEqual([r.get("response_format", {}).get("type") for r in FakeOpenAI.requests], ["json_schema", "json_object"])
        m.understand("Return the GPS watch from TS-10007")  # remembers: no second json_schema attempt
        self.assertEqual(FakeOpenAI.requests[-1]["response_format"]["type"], "json_object")

    def test_agent_traces_cost_and_replays_backend_while_model_stays_live(self):
        desk = RefundDesk("2.3.0", model=self.model("gpt-6.2-sol"), shop=None)
        desk.shop.base = self.shop.url
        msg = "Please refund the insulated gloves from TS-10021, they're too small."
        rec = pb.capture_run("rec", {}, lambda s: desk.handle(msg, environment="test"))
        self.assertIsNone(rec.error, rec.error)
        self.assertEqual(rec.value.decision, "refunded")

        http = [s for s in rec.spans if "http.request.method" in s["attributes"]]
        model_spans = [s for s in http if "/chat/completions" in s["attributes"]["url.full"]]
        shop_spans = [s for s in http if s["attributes"]["url.full"].startswith(self.shop.url)]
        self.assertEqual(len(model_spans), 2)
        self.assertTrue(all(s["attributes"].get("playback.fixture.skipped") == "live_host" for s in model_spans))
        self.assertTrue(all("playback.fixture" in s["attributes"] for s in shop_spans))

        pb.flush()
        import urllib.request
        with urllib.request.urlopen(f"{self.srv.url}/api/traces/{rec.trace_id}") as r:
            summary = json.loads(r.read())["summary"]
        self.assertEqual((summary["inputTokens"], summary["outputTokens"], summary["models"]), (22, 14, ["gpt-6.2-sol"]))
        self.assertAlmostEqual(summary["costUsd"], (22 * 2.0 + 14 * 10.0) / 1e6)

        # Replay: the backend must not be called (no second refund), the model must be called again.
        backend_calls, model_calls = self.shop.backend.calls, len(FakeOpenAI.requests)
        with pb.replaying(pb.Replay(pb.fixtures_from_spans(rec.spans))):
            rep = pb.capture_run("rep", {}, lambda s: desk.handle(msg, environment="test"))
        self.assertIsNone(rep.error, rep.error)
        self.assertEqual((rep.value.decision, rep.value.refund_id), ("refunded", rec.value.refund_id))
        self.assertEqual(self.shop.backend.calls, backend_calls)
        self.assertEqual(len(FakeOpenAI.requests), model_calls + 2)

    def test_judge_with_its_own_settings(self):
        # Offline agent, judge on its own endpoint: JUDGE_ENABLED + JUDGE_PROVIDER/URL/API_KEY/MODEL.
        with settings(JUDGE_ENABLED="true", JUDGE_PROVIDER="judgehost", JUDGE_URL=self.base_url,
                      JUDGE_API_KEY="test-key", JUDGE_MODEL="gpt-6-luna"):
            judge = llm_judge("Is the reply polite and correct?")
        res = judge(ScoreContext(input="q", expected=None, output="Hi, refunded $34.00.", error=None, latency_ms=1))
        self.assertEqual((res["pass"], res["score"]), (True, 0.9))
        req = FakeOpenAI.requests[-1]
        self.assertEqual((req["model"], req["response_format"]["json_schema"]["name"]), ("gpt-6-luna", "judgement"))

    def test_judge_inherits_llm_settings_and_switch_controls_the_experiment(self):
        from playback.evals import ServerClient, contains_expected, run_experiment
        client = ServerClient(self.srv.url)
        items = [{"id": "a", "input": "hello", "expected": "HELLO"}]

        def cfg(judge):
            return {"name": "judge-switch", "items": items, "agent": lambda q, run: q.upper(),
                    "scorers": [contains_expected("correct"), judge]}
        with settings(**self.llm):                                   # JUDGE_ENABLED not set -> off
            off = run_experiment(cfg(llm_judge("Is it uppercase?", name="judged")), client=client, live=True)
        self.assertNotIn("judged", off["summary"]["scorers"])         # left out entirely
        self.assertEqual(FakeOpenAI.requests, [])                     # and no judge call was made

        with settings(**self.llm, JUDGE_ENABLED="true"):              # judge uses the LLM_* model
            on = run_experiment(cfg(llm_judge("Is it uppercase?", name="judged")), client=client, live=True)
        self.assertEqual(on["summary"]["scorers"]["judged"]["rate"], 1.0)
        self.assertEqual(FakeOpenAI.requests[-1]["model"], "gpt-6.2-sol")


class LiveHostTest(unittest.TestCase):
    def test_port_specific_live_host(self):
        from playback.fixtures import is_skipped
        pb.add_live_hosts("http://127.0.0.1:11434/v1")
        try:
            self.assertTrue(is_skipped("127.0.0.1", "127.0.0.1:11434"))
            self.assertFalse(is_skipped("127.0.0.1", "127.0.0.1:4100"))
            self.assertTrue(is_skipped("myres.openai.azure.com"))
        finally:
            pb.set_skip_hosts(pb.DEFAULT_SKIP_HOSTS)


if __name__ == "__main__":
    unittest.main()
