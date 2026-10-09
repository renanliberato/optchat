"""Offline scheduling replay; measures common prefixes, not provider cache hits.

Synthetic 512-byte summaries, all parents immediately available, one rendered
request per message, no cache expiry. No network, live history or model calls.
The baseline uses the previous merge priority and a constant 96 KB budget so
its mean context size is comparable to the new 64-128 KB sawtooth.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from optchat.memory import Memory, Node, Part, byte_size


class IncrementalMemory(Memory):
    """Reference scheduler before batching and last-message priority."""
    def _fit(self, size, total):
        while size > self.view_bytes:
            candidates = []
            for index, (a, b) in enumerate(zip(self.view, self.view[1:])):
                parent = Part(a.l + 1, a.i // 2)
                if a.l == b.l and a.i % 2 == 0 and b.i == a.i + 1 and parent in self.nodes:
                    candidates.append((Fraction(total - a.start, a.n), -index, parent))
            if not candidates:
                return size, False
            _, negative_index, parent = max(candidates)
            index = -negative_index
            a, b = self.view[index:index + 2]
            size += self._view_line_size(parent) - self._view_line_size(a) - self._view_line_size(b)
            self.view[index:index + 2] = [parent]
        return size, True


def replay(memory_type, count, budget):
    sent = cached = changed_lines = view_total = 0
    previous = []
    with tempfile.TemporaryDirectory(prefix='optchat-view-bench-') as folder:
        with memory_type(Path(folder), 512, budget) as mem:
            # Run the real append/fit path, excluding disk latency from this
            # prefix experiment. Synthetic ready nodes replace model calls.
            with patch.object(mem, '_save'), patch.object(mem, '_save_view'):
                for i in range(count):
                    for level in range((i + 1).bit_length()):
                        p = Part(level, i // (1 << level))
                        if p.end == i + 1:
                            text = f'summary {p.start}+{p.n} '.ljust(512, 's')
                            mem.nodes[p] = Node(p.l, p.i, text, byte_size(text))
                    mem.append('user', f'synthetic message {i}')
                    current = mem.render().splitlines(keepends=True)
                    common = 0
                    for old, new in zip(previous, current):
                        if old != new:
                            break
                        common += 1
                    sent += sum(byte_size(line) for line in current)
                    cached += sum(byte_size(line) for line in current[:common])
                    changed_lines += max(0, len(current) - 1 - common)
                    view_total += mem.view_size()
                    previous = current
    return {'messages': count, 'mean_view_bytes': round(view_total / count, 1),
            'unchanged_prefix_percent': round(100 * cached / sent, 2),
            'new_prefix_bytes_per_message': round((sent - cached) / count, 1),
            'changed_summary_lines_per_message': round(changed_lines / count, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--count', type=int, default=30000)
    args = parser.parse_args()
    if args.count < 1:
        parser.error('--count must be positive')
    for name, kind, budget in [('incremental_96KB', IncrementalMemory, 96000),
                               ('batched_64_128KB', Memory, 128000)]:
        print(json.dumps({'strategy': name, **replay(kind, args.count, budget)}), flush=True)


if __name__ == '__main__':
    main()
