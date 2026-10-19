import json
import random
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from optchat.compactor import Compactor, joined, scale
from optchat.memory import Memory, Part, byte_size, cap_result, cut_bytes


class Reply:
    def ask(self, text):
        return "user: preserve decisions; talk: completed work"


def finish(memory):
    worker = Compactor(memory, Reply)
    while True:
        candidates = list(memory.candidates())
        if not candidates:
            break
        for part in candidates:
            worker.build(part)
    worker.close()


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name)
        self.memory = Memory(self.home, node_bytes=64, view_bytes=256)

    def tearDown(self):
        self.memory.close()
        self.directory.cleanup()

    def test_verbatim_utf8_restart_and_fsync(self):
        text = "Olá 👋\nexact newline and spaces  "
        with patch("optchat.memory.os.fsync", wraps=__import__("os").fsync) as fsync:
            message = self.memory.append("user", text, "unique")
            self.assertGreaterEqual(fsync.call_count, 1)
        self.assertEqual(message.size, byte_size("user: " + text))
        self.assertEqual(self.memory.zoom(0, 1), "0+0|user: " + text)
        self.memory.append("user", "a retry", "unique")
        self.assertEqual(len(self.memory.messages), 1)
        self.memory.close()
        self.memory = Memory(self.home, 64, 256)
        self.assertEqual(self.memory.messages[0].text, text)
        self.memory.append("user", "dedupe after restart", "unique")
        self.assertEqual(len(self.memory.messages), 1)

    def test_torn_tail_is_reported_skipped_and_separated(self):
        self.memory.append("note", "durable")
        self.memory.close()
        path = next((self.home / "main").glob("*.jsonl"))
        with path.open("ab") as stream:
            stream.write(b'{"i":1,"text":"torn')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.memory = Memory(self.home, 64, 256)
        self.assertEqual(len(caught), 1)
        self.assertTrue(path.read_bytes().endswith(b"\n"))
        self.memory.append("user", "after crash")
        self.assertEqual(json.loads(path.read_bytes().splitlines()[-1])["i"], 1)

    def test_one_writer(self):
        with self.assertRaisesRegex(RuntimeError, "Another writer"):
            Memory(self.home)

    def test_free_nodes_and_zoom(self):
        self.memory.append("user", "keep this")
        self.memory.append("talk", "done")
        factory = unittest.mock.Mock(side_effect=AssertionError("No model call for free nodes"))
        worker = Compactor(self.memory, factory)
        worker.build(Part(0, 0))
        worker.build(Part(0, 1))
        worker.build(Part(1, 0))
        worker.close()
        self.assertEqual(self.memory.nodes[Part(1, 0)].text, "user: keep this\ntalk: done")
        self.assertEqual(self.memory.zoom(0, 2), "0+1|user: keep this\n1+1|talk: done")
        self.assertTrue(self.memory.date(0))
        for id, n in [(-1, 1), (1, 2), (0, 3), (0, 4), (True, 1), (0, True)]:
            with self.assertRaises(ValueError):
                self.memory.zoom(id, n)

    def test_free_leaf_is_verbatim_including_trailing_whitespace(self):
        self.memory.append("user", "exact text  \n")
        factory = unittest.mock.Mock(side_effect=AssertionError("No model call for free leaves"))
        worker = Compactor(self.memory, factory)
        worker.build(Part(0, 0))
        worker.close()
        self.assertEqual(self.memory.nodes[Part(0, 0)].text, "user: exact text  \n")
        self.assertEqual(self.memory.zoom(0, 1), "0+0|user: exact text  \n")

    def test_no_partial_raw_messages_in_view(self):
        text = "large raw text " * 100
        self.memory.append("user", text)
        with self.assertRaisesRegex(RuntimeError, "not summarized"):
            self.memory.render()
        self.assertNotIn("large raw", self.memory.render(False))
        finish(self.memory)
        self.assertNotIn(text, self.memory.render())
        self.assertIn(text, self.memory.zoom(0, 1))

    def test_ordered_leaf_compression(self):
        for _ in range(4):
            self.memory.append("user", "long " * 100)
        self.assertEqual(list(self.memory.candidates()), [Part(0, 0)])
        worker = Compactor(self.memory, Reply)
        worker.build(Part(0, 0))
        self.assertEqual(list(self.memory.candidates()), [Part(0, 1)])
        worker.build(Part(0, 1))
        self.assertEqual(list(self.memory.candidates()), [Part(0, 2), Part(1, 0)])
        worker.close()

    def test_fit_chooses_most_due_built_pair(self):
        self.memory.view_bytes = 150
        for _ in range(4):
            self.memory.append("user", "a" * 34)
        for i in range(4):
            self.memory.save_node(Part(0, i), "user: " + "a" * 34)
        # Pass over the unbuilt oldest parent rather than block the newer pair.
        self.memory.save_node(Part(1, 1), "newer summary")
        self.assertEqual(self.memory.view, [Part(0, 0), Part(0, 1), Part(1, 1)])
        self.memory.view_bytes = 64
        self.memory.save_node(Part(1, 0), "old summary")
        self.assertEqual(self.memory.view, [Part(1, 0), Part(1, 1)])

    def test_randomized_tiling_budget_and_no_splits(self):
        rng = random.Random(17)
        self.memory.view_bytes = 512
        for i in range(100):
            old = list(self.memory.view)
            self.memory.append("user", "x" * rng.randint(10, 200))
            finish(self.memory)
            self.assertEqual(self.memory.view[0].start, 0)
            self.assertEqual(self.memory.view[-1].end, i + 1)
            for a, b in zip(self.memory.view, self.memory.view[1:]):
                self.assertEqual(a.end, b.start)
            for part in old:
                self.assertTrue(any(p.start <= part.start and p.end >= part.end for p in self.memory.view))
            self.assertLessEqual(self.memory.view_size(), self.memory.view_bytes)
        self.memory.close()
        self.memory = Memory(self.home, 64, 512)
        self.assertEqual(self.memory.first(), 100)
        self.assertLessEqual(self.memory.view_size(), 512)

    def test_cap_head_tail_and_utf8_cut(self):
        text = "HEAD" + "a" * 40_000 + "TAIL"
        result = cap_result(text)
        self.assertEqual(len(result), 30_000)
        self.assertTrue(result.startswith("HEAD"))
        self.assertTrue(result.endswith("TAIL"))
        self.assertIn("characters omitted", result)
        self.assertEqual(cut_bytes("a🙂b", 4), "a")
        self.assertEqual(byte_size(scale(512)), 512)
        self.assertEqual(self.memory.append("echo", text).text, result)
        self.assertEqual(self.memory.append("user", text).text, text)

    def test_export_escapes_html(self):
        self.memory.append("user", "<script>alert(1)</script>")
        page = self.memory.export_html()
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>", page)


class CompactorTests(unittest.TestCase):
    def test_settle_cancellation_never_exposes_raw_text(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "pending" * 100)
            worker = Compactor(mem, Reply)
            try:
                with self.assertRaises(InterruptedError):
                    worker.settle(cancelled=lambda: True)
                with self.assertRaises(RuntimeError):
                    mem.render()
                self.assertEqual(len(mem.messages), 1)
            finally:
                worker.close()

    def test_view_with_ids_whole_source_and_fresh_retries(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "context first")
            mem.append("user", "full source " * 100)
            calls = []

            class Oversize:
                def ask(self, blocks):
                    calls.append(blocks)
                    text = joined(blocks)
                    return "é" * 40 if "Too long" not in text else "user: condensed"

            factory = unittest.mock.Mock(side_effect=Oversize)
            worker = Compactor(mem, factory)
            worker.build(Part(0, 0))
            worker.build(Part(0, 1))
            worker.close()
            self.assertEqual(factory.call_count, 2, "Each try is a fresh request")
            first, second = joined(calls[0]), joined(calls[1])
            self.assertTrue(first.startswith("<chat>\n0+1|user: context first\n</chat>\n"
                                             "Compaction: compress message 1 into one line"))
            self.assertIn("full source " * 100 + "\n</input>", first)
            self.assertTrue(second.startswith(first), "A retry resends the request, then a note")
            self.assertIn("Too long: your last line for this <input> was 80 bytes", second)
            self.assertEqual(mem.nodes[Part(0, 0)].text, "user: context first")
            self.assertEqual(mem.nodes[Part(0, 1)].text, "user: condensed")

    def test_merge_task_names_lines_and_view_stops_at_its_end(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 4096) as mem:
            for i in range(6):
                mem.append("user", f"m{i}")
                mem.save_node(Part(0, i), f"user: m{i}")
            mem.append("user", "pending " * 30)
            calls = []

            class Record:
                def ask(self, blocks):
                    calls.append(blocks)
                    return "user: merged"

            for i in range(2):
                mem.save_node(Part(1, i), "user: " + f"pair {i} " * 8)
            worker = Compactor(mem, Record)
            worker.build(Part(2, 0))
            worker.close()
            text = joined(calls[0])
            self.assertIn("Compaction: merge lines 0+2 and 2+2, adjacent", text)
            self.assertIn("their messages, 0 to 3, in more detail", text)
            view = text.split("</chat>")[0]
            self.assertIn("3+1|user: m3", view)
            self.assertNotIn("4+1|", view, "A merge's view ends at its last message")
            self.assertNotIn("pending", text)

    def test_blocks_mark_the_last_whole_block_only(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 4096) as mem:
            for i in range(10):
                mem.append("user", f"m{i}")
                mem.save_node(Part(0, i), f"user: m{i}")
            with mem.cv:
                blocks = mem.blocks(10)
                few = mem.blocks(3)
            self.assertEqual([mark for _, mark in blocks], [False, False, True, False])
            self.assertEqual(blocks[2][0], "".join(f"{i}+1|user: m{i}\n" for i in range(4, 8)))
            self.assertEqual(blocks[3][0], "8+1|user: m8\n9+1|user: m9\n</chat>\n")
            self.assertEqual([mark for _, mark in few], [True, False])

    def test_compactions_view_merges_under_its_own_budget_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            with Memory(Path(folder), 64, 100_000, seen_bytes=200) as mem:
                for i in range(16):
                    mem.append("user", f"decision {i:02d}")
                    mem.save_node(Part(0, i), f"user: decision {i:02d}")
                for l in range(1, 4):
                    for i in range(16 >> l):
                        mem.save_node(Part(l, i), f"user: range {l}:{i}")
                mem.append("user", "decision 16")
                mem.save_node(Part(0, 16), "user: decision 16")
                seen = list(mem.seen)
                self.assertEqual(len(mem.view), 17, "The main view keeps its own budget")
                self.assertLess(len(seen), 17)
                self.assertLessEqual(sum(byte_size(mem.line(p)) + 1 for p in seen), 200)
                self.assertEqual(seen[-1].end, 17)
            with Memory(Path(folder), 64, 100_000, seen_bytes=200) as mem:
                self.assertEqual(mem.seen, seen)

    def test_compactions_view_ends_at_first_pending_message(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 4096) as mem:
            mem.append("user", "short")
            mem.save_node(Part(0, 0), "user: short")
            mem.append("user", "pending " * 30)
            mem.append("user", "later")
            self.assertEqual(mem.seen, [Part(0, 0)])

    def test_legacy_checkpoint_rebuilds_compactions_view(self):
        with tempfile.TemporaryDirectory() as folder:
            with Memory(Path(folder), 64, 4096) as mem:
                for i in range(3):
                    mem.append("user", f"m{i}")
                    mem.save_node(Part(0, i), f"user: m{i}")
            path = Path(folder) / "view.json"
            saved = json.loads(path.read_text())
            saved["version"] = 1
            del saved["seen"], saved["seen_compacting"]
            path.write_text(json.dumps(saved))
            with Memory(Path(folder), 64, 4096) as mem:
                self.assertEqual(mem.seen, [Part(0, i) for i in range(3)])

    def test_shortest_attempt_after_five_tries(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "source" * 100)
            sizes = iter([90, 80, 85, 81, 88])

            class Oversize:
                def ask(self, blocks):
                    return "s" * next(sizes)

            worker = Compactor(mem, Oversize)
            worker.build(Part(0, 0))
            worker.close()
            self.assertEqual(mem.nodes[Part(0, 0)].size, 80)

    def test_background_one_node_per_call_settles(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            for i in range(3):
                mem.append("user", f"message {i} " + "source " * 20)
            calls = []

            class Single:
                def ask(self, blocks):
                    calls.append(blocks)
                    return "user: single"

            worker = Compactor(mem, Single)
            worker.start()
            try:
                worker.settle(timeout=2)
            finally:
                worker.close()
            self.assertEqual(len(calls), 3)
            self.assertTrue(all(Part(0, i) in mem.nodes for i in range(3)))

    def test_ready_orders_nodes_by_their_messages(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 4096) as mem:
            for i in range(4):
                mem.append("user", f"m{i}")
                mem.save_node(Part(0, i), f"user: m{i}")
            mem.append("user", "pending " * 30)
            mem.append("user", "later " * 30)
            worker = Compactor(mem, Reply)
            with mem.cv:
                ready = worker.ready(float("inf"))
            worker.close()
            self.assertEqual(ready, [Part(1, 0), Part(1, 1), Part(0, 4), Part(0, 5)])

    def test_overflow_patterns(self):
        from optchat.compactor import OVERFLOW
        for message in [
            "Codex compactor exited 1: turn/start failed: Input exceeds the maximum length of 1048576 characters",
            "OpenRouter compactor exited 400: This model's maximum context length is 128000 tokens",
            "Claude compactor exited 1: prompt is too long: 213456 tokens > 200000 maximum",
            "input_too_large",
            "The input token count (150000) exceeds the maximum number of tokens allowed (128000)",
        ]:
            self.assertRegex(message, OVERFLOW)
        self.assertNotRegex("transient", OVERFLOW)
        self.assertNotRegex("Another writer owns the home", OVERFLOW)

    def test_over_length_build_truncates_source_and_retries(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "huge source " * 2000)
            calls, reports = [], []

            class Overflowing:
                limit = None

                def ask(self, blocks):
                    prompt = joined(blocks)
                    calls.append(prompt)
                    self.limit = self.limit or len(prompt) // 2
                    if len(prompt) > self.limit:
                        raise RuntimeError("Codex compactor exited 1: turn/start failed: "
                                           "Input exceeds the maximum length of 1048576 characters")
                    return "user: condensed"

            worker = Compactor(mem, Overflowing, report=reports.append)
            worker.build(Part(0, 0))
            worker.close()
            self.assertEqual(mem.nodes[Part(0, 0)].text, "user: condensed")
            self.assertGreater(len(calls), 1)
            self.assertLess(len(calls[-1]), len(calls[0]))
            self.assertEqual(len(reports), 1)
            self.assertIn("truncating the largest source", reports[0])

    def test_over_length_without_truncatable_source_still_fails(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "source" * 100)
            state = {"tries": 0}

            class Overflowing:
                def ask(self, prompt):
                    state["tries"] += 1
                    raise RuntimeError("input_too_large: the request exceeds the maximum length")

            worker = Compactor(mem, Overflowing)
            with self.assertRaisesRegex(RuntimeError, "maximum length"):
                worker.build(Part(0, 0))
            worker.close()
            self.assertEqual(state["tries"], 1)

    def test_background_failure_retries_and_settle_waits(self):
        with tempfile.TemporaryDirectory() as folder, Memory(Path(folder), 64, 256) as mem:
            mem.append("user", "source" * 100)
            state = {"tries": 0}
            reports = []

            class Flaky:
                def ask(self, prompt):
                    state["tries"] += 1
                    if state["tries"] < 3:
                        raise RuntimeError("transient")
                    return "user: remembered"

            worker = Compactor(mem, Flaky, retry=0.02, report=reports.append)
            worker.start()
            try:
                worker.settle(timeout=2)
                self.assertEqual(len(reports), 1)
                self.assertEqual(state["tries"], 3)
                self.assertFalse(worker.failed)
            finally:
                worker.close()


if __name__ == "__main__":
    unittest.main()
