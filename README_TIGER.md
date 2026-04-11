# Running SWE-bench with Tiger CoWork

End-to-end guide for benchmarking a [Tiger CoWork](https://github.com/Sompote/tiger_cowork)
server against [SWE-bench](https://www.swebench.com/) using `mini-swe-agent`.

For the adapter implementation details, see
[`src/minisweagent/models/TIGERCOWORK_README.md`](src/minisweagent/models/TIGERCOWORK_README.md).
This document focuses on **how to run benchmarks and read the score**.

---

## 1. Prerequisites

| Requirement | Why |
|---|---|
| Docker running locally | SWE-bench launches one container per instance |
| ~5 GB disk per ~10 instances | Each instance pulls a `swebench/sweb.eval.*` image |
| `mini-swe-agent` installed (`pip install -e .` from this repo) | Provides `mini-extra swebench` |
| `swebench` package (`pip install swebench`) | Official evaluation harness |
| Reachable Tiger CoWork server + bearer token | The "LLM" backend |

Verify:

```bash
docker ps                 # should not error
mini-extra --help         # should list `swebench`
python3 -c "import swebench; print(swebench.__version__)"
```

---

## 2. Configure the Tiger CoWork backend

```bash
export TIGERCOWORK_BASE_URL="http://89.167.18.217:3001"   # your server
export TIGERCOWORK_TOKEN="<remoteToken>"                  # REQUIRED
```

Use the **`remoteToken`** from the Tiger CoWork Settings → Remote panel
(not `ACCESS_TOKEN`). The adapter refuses to start without it, and
`TigerCoworkModel.serialize()` strips the token before saving trajectories,
so it will not appear in `preds.json`.

### How the adapter talks to Tiger CoWork

The adapter uses the fire-and-poll **remote-task** API, not the chat-session
API. Each agent turn:

1. `POST {base_url}/api/remote/task` with `{"task": <full flattened history>}`
   → returns `{"taskId": ..., "status": "running", ...}`
2. Poll `GET {base_url}/api/remote/task/{taskId}` every `poll_interval`
   seconds until `status` is `completed` or `error`
3. Read `result` as the assistant's reply; mini extracts the ```bash``` block
   as the next action.

Because the remote-task endpoint is **stateless** (no server-side memory
between submissions), every turn re-sends the full conversation transcript
tagged with `[SYSTEM] / [USER] / [ASSISTANT]` role markers.

Relevant config fields (override with `-c model.<field>=<value>`):

| Field               | Default | Purpose                                      |
|---------------------|---------|----------------------------------------------|
| `poll_interval`     | `2`     | Seconds between GET polls                    |
| `poll_max_wait`     | `1800`  | Max wall-clock seconds for one task          |
| `poll_idle_timeout` | `300`   | Abort if no new `progress` lines for N sec   |
| `timeout`           | `600`   | Per-request HTTP timeout                     |

---

## 3. The benchmark command

```bash
mini-extra swebench \
  --subset lite --split dev \
  --slice 0:1 \
  -w 1 \
  -m tigercowork --model-class tigercowork \
  -c swebench \
  -o results/tigercowork_smoke
```

### Flag reference

| Flag | Meaning |
|---|---|
| `--subset {lite,verified,full,multimodal,...}` | Which SWE-bench dataset |
| `--split {dev,test}` | Dataset split |
| `--slice 0:N` | First N instances (omit to run all) |
| `--filter <regex>` | Keep only instances whose `instance_id` matches |
| `--shuffle` | Random sample order (seeded) |
| `-w N` | Parallel worker threads — each opens its own Tiger CoWork session |
| `-m tigercowork` | Label written into `preds.json` as `model_name_or_path` |
| `--model-class tigercowork` | Selects `TigerCoworkModel` from the model registry |
| `-c swebench` | Short name for `src/minisweagent/config/benchmarks/swebench.yaml` |
| `-o <dir>` | Output directory (created if missing) |
| `--redo-existing` | Re-run instances even if already in `preds.json` |

> **Important:** pass `-c swebench` (the short name), **not** the full path.
> The CLI looks the name up in `src/minisweagent/config/benchmarks/`.
> Only the **text-based** `swebench.yaml` (or `swebench_backticks.yaml`)
> works with Tiger CoWork — XML / function-calling configs will fail.

### Recommended preset commands

```bash
# Quick smoke test (1 instance, ~6 min)
mini-extra swebench --subset lite --split dev --slice 0:1 -w 1 \
  -m tigercowork --model-class tigercowork -c swebench \
  -o results/tigercowork_smoke

# Full SWE-bench Lite dev split (23 instances)
mini-extra swebench --subset lite --split dev -w 1 \
  -m tigercowork --model-class tigercowork -c swebench \
  -o results/tigercowork_dev

# SWE-bench Lite test split (300 instances — the standard "Lite" benchmark)
mini-extra swebench --subset lite --split test -w 1 \
  -m tigercowork --model-class tigercowork -c swebench \
  -o results/tigercowork_lite

# SWE-bench Verified (500 instances — the most-cited benchmark)
mini-extra swebench --subset verified --split test -w 1 \
  -m tigercowork --model-class tigercowork -c swebench \
  -o results/tigercowork_verified
```

### Resume / cost limits

- Re-running the **same `-o` directory** automatically skips finished instances.
  Use `--redo-existing` to force a redo.
- `export MSWEA_GLOBAL_COST_LIMIT=10` aborts the run after $10 spent
  (not very useful for Tiger CoWork — see "cost" caveat below).
- `export MSWEA_GLOBAL_CALL_LIMIT=5000` aborts after 5000 model calls.
- The agent itself is bounded by `agent.step_limit` (default **250** in
  `swebench.yaml`).

---

## 4. What the benchmark produces

After the run, `results/<run>/` contains:

```
results/tigercowork_smoke/
├── preds.json                           # what you feed to the evaluator
├── exit_statuses_<timestamp>.yaml       # per-instance exit reasons
├── minisweagent.log                     # full run log
└── <instance_id>/
    └── <instance_id>.traj.json          # full conversation trajectory
```

`preds.json` shape:

```json
{
  "sqlfluff__sqlfluff-1625": {
    "model_name_or_path": "tigercowork",
    "instance_id": "sqlfluff__sqlfluff-1625",
    "model_patch": "diff --git a/src/sqlfluff/rules/L031.py b/src/sqlfluff/rules/L031.py\n..."
  }
}
```

---

## 5. Scoring with the official SWE-bench harness

The `mini-extra swebench` runner only **produces patches**. It does **not**
score them. Run the harness afterwards:

```bash
python3 -m swebench.harness.run_evaluation \
  --dataset_name princeton-nlp/SWE-Bench_Lite \
  --split dev \
  --predictions_path results/tigercowork_smoke/preds.json \
  --max_workers 4 \
  --run_id tigercowork_smoke
```

Match `--dataset_name` and `--split` to what you ran:

| Run                     | `--dataset_name`                       | `--split` |
|-------------------------|----------------------------------------|-----------|
| Lite dev (smoke / dev)  | `princeton-nlp/SWE-Bench_Lite`         | `dev`     |
| Lite test (Lite full)   | `princeton-nlp/SWE-Bench_Lite`         | `test`    |
| Verified                | `princeton-nlp/SWE-Bench_Verified`     | `test`    |
| Full                    | `princeton-nlp/SWE-Bench`              | `test`    |

Optional:

- `--instance_ids id1 id2` — score only specific instances
- `--max_workers N` — parallel evaluation containers (independent of `-w` above)

When the harness finishes you get a top-level summary file in the current
directory:

```
tigercowork.tigercowork_smoke.json
```

```json
{
  "total_instances":    1,
  "submitted_instances":1,
  "completed_instances":1,
  "resolved_instances": 0,
  "unresolved_instances":1,
  "empty_patch_instances":0,
  "error_instances":   0,
  "resolved_ids":      [],
  "unresolved_ids":    ["sqlfluff__sqlfluff-1625"]
}
```

**Score = `resolved_instances / total_instances`** → e.g. `0/1 = 0%`.

---

## 6. Reading per-instance reports

Detailed results land under `logs/run_evaluation/<run_id>/<model>/<instance>/`:

```
logs/run_evaluation/tigercowork_smoke/tigercowork/sqlfluff__sqlfluff-1625/
├── eval.sh           # script that ran the tests
├── patch.diff        # the patch that was applied
├── report.json       # FAIL_TO_PASS / PASS_TO_PASS results
├── run_instance.log  # docker-level log
└── test_output.txt   # raw pytest output
```

`report.json` example:

```json
{
  "sqlfluff__sqlfluff-1625": {
    "patch_is_None": false,
    "patch_exists": true,
    "patch_successfully_applied": true,
    "resolved": false,
    "tests_status": {
      "FAIL_TO_PASS": { "success": [], "failure": ["test/cli/commands_test.py::test__cli__command_directed"] },
      "PASS_TO_PASS": { "success": [ "...64 tests..." ], "failure": [] },
      "FAIL_TO_FAIL": { "success": [], "failure": [] },
      "PASS_TO_FAIL": { "success": [], "failure": [] }
    }
  }
}
```

### How "resolved" is computed

An instance counts as **resolved** only when **both** hold:

1. **Every** `FAIL_TO_PASS` test now passes (the bug-fix tests)
2. **Every** `PASS_TO_PASS` test still passes (no regressions)

Common failure modes:

| Symptom | Diagnosis |
|---|---|
| `patch_successfully_applied: false` | Patch format is broken (bad context lines, wrong file path). Format issue. |
| `PASS_TO_PASS` failures | Patch broke existing tests (regression). |
| `FAIL_TO_PASS` failures, `PASS_TO_PASS` clean | Patch is plausible but doesn't match the maintainers' fix the hidden tests check for. **Semantic** mismatch, not a format issue. |
| `empty_patch_instances > 0` | Agent gave up without producing any diff. |

---

## 7. Worked example: the smoke test in this repo

Command:

```bash
export TIGERCOWORK_TOKEN="..."
mini-extra swebench --subset lite --split dev --slice 0:1 -w 1 \
  -m tigercowork --model-class tigercowork -c swebench \
  -o results/tigercowork_smoke
```

Result:

- 1 instance (`sqlfluff__sqlfluff-1625`), runtime ~6:44, exit status `Submitted`.
- Patch successfully applied, all 64 `PASS_TO_PASS` tests still passed.
- The single `FAIL_TO_PASS` test (`test__cli__command_directed`) failed.
- Final score: **0 / 1 resolved (0%)**.

Why it failed:

- The gold patch only **renamed an error message string** (the maintainers
  decided the rule itself was correct, only the user-facing description was
  misleading). The hidden test asserts the new string is present.
- Tiger CoWork instead added an early-return that **changes the rule's
  behavior** when there's no JOIN. Logically reasonable, but the test isn't
  checking behavior — it's checking for a literal string. Mismatch → fail.

This is the most common reason for unresolved SWE-bench instances: the
agent's fix is "correct" by intuition but doesn't match the exact change the
maintainers shipped.

---

## 8. Practical tips & gotchas

- **Wall-clock budget.** A typical instance takes 5–10 min on Tiger CoWork.
  300 instances × 7 min ≈ **35 hours** sequential. Use `-w` carefully.
- **Disk budget.** Each instance pulls a 1–3 GB Docker image. Lite test ≈
  100+ GB. Run `docker system prune -a` after a run to recover space.
- **Parallel workers (`-w N > 1`).** Each worker opens its **own** Tiger
  CoWork session and runs its own Docker container. Make sure your Tiger
  CoWork server can handle `N` concurrent chats and tool sandboxes. Start
  with `-w 1`, raise cautiously.
- **No real cost tracking.** Tiger CoWork's `usage` payload doesn't expose
  per-call pricing, so `GLOBAL_MODEL_STATS` will report `$0` and the
  `model.cost_limit` (default `$3` in `swebench.yaml`) is effectively a
  no-op. Use `agent.step_limit` to bound work instead.
- **Long tool chains hit the timeout.** If Tiger CoWork runs a long
  multi-tool chain inside one turn, you can blow past the default 600 s
  HTTP timeout. Override:
  ```bash
  mini-extra swebench ... -c model.timeout=1200
  ```
- **Resume is automatic.** Ctrl-C and re-run the same command — finished
  instances are skipped.
- **Single instance debugging.** Use `mini-extra swebench-single -i <id>`
  to iterate on one specific instance.
- **Use HTTPS in production.** The bearer token is sent on every request.

---

## 9. Quick reference card

```bash
# 1. setup
export TIGERCOWORK_BASE_URL="http://89.167.18.217:3001"
export TIGERCOWORK_TOKEN="..."

# 2. run
mini-extra swebench \
  --subset lite --split dev -w 1 \
  -m tigercowork --model-class tigercowork \
  -c swebench \
  -o results/my_run

# 3. score
python3 -m swebench.harness.run_evaluation \
  --dataset_name princeton-nlp/SWE-Bench_Lite \
  --split dev \
  --predictions_path results/my_run/preds.json \
  --max_workers 4 \
  --run_id my_run

# 4. read result
cat tigercowork.my_run.json
```

`resolved_instances / total_instances` is your SWE-bench score.
