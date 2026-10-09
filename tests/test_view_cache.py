"""Prefix stability and durable view recovery, with no model requests."""
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from optchat.compactor import scale
from optchat.memory import Memory, Part


class ViewCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.mem = Memory(self.home, 64, 256)

    def tearDown(self):
        self.mem.close()
        self.temp.cleanup()

    def leaf(self, i, size=40):
        self.mem.append('user', f'message {i}')
        self.mem.save_node(Part(0, i), str(i).ljust(size, 'x'))

    def parents(self, count, size=40):
        for level in range(1, count.bit_length()):
            for i in range(count // (1 << level)):
                self.mem.save_node(Part(level, i), f'{level}:{i}'.ljust(size, 's'))

    def restart(self):
        self.mem.close()
        self.mem = Memory(self.home, 64, 256)

    def test_batch_reaches_half_budget_then_only_appends(self):
        for i in range(8):
            self.leaf(i)
        self.parents(8)
        self.assertLessEqual(self.mem.view_size(), 128,
                             'An overflow must merge to half the high watermark')
        before = list(self.mem.view)
        self.leaf(8)
        self.assertEqual(self.mem.view, before + [Part(0, 8)])

    def test_priority_measures_age_from_pairs_last_message(self):
        self.mem.view_bytes = 10000
        for i in range(10):
            self.leaf(i, 100 if i >= 8 else 20)
        self.parents(8, 20)
        self.mem.save_node(Part(1, 4), 'recent')
        self.mem.view = [Part(2, 0), Part(2, 1), Part(0, 8), Part(0, 9)]
        self.mem.view_bytes = 230
        self.mem.fit()
        self.assertEqual(self.mem.view, [Part(2, 0), Part(2, 1), Part(1, 4)],
                         'At T=10 merge 8-9, preserving the older 0+4 and 4+4 prefix')

    def test_restart_preserves_exact_live_view_with_delayed_parents(self):
        rng = random.Random(2)
        for i in range(30):
            self.mem.append('user', 'x' * 70)
            self.mem.save_node(Part(0, i), f'user: {i} ' + 'x' * rng.randint(10, 48))
            for level in range(1, (i + 1).bit_length()):
                for j in range((i + 1) // (1 << level)):
                    p = Part(level, j)
                    if p not in self.mem.nodes and self.mem.ready(p) and rng.random() < .3:
                        self.mem.save_node(p, f'talk: {p.start}+{p.n} ' + 's' * rng.randint(10, 40))
        before = self.mem.render()
        self.restart()
        self.assertEqual(self.mem.render(), before, 'Restart must not reconstruct a different prefix')

    def test_saved_view_is_atomic_and_recovers_durable_tail(self):
        self.leaf(0)
        before = self.mem.render()
        with patch('optchat.memory.os.replace', side_effect=OSError('simulated crash')):
            with self.assertRaisesRegex(OSError, 'simulated crash'):
                self.mem.append('user', 'durable after failed snapshot')
        self.restart()
        self.assertEqual(self.mem.messages[1].text, 'durable after failed snapshot')
        self.assertEqual(self.mem.view, [Part(0, 0), Part(0, 1)])
        self.assertTrue(self.mem.render(False).startswith(before.removesuffix('</chat>')))
        self.assertEqual(self.mem.zoom(1, 1), '1+0|user: durable after failed snapshot')

    def test_compaction_resumes_below_high_watermark_after_restart(self):
        for i in range(6):
            self.leaf(i, 40)
        self.mem.save_node(Part(1, 0), 'parent'.ljust(40, 's'))
        self.assertLessEqual(self.mem.view_size(), 256)
        self.assertGreater(self.mem.view_size(), 128)
        self.restart()
        self.mem.save_node(Part(1, 1), 'another parent')
        self.mem.save_node(Part(1, 2), 'last parent')
        self.assertLessEqual(self.mem.view_size(), 128,
                             'The in-progress batch must survive restart below the high watermark')

    def test_legacy_log_creates_one_view_snapshot_without_changing_nodes(self):
        for i in range(8):
            self.leaf(i)
        self.parents(8)
        tree = {p: n for p, n in self.mem.nodes.items()}
        (self.home / 'view.json').unlink(missing_ok=True)
        self.restart()
        self.assertEqual(self.mem.nodes, tree)
        self.assertTrue((self.home / 'view.json').exists())
        before = self.mem.render()
        self.restart()
        self.assertEqual(self.mem.render(), before)

    def test_invalid_snapshot_is_rejected_instead_of_silently_rebuilt(self):
        self.leaf(0)
        self.mem.close()
        (self.home / 'view.json').write_text(json.dumps(
            {'version': 1, 'end': 1, 'compacting': False, 'parts': [[0, 1]]}))
        with self.assertRaisesRegex(ValueError, 'view'):
            with Memory(self.home, 64, 256):
                pass
        # tearDown closes this already-closed object; its close is idempotent.

    def test_legacy_pending_history_is_not_rescanned_for_every_message(self):
        for _ in range(300):
            self.mem.append('user', 'pending summary')
        (self.home / 'view.json').unlink()
        original = Memory._coarsen
        scanned = 0

        def measured(memory, parts, *args):
            nonlocal scanned
            scanned += len(parts)
            return original(memory, parts, *args)

        with patch.object(Memory, '_coarsen', measured):
            self.restart()
        self.assertLessEqual(scanned, 600, 'Blocked legacy migration must not scan growing history quadratically')
        self.assertEqual(len(self.mem.view), 300)
        self.assertTrue(self.mem.view_compacting)

    def test_ruler_contains_no_copyable_preferences(self):
        self.assertEqual(scale(512), '-' * 512)


if __name__ == '__main__':
    unittest.main()
