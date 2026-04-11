# SWE-bench × Tiger CoWork

**A research harness for evaluating a remote-agent backend (Tiger CoWork) as
a drop-in "LLM" for a minimal code-fixing agent, benchmarked end-to-end on
SWE-bench.**

> Forked from [`SWE-agent/mini-swe-agent`](https://github.com/SWE-agent/mini-swe-agent).
> The upstream agent scaffold is untouched — this repo adds one model adapter
> and the tooling to use it for production-grade remote-agent architecture
> experiments.

---

## Why this fork exists

Most LLM-agent benchmarks treat the model as a stateless token generator:
the agent scaffold owns the loop, the tools, the memory, and the control
flow. A **remote-agent backend** inverts that picture. The model endpoint
itself is already an agent — it runs its own tool chain, holds its own
working memory, and returns a final answer per task.

This raises a concrete architectural question:

> **Can a remote agent with internal tools match a scaffold-driven agent on
> a real software-engineering benchmark, and where does the handoff between
> "outer loop" (mini) and "inner loop" (Tiger CoWork) actually belong?**

This repo is the experimental setup for answering that, using
[SWE-bench](https://www.swebench.com/) as the objective measure and
[Tiger CoWork](https://github.com/Sompote/tiger_cowork) as the remote agent
under test.

---

## Architecture

```
                ┌──────────────────────────────────────────────┐
                │                  mini-swe-agent               │
                │                                              │
    SWE-bench   │   agent loop (linear history, bash-only)     │
    instance ──▶│   ┌──────────────────────────────────────┐   │
                │   │ step N:                              │   │
                │   │   - flatten full transcript          │   │
                │   │   - POST /api/remote/task            │──┐│
                │   │   - poll GET /api/remote/task/{id}   │  ││
                │   │   - extract ```bash``` block         │  ││
                │   │   - docker exec in swebench container│  ││
                │   │   - append <output> to transcript    │  ││
                │   └──────────────────────────────────────┘  ││
                │                                              ││
                └──────────────────────────────────────────────┘│
                                                                │
                                                                ▼
                                       ┌──────────────────────────────┐
                                       │        Tiger CoWork           │
                                       │        (remote agent)         │
                                       │                               │
                                       │  - own LLM backend            │
                                       │  - own web/file/shell tools   │
                                       │  - returns ONE reply per task │
                                       └──────────────────────────────┘
```

**Outer loop (mini-swe-agent)** owns:
- SWE-bench instance orchestration (Docker, patches, scoring)
- Per-instance transcript and linear history
- Bash action execution inside the instance container
- Termination and patch extraction

**Inner loop (Tiger CoWork)** owns:
- Underlying LLM choice and prompting
- Any internal tool use (search, reasoning, etc.)
- One task → one final reply

The boundary is a deliberately thin HTTP contract:

| Direction | Endpoint | Purpose |
|---|---|---|
| mini → Tiger | `POST /api/remote/task` | Submit `{"task": <full transcript>}`, get `taskId` |
| mini ← Tiger | `GET /api/remote/task/{taskId}` | Poll for `status: running / completed / error`, then read `result` |

Tiger CoWork's remote-task API is **stateless** — every agent turn re-sends
the full conversation transcript. This was a conscious choice: it lets
mini own the ground-truth history (good for debugging / fine-tuning / RL)
while letting Tiger CoWork own the inner agentic work.

---

## What's in this repo

```
src/minisweagent/models/tigercowork_model.py   # the adapter (~230 lines)
src/minisweagent/models/TIGERCOWORK_README.md  # adapter internals & caveats
README_TIGER.md                                # full benchmark how-to
README.md                                      # you are here
```

Two files were touched in the upstream codebase:

1. **Added** `src/minisweagent/models/tigercowork_model.py`
2. **Registered** one line in `src/minisweagent/models/__init__.py`:
   ```python
   "tigercowork": "minisweagent.models.tigercowork_model.TigerCoworkModel",
   ```

Everything else — the agent scaffold, the SWE-bench runner, configs, the
trajectory browser — is upstream `mini-swe-agent` v2 and flows in cleanly
from `git merge upstream/main`.

---

## Quick start

### 1. Prerequisites

- Docker running locally (SWE-bench launches one container per instance)
- Python 3.11+
- A reachable Tiger CoWork server and its `remoteToken`

### 2. Install

```bash
git clone <this-repo>
cd mini-swe-agent
pip install -e .
pip install swebench          # the official scoring harness
```

### 3. Configure

```bash
export TIGERCOWORK_BASE_URL="http://89.167.18.217:3001"   # your server
export TIGERCOWORK_TOKEN="<remoteToken from Settings → Remote>"
```

### 4. Run a smoke test (1 instance, ~6 min)

```bash
mini-extra swebench \
  --subset lite --split dev --slice 0:1 -w 1 \
  -m tigercowork --model-class tigercowork \
  -c swebench \
  -o results/tigercowork_smoke
```

### 5. Score it

```bash
python3 -m swebench.harness.run_evaluation \
  --dataset_name princeton-nlp/SWE-Bench_Lite \
  --split dev \
  --predictions_path results/tigercowork_smoke/preds.json \
  --max_workers 1 \
  --run_id tigercowork_smoke

cat tigercowork.tigercowork_smoke.json   # resolved_instances / total_instances
```

Scale up by dropping `--slice`, switching to `--split test`, or swapping
`--subset lite` → `--subset verified` for the 500-instance gold benchmark.
See [`README_TIGER.md`](README_TIGER.md) for the full runbook, flag reference,
scoring recipe, troubleshooting, and a worked example.

---

## The research questions this setup is built to answer

1. **Scaffold depth vs. remote-agent depth.** Given a fixed compute budget,
   is it better to spend it on outer-loop steps (mini scaffold) or inner-loop
   tool chains (Tiger CoWork)? SWE-bench Lite / Verified pass rates at
   different `agent.step_limit` caps quantify this.
2. **Latency and throughput characteristics.** The fire-and-poll API lets
   us measure task wall-clock, idle time, and progress-line cadence per
   instance. Where is the bottleneck — model inference, remote tool-chain
   orchestration, or Docker roundtrips?
3. **Stateless-transcript scaling.** Re-sending the full history every turn
   has quadratic cost. At what instance difficulty does this become the
   dominant cost, and does prompt-side compression move the needle?
4. **Failure-mode taxonomy.** SWE-bench tells us only *resolved / not
   resolved*. By inspecting trajectories + per-instance `report.json` we
   can classify: wrong fix vs. regression vs. format / apply failure vs.
   empty patch vs. timeout. This is the data that tells you where a
   production remote-agent architecture actually breaks.
5. **Production readiness.** Can this boundary (thin HTTP contract, stateless
   task submissions, linear outer history) sustain a 24/7 agent workload?
   SWE-bench is a stress test for correctness; the harness's throughput
   numbers are a stress test for operations.

---

## Results so far

| Run | Instances | Workers | Resolved | Notes |
|---|---|---|---|---|
| Lite / dev / smoke (`slice 0:1`) | 1 | 1 | 0 / 1 | See `README_TIGER.md` §7 — patch applied cleanly, all 64 PASS_TO_PASS held, FAIL_TO_PASS asserted a literal string that the maintainers' one-line rename patch produced; Tiger CoWork shipped a behavioral fix instead. Format and tooling verified. |

More runs will be appended as they complete.

---

## Design notes

### Why the remote-task API and not the chat-session API

Tiger CoWork exposes two families:

- `/api/chat/sessions/...` — stateful, server holds the conversation
- `/api/remote/task` — stateless, one task → one final reply

This harness uses the **remote-task** flavor because:

- **One ground truth for history.** mini's linear transcript is the only
  source of truth. No divergence between what mini thinks happened and what
  Tiger CoWork's session actually contains.
- **Trivial parallelism.** No session affinity — `-w N` workers can each
  fire and poll independently. The concurrency ceiling is the server, not
  the protocol.
- **Easier reproducibility.** Any turn can be replayed by re-POSTing the
  same flattened transcript. Great for regression testing the remote agent.
- **Fault tolerance.** If a task errors or times out, mini can retry the
  same turn without session cleanup. Failures are scoped to one HTTP round.

### Why bash-only actions

Following upstream mini: the outer loop only parses ``` ```bash ``` ```
blocks. Any "tool use" richer than bash happens **inside** Tiger CoWork.
This keeps the contract flat and the scaffold language-agnostic — swap
Tiger CoWork for any other remote agent by writing one `Model` adapter.

### What a production variant would add

Open items if you wanted to promote this from "experiment" to "production":

- **Streaming progress.** The current poller logs `progress[]` lines at
  DEBUG. A production setup should expose them on a live UI (they arrive
  every few seconds from Tiger CoWork).
- **Retry policy with idempotency keys.** mini's generic `retry()` helper
  treats every `requests` error as transient. A real deployment should
  separate 4xx (don't retry) from 5xx/network (retry with backoff) and
  dedupe via `taskId`.
- **Cost accounting.** The remote-task API does not expose per-call
  pricing; `GLOBAL_MODEL_STATS` reports `$0`. A production build should
  introspect Tiger CoWork's billing endpoint (or proxy the bearer token
  through a usage-tracking gateway).
- **Transcript compression.** Stateless re-send scales quadratically.
  Summarize old turns, or push long tool outputs to object storage and
  reference them by handle.
- **Secrets handling.** `TigerCoworkModel.serialize()` strips `api_key`
  before saving trajectories, but the token still sits in process env.
  In production, use short-lived tokens from a broker.

---

## Credits

- Upstream agent scaffold: [`SWE-agent/mini-swe-agent`](https://github.com/SWE-agent/mini-swe-agent)
  (Princeton & Stanford, Apache-2.0) — the minimal ~100-line agent + the
  SWE-bench batch runner this harness depends on.
- Benchmark: [SWE-bench](https://github.com/SWE-bench/SWE-bench) and
  [SWE-bench Verified](https://www.swebench.com/).
- Remote agent under test: [Tiger CoWork](https://github.com/Sompote/tiger_cowork).

If you use mini-swe-agent's scaffold in your own work, please cite the
SWE-agent paper:

```bibtex
@inproceedings{yang2024sweagent,
  title={{SWE}-agent: Agent-Computer Interfaces Enable Automated Software Engineering},
  author={John Yang and Carlos E Jimenez and Alexander Wettig and Kilian Lieret and Shunyu Yao and Karthik R Narasimhan and Ofir Press},
  booktitle={The Thirty-eighth Annual Conference on Neural Information Processing Systems},
  year={2024},
  url={https://arxiv.org/abs/2405.15793}
}
```

---

## Further reading inside this repo

- [`README_TIGER.md`](README_TIGER.md) — step-by-step benchmark runbook,
  flag reference, scoring, troubleshooting
- [`src/minisweagent/models/TIGERCOWORK_README.md`](src/minisweagent/models/TIGERCOWORK_README.md)
  — adapter internals, config fields, known limitations
- [`src/minisweagent/models/tigercowork_model.py`](src/minisweagent/models/tigercowork_model.py)
  — the whole integration, ~230 lines
