"""Cache invariants: compactions read one prefix that changes only at its end."""
from contextlib import nullcontext
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from optchat.compactor import (ClaudeConversation, Compactor, OpenRouterConversation,
                               PrefixWarmup, joined, summarizer_factory)
from optchat.memory import Memory, Part


class SummaryCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.mem = Memory(Path(self.temp.name), 64, 100_000, seen_bytes=600)
        self.calls = []
        calls = self.calls

        class Record:
            def ask(self, blocks):
                calls.append(blocks)
                return "user: kept"

        self.worker = Compactor(self.mem, Record)

    def tearDown(self):
        self.worker.close()
        self.mem.close()
        self.temp.cleanup()

    def seed(self, count):
        for i in range(count):
            self.mem.append("user", f"decision-{i}")
            self.mem.save_node(Part(0, i), f"user: decision-{i}")

    def prefix(self, blocks):
        return OpenRouterConversation.split(blocks)[0]

    def test_parallel_leaves_share_one_cached_prefix(self):
        self.seed(9)
        for i in range(3):
            self.mem.append("user", f"pending-{i} " * 20)
        for i in (11, 9, 10):
            self.worker.build(Part(0, i))
        prefixes = {self.prefix(blocks) for blocks in self.calls}
        self.assertEqual(len(prefixes), 1)
        self.assertIn("7+1|user: decision-7", prefixes.pop())
        self.assertTrue(all("pending" not in joined(b).split("</chat>")[0] for b in self.calls),
                        "No compaction sees a message not summarized yet")

    def test_prefix_only_grows_until_a_merge_batch(self):
        self.seed(8)
        with self.mem.cv:
            before = self.prefix(self.mem.blocks(8))
        self.seed_more = [self.mem.append("user", f"later-{i}") for i in range(4)]
        for i in range(8, 12):
            self.mem.save_node(Part(0, i), f"user: later-{i}")
        with self.mem.cv:
            after = self.prefix(self.mem.blocks(12))
        self.assertTrue(after.startswith(before))

    def test_merge_batch_respects_budget_and_covers_to_the_end(self):
        self.seed(40)
        for l in range(1, 6):
            for i in range(40 >> l):
                self.mem.save_node(Part(l, i), f"user: range {l}:{i}")
        with self.mem.cv:
            lines = joined(self.mem.blocks(40)).splitlines()[1:-1]
        self.assertLessEqual(sum(len(line) + 1 for line in lines), 600)
        self.assertEqual(self.mem.seen[-1].end, 40)
        self.assertTrue(lines[0].startswith("0+"))
        self.assertGreater(len(self.mem.view), len(self.mem.seen), "The main view is unaffected")


class ClaudeWarmupTests(unittest.TestCase):
    def test_claude_ask_single_flights_the_view_prefix(self):
        used = []

        class Warmup:
            def use(self, prefix):
                used.append(prefix)
                return nullcontext()

        blocks = [("<chat>\na\n", False), ("b\n", True), ("</chat>\ntask", False)]
        with patch.object(ClaudeConversation, "_ask", return_value="line"):
            reply = ClaudeConversation(warmup=Warmup()).ask(blocks)
        self.assertEqual(reply, "line")
        self.assertEqual(used, ["<chat>\na\nb\n"])

    def test_claude_factory_shares_one_hour_warmup(self):
        factory = summarizer_factory({"summarizer": "claude", "summary_model": "haiku",
                                      "claude_reasoning_effort": "low"})
        first, second = factory(), factory()
        self.assertIs(first.warmup, second.warmup)
        self.assertEqual(first.warmup.ttl, 3600)
        self.assertEqual((first.model, first.effort), ("haiku", "low"))


class PrefixWarmupTests(unittest.TestCase):
    def test_cold_request_finishes_before_waiters_then_warm_calls_are_parallel(self):
        warmup = PrefixWarmup()
        entered, release = threading.Event(), threading.Event()
        parallel = threading.Barrier(3)
        errors = []
        def cold():
            with warmup.use("prefix"):
                entered.set()
                release.wait(2)
        def follower():
            try:
                with warmup.use("prefix"):
                    self.assertTrue(release.is_set())
                    parallel.wait(2)
            except BaseException as exc:
                errors.append(exc)
        first = threading.Thread(target=cold)
        first.start()
        self.assertTrue(entered.wait(2))
        followers = [threading.Thread(target=follower) for _ in range(2)]
        for thread in followers:
            thread.start()
        release.set()
        parallel.wait(2)
        for thread in [first, *followers]:
            thread.join(2)
        self.assertFalse(errors)

    def test_failure_does_not_warm_and_expiry_rewarms(self):
        warmup = PrefixWarmup()
        with self.assertRaises(ValueError):
            with warmup.use("prefix"):
                raise ValueError("failed")
        entry = next(iter(warmup.entries.values()))
        self.assertEqual(entry[1], 0)
        with warmup.use("prefix"):
            pass
        self.assertGreater(entry[1], 0)
        entry[1] = time.monotonic() - 300
        with warmup.use("prefix"):
            pass
        self.assertLess(time.monotonic() - entry[1], 1)


if __name__ == "__main__":
    unittest.main()
