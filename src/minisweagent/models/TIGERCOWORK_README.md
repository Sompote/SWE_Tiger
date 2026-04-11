# Tiger CoWork Model Adapter for mini-swe-agent

An adapter that lets `mini-swe-agent` (including the **SWE-bench** benchmark
runner) use a self-hosted [Tiger CoWork](https://github.com/Sompote/tiger_cowork)
server as its "LLM" backend instead of a direct LiteLLM / OpenAI / Anthropic
call.

## What was modified

1. **New file** — `src/minisweagent/models/tigercowork_model.py`
   - `TigerCoworkModel` + `TigerCoworkModelConfig`.
   - Talks to a Tiger CoWork server over its **fire-and-poll remote-task**
     HTTP API:
     - `POST {base_url}/api/remote/task` to submit a task → returns `taskId`
     - `GET  {base_url}/api/remote/task/{taskId}` polled until `status` is
       `completed` or `error`
   - Auth: `Authorization: Bearer <remoteToken>` (the `remoteToken` from
     Settings → Remote).
   - The remote-task endpoint is **stateless** — each agent turn re-sends the
     full conversation history, flattened into a single task prompt with
     `[SYSTEM] / [USER] / [ASSISTANT]` role tags.
   - Configurable poll cadence and timeouts: `poll_interval` (default 2 s),
     `poll_max_wait` (default 1800 s wall clock), `poll_idle_timeout`
     (default 300 s — abort if no new `progress` lines).
   - Normalizes Tiger CoWork output for mini's regex action parser:
     strips `<think>...</think>` blocks and rewrites
     `[TOOL_CALL]{"command": "..."}[/TOOL_CALL]` into ` ```bash ``` ` fences.
   - Extracts actions with the same regex as `LitellmTextbasedModel`
     (` ```bash\n...\n``` `).
   - `serialize()` strips `api_key`, so tokens never land in saved
     trajectories/preds.

2. **Modified** — `src/minisweagent/models/__init__.py`
   - Added one registry entry:
     ```python
     "tigercowork": "minisweagent.models.tigercowork_model.TigerCoworkModel",
     ```
   - This is what makes `--model-class tigercowork` work on the CLI.

No other files or behaviors are changed.

## How to use it with the mini SWE-bench runner

### 1. Start a Tiger CoWork server and get a token

You need a reachable Tiger CoWork instance and an API bearer token.

### 2. Export environment variables

```bash
export TIGERCOWORK_BASE_URL="http://your-host:3001"   # your server
export TIGERCOWORK_TOKEN="your-bearer-token"          # REQUIRED
```

`TIGERCOWORK_TOKEN` is mandatory — the adapter refuses to start without it.

### 3. Run the SWE-bench benchmark

The swebench runner CLI is:

```
mini-swe-agent/src/minisweagent/run/benchmarks/swebench.py
```

Minimal invocation on SWE-bench Lite using Tiger CoWork:

```bash
mini-extra swebench \
  -c src/minisweagent/config/benchmarks/swebench.yaml \
  -m tigercowork \
  --model-class tigercowork \
  --subset lite --split dev \
  --slice 0:5 \
  -w 1 \
  -o runs/tigercowork-lite
```

Key flags:

| Flag                      | What it does                                              |
|---------------------------|-----------------------------------------------------------|
| `-c swebench.yaml`        | Base benchmark config (system/instance templates, etc.)   |
| `-m tigercowork`          | Sets `model.model_name` — just a label here               |
| `--model-class tigercowork` | Selects `TigerCoworkModel` from the class registry      |
| `--subset lite`           | SWE-bench Lite (others: `verified`, `full`, or a path)    |
| `--split dev`             | Dataset split                                             |
| `--slice 0:5`             | Run the first 5 instances (omit to run all)               |
| `-w 1`                    | Worker threads (Tiger CoWork sessions are stateful per-call; 1 is safest) |
| `-o runs/...`             | Output directory (`preds.json`, `trajectories/`, logs)    |

### 4. Overriding adapter fields from the CLI

Any field on `TigerCoworkModelConfig` can be overridden with `-c` dotted
overrides:

```bash
mini-extra swebench \
  -c src/minisweagent/config/benchmarks/swebench.yaml \
  -m tigercowork --model-class tigercowork \
  -c model.base_url=http://my-host:3001 \
  -c model.session_title="swebench-run-1" \
  -c model.timeout=900 \
  --subset lite --split dev -o runs/tc
```

Or bake it into a YAML config that extends `swebench.yaml`:

```yaml
# configs/tigercowork_swebench.yaml
model:
  model_name: tigercowork
  model_class: tigercowork
  base_url: http://my-host:3001
  session_title: swebench
  timeout: 900
```

```bash
mini-extra swebench \
  -c src/minisweagent/config/benchmarks/swebench.yaml \
  -c configs/tigercowork_swebench.yaml \
  --subset lite --split dev -o runs/tc
```

### 5. Single instance run (debugging)

```bash
mini-extra swebench-single \
  -c src/minisweagent/config/benchmarks/swebench.yaml \
  -m tigercowork --model-class tigercowork \
  --subset lite --split dev \
  -i <instance_id> \
  -o runs/tc-single
```

### 6. Outputs

Exactly like any other model: `runs/tigercowork-lite/preds.json` is what you
feed to the official SWE-bench evaluator. `model_name_or_path` in `preds.json`
will be whatever you passed to `-m` (e.g. `tigercowork`).

## Configurable fields

| Field            | Default                                  | Purpose                              |
|------------------|------------------------------------------|--------------------------------------|
| `base_url`       | `$TIGERCOWORK_BASE_URL` or builtin       | Tiger CoWork server root             |
| `api_key`        | `$TIGERCOWORK_TOKEN`                     | Bearer token (required)              |
| `session_title`  | `mini-swe-agent`                         | Title of the created chat session    |
| `timeout`        | `600`                                    | Per-request HTTP timeout (seconds)   |
| `model_kwargs`   | `{}`                                     | Extra JSON fields on send-message    |
| `action_regex`   | ` ```bash\n(.*?)\n``` `                  | How bash actions are extracted       |

## What it does NOT do / cannot do

- **No model selection from mini's side.** Tiger CoWork decides which
  underlying LLM runs server-side. `model_name` / `-m` here is just a label;
  it does not pick `gpt-4o`, `claude-sonnet`, etc.
- **No streaming.** Each turn blocks on one HTTP request until Tiger CoWork
  finishes its tool chain. Long chains can easily hit the default 600 s
  timeout — raise `model.timeout` for heavy SWE-bench instances.
- **No native tool-calling protocol.** Tiger CoWork runs its own tools
  (web search, bash, files…) inside the server. mini only sees text and
  parses ONE ` ```bash ``` ` block per turn. Pair this adapter with the
  **text-based** swebench config (the shipped `swebench.yaml` works; it
  already uses a bash-regex action format).
- **Do NOT use it with function-calling configs**
  (`swebench_xml.yaml` / anything expecting structured tool calls) — it will
  not work. Only the plain `swebench.yaml` (or `swebench_backticks.yaml`)
  text-based flow is supported.
- **No multimodal input.** `multimodal_regex` is empty; image parts are
  flattened to their text content.
- **No `system` role passthrough.** System prompts are merged into the first
  user message.
- **No accurate cost tracking.** Tiger CoWork does not expose per-call
  pricing. `GLOBAL_MODEL_STATS` will count calls but usually report `$0`, so
  `model.cost_limit` in `swebench.yaml` (default `3.0`) is effectively a
  no-op. Use `agent.step_limit` (default `250`) to bound work instead.
- **Parallel workers are risky.** Each `TigerCoworkModel` instance is
  single-session and stateful. The swebench runner constructs one model per
  instance, so `-w N` works in principle, but every worker opens its own
  Tiger CoWork session concurrently — make sure your server can handle `N`
  parallel sessions and tool sandboxes. Start with `-w 1`.
- **No prompt caching.** The Anthropic `set_cache_control` default in
  `get_model` does not apply to Tiger CoWork.
- **Plaintext token over HTTP.** The bearer token is sent on every request.
  Use an HTTPS `base_url` in production.
- **Stateless calls, quadratic prompt growth.** Because `/api/remote/task`
  has no server-side memory, the full mini transcript is re-sent on every
  agent turn. Long agent loops (many bash rounds) mean each turn uploads
  the whole accumulated history. Watch out for server-side context limits
  and consider lowering `agent.step_limit` on long instances.
- **Completed tasks expire.** Tiger CoWork removes completed tasks from its
  in-memory map ~10 minutes after finishing. The adapter polls promptly
  (`poll_interval=2s`), but if your server is overloaded and a single task
  takes >10 min to transition, you may miss the result.
- **No retries beyond the generic helper.** Auth errors, bad taskIds, or
  poll timeouts surface as `RuntimeError`/`requests.HTTPError` and fail the
  instance.
