# View cache scheduling replay

The October 2026 spec update batches view merges between 64,000 and 128,000
rendered UTF-8 bytes, measures merge priority from a sibling pair's last message,
and checkpoints the live partition in `view.json`.

## Offline method

```sh
python3 scripts/benchmark-view-cache.py --count 30000
```

This runs the production `Memory.append` / `_fit` / `render` path on synthetic
512-byte summaries. All parent summaries are ready immediately. There is one
rendered request per appended message. Disk writes are stubbed in disposable
memory directories; no live chat, network or paid model is used.

The reference scheduler uses the previous first-message priority and merges
incrementally at a fixed 96,000-byte budget. That budget matches the new
sawtooth's average view size, avoiding a comparison where savings merely come
from sending less context. Both arms count addressing markup and chat tags.
Common prefixes count complete identical lines; partial-line reuse is ignored.

## Results

| Metric | Incremental reference | Batched implementation |
| --- | ---: | ---: |
| Messages | 30,000 | 30,000 |
| Average rendered view | 95,408.0 B | 95,408.7 B |
| Identical prefix across adjacent renders | 69.67% | 99.01% |
| New prefix bytes per message | 28,936.2 B | 947.5 B |
| Changed summary lines per message | 55.57 | 1.81 |

These are scheduling metrics, **not actual provider cache hits, API costs or
latency measurements**. The replay omits cache TTLs, eviction, provider block
boundaries, parallel cache writes, delayed parents, and multiple log entries
between user turns. It does not measure summary quality or compactor context
cost. The older paid results in [summary-cache-benchmark.md](summary-cache-benchmark.md)
used the earlier 128 KB compactor context and remain historical evidence only.

## Regression verification

Offline tests first reproduced the old-priority counterexample at T=10, gradual
merging above the low watermark, and differing live/reconstructed views after
restart. They now cover batching, append-only growth between batches, exact
restart preservation with delayed parents, unfinished batches below the high
watermark, atomic snapshot failure with durable-tail recovery, legacy migration,
and rejection of invalid checkpoint coverage. Real-process daemon tests verify
that the rendered view survives shutdown and restart unchanged.

Compactor tests also cover the independent configurable 32 KB context cap,
coarsening built history before dropping older lines, recent decisions,
historical cutoffs, out-of-order jobs, UTF-8 budgets, stable frozen prefixes,
and the content-free ruler. These structural tests do not establish LLM summary
quality at the smaller context size. Set `summary_context_bytes: 0` to retain
the main view budget when comparing fidelity with paid calls.
