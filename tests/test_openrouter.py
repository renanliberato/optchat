"""OpenRouter protocol checks with an offline HTTP endpoint."""

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from optchat.cli import execute, parser
from optchat.compactor import OPENROUTER_DEFAULT_MODEL, SYSTEM, OpenRouterConversation, summarizer_factory


class FakeOpenRouter(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.server.requests.append({"path": self.path, "headers": dict(self.headers),
                                     "body": json.loads(self.rfile.read(length))})
        status, payload = self.server.responses.pop(0)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class OpenRouterTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOpenRouter)
        self.server.requests = []
        self.server.responses = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def reply(self, text="user: kept", status=200):
        self.server.responses.append((status, {
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 7, "cost": 0.00001,
                      "prompt_tokens_details": {"cached_tokens": 40}}}))

    def test_request_shape_usage_and_requests_stand_alone(self):
        self.reply("line one")
        self.reply("line two")
        conversation = OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5, effort="low")
        self.assertEqual(conversation.ask([("first", False)]), "line one")
        self.assertEqual(conversation.ask([("second", False)]), "line two")
        first, second = self.server.requests
        self.assertEqual(first["path"], "/api/v1/chat/completions")
        self.assertEqual(first["body"]["model"], OPENROUTER_DEFAULT_MODEL)
        self.assertEqual(first["body"]["messages"], [{"role": "system", "content": SYSTEM},
                                                     {"role": "user", "content": "first"}])
        self.assertEqual(first["body"]["reasoning"], {"effort": "low"})
        self.assertTrue(first["body"]["usage"]["include"])
        self.assertEqual(first["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(second["body"]["messages"], [{"role": "system", "content": SYSTEM},
                                                      {"role": "user", "content": "second"}])
        self.assertEqual(conversation.last_usage, {"input": 60, "output": 7, "cache_read": 40,
                                                   "cache_write": 0})
        self.assertEqual(conversation.last_cost, 0.00001)

    def test_effort_can_be_omitted(self):
        self.reply()
        OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5, effort=None).ask([("x", False)])
        self.assertNotIn("reasoning", self.server.requests[0]["body"])

    view = [("<chat>\n", False), ("0+1|a\n1+1|b\n2+1|c\n3+1|d\n", True), ("4+1|e\n</chat>\n", False),
            ("Compaction: ...<input>\nsource\n</input>\n", False)]

    def test_view_through_marked_block_only_is_cached(self):
        self.reply("oversize")
        self.reply("short")
        c = OpenRouterConversation(api_key="secret", base_url=self.base)
        c.ask(self.view)
        c.ask([*self.view, ("Too long: ...", False)])
        first, correction = [r["body"] for r in self.server.requests]
        self.assertEqual(first["prompt_cache_options"], {"mode": "explicit"})
        blocks = first["messages"][1]["content"]
        self.assertEqual(blocks[0]["text"], "<chat>\n0+1|a\n1+1|b\n2+1|c\n3+1|d\n")
        self.assertIn("prompt_cache_breakpoint", blocks[0])
        self.assertNotIn("prompt_cache_breakpoint", blocks[1])
        self.assertEqual(correction["messages"][1]["content"][0], blocks[0])
        self.assertTrue(correction["messages"][1]["content"][1]["text"].endswith("Too long: ..."))
        self.assertEqual(first["session_id"], correction["session_id"])

    def test_anthropic_models_get_cache_control(self):
        self.reply()
        OpenRouterConversation(model="anthropic/claude-sonnet-5-5", api_key="secret", base_url=self.base).ask(self.view)
        body = self.server.requests[0]["body"]
        system, user = body["messages"]
        self.assertEqual(system["content"], [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(user["content"][0]["cache_control"], {"type": "ephemeral"})
        self.assertNotIn("cache_control", user["content"][1])
        self.assertNotIn("prompt_cache_options", body)

    def test_factory_shares_routing_across_independent_nodes(self):
        factory = summarizer_factory({"summarizer": "openrouter"})
        a, b = factory(), factory()
        self.assertEqual(a.session_id, b.session_id)
        self.assertNotEqual(a.session_id, summarizer_factory({"summarizer": "openrouter"})().session_id)

    def test_unsupported_model_preserves_automatic_cache(self):
        self.reply()
        c = OpenRouterConversation(model="xiaomi/mimo-v2.6-flash", api_key="secret", base_url=self.base)
        c.ask(self.view)
        body = self.server.requests[0]["body"]
        self.assertNotIn("prompt_cache_options", body)
        self.assertIsInstance(body["messages"][1]["content"], str)

    def test_provider_preferences_are_forwarded(self):
        self.reply()
        provider = {"zdr": True, "data_collection": "deny"}
        OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5, provider=provider).ask([("x", False)])
        self.assertEqual(self.server.requests[0]["body"]["provider"], provider)

    def test_zero_data_retention_is_always_requested(self):
        self.reply()
        OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5).ask([("x", False)])
        self.reply()
        OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5,
                               provider={"zdr": False, "data_collection": "allow", "sort": "price"}).ask([("x", False)])
        self.assertEqual(self.server.requests[0]["body"]["provider"], {"zdr": True, "data_collection": "deny"})
        self.assertEqual(self.server.requests[1]["body"]["provider"],
                         {"sort": "price", "zdr": True, "data_collection": "deny"})

    def test_errors_leave_history_untouched(self):
        self.server.responses.append((500, {"error": {"message": "no credit"}}))
        conversation = OpenRouterConversation(api_key="secret", base_url=self.base, timeout=5)
        with self.assertRaisesRegex(RuntimeError, "no credit"):
            conversation.ask([("x", False)])
        self.server.responses.append((200, {"error": {"message": "bad model"}}))
        with self.assertRaisesRegex(RuntimeError, "bad model"):
            conversation.ask([("x", False)])
        self.server.responses.append((200, {"choices": [{"message": {"content": "   "}}]}))
        with self.assertRaisesRegex(RuntimeError, "no summary"):
            conversation.ask([("x", False)])
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "OPENROUTER_API_KEY"):
                OpenRouterConversation(base_url=self.base, timeout=5).ask([("x", False)])

    def test_factory_and_cli_defaults(self):
        conversation = summarizer_factory({"summarizer": "openrouter", "summary_model": "openai/other",
                                           "summary_timeout": 9, "openrouter_reasoning_effort": "high",
                                           "openrouter_base_url": self.base,
                                           "openrouter_provider": {"zdr": True},
                                           "openrouter_api_key": "cfg-key"})()
        self.assertIsInstance(conversation, OpenRouterConversation)
        self.assertEqual((conversation.model, conversation.timeout, conversation.effort, conversation.base_url,
                          conversation.provider, conversation.api_key),
                         ("openai/other", 9, "high", self.base, {"zdr": True, "data_collection": "deny"},
                          "cfg-key"))
        default = summarizer_factory({"summarizer": "openrouter"})()
        self.assertEqual((default.model, default.effort), (OPENROUTER_DEFAULT_MODEL, "low"))
        self.assertEqual(default.base_url, "https://openrouter.ai/api/v1")
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "env-key"}):
            self.assertEqual(summarizer_factory({"summarizer": "openrouter"})().api_key, "env-key")
            self.assertEqual(summarizer_factory({"summarizer": "openrouter",
                                                 "openrouter_api_key": "cfg-key"})().api_key, "cfg-key")
        with tempfile.TemporaryDirectory() as directory:
            args = parser().parse_args(["--home", directory, "init", "--summarizer", "openrouter"])
            with patch("builtins.print"):
                execute(args)
            config = json.loads((Path(directory) / "config.json").read_text())
            self.assertEqual(config["summarizer"], "openrouter")
            self.assertEqual(config["summary_model"], OPENROUTER_DEFAULT_MODEL)
