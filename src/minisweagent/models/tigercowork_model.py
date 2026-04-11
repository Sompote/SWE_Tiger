"""Model adapter for the Tiger CoWork remote-task API.

Tiger CoWork (https://github.com/Sompote/tiger_cowork) exposes a fire-and-poll
"remote task" HTTP API. This adapter lets mini-swe-agent use a Tiger CoWork
server as its "LLM" by submitting each agent turn as an independent task and
polling until the task completes. Tool-calling (web search, bash, files, etc.)
happens inside the Tiger CoWork server — from mini's perspective the response
is plain text, and bash actions are extracted with the same regex that
`LitellmTextbasedModel` uses.

Endpoints used:
    POST {base_url}/api/remote/task            -> {taskId, sessionId, status, ...}
    GET  {base_url}/api/remote/task/{task_id}  -> {status, progress[], result?, error?, elapsed}

Status values: running -> completed | error.
Auth: `Authorization: Bearer <token>` (use the `remoteToken` from Settings).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any

import requests
from pydantic import BaseModel

from minisweagent.models import GLOBAL_MODEL_STATS
from minisweagent.models.utils.actions_text import format_observation_messages, parse_regex_actions
from minisweagent.models.utils.retry import retry

logger = logging.getLogger("tigercowork_model")


class TigerCoworkModelConfig(BaseModel):
    model_name: str = "tigercowork"
    """Label for this model. Tiger CoWork picks the underlying LLM server-side."""
    base_url: str = os.getenv("TIGERCOWORK_BASE_URL", "http://89.167.18.217:3001")
    """Base URL of the Tiger CoWork server (no trailing slash)."""
    api_key: str = os.getenv("TIGERCOWORK_TOKEN", "")
    """Bearer token (remoteToken) for the Tiger CoWork server."""
    timeout: float = 600.0
    """HTTP request timeout for a single POST/GET (seconds)."""
    poll_interval: float = 2.0
    """Seconds between polls of /api/remote/task/{id}."""
    poll_max_wait: float = 1800.0
    """Maximum total seconds to wait for one task to complete (wall clock)."""
    poll_idle_timeout: float = 300.0
    """Abort a task if no new progress lines appear for this many seconds."""
    model_kwargs: dict[str, Any] = {}
    """Reserved for forwarding extra fields on the submit-task request body."""
    action_regex: str = r"```bash\s*\n(.*?)\n```"
    """Regex to extract a bash action from the returned text."""
    format_error_template: str = (
        "Please always provide EXACTLY ONE bash action in a ```bash ... ``` block, found {{actions|length}} actions."
    )
    observation_template: str = (
        "{% if output.exception_info %}<exception>{{output.exception_info}}</exception>\n{% endif %}"
        "<returncode>{{output.returncode}}</returncode>\n<output>\n{{output.output}}</output>"
    )
    multimodal_regex: str = ""


class TigerCoworkModel:
    abort_exceptions: list[type[Exception]] = [KeyboardInterrupt]

    def __init__(self, **kwargs):
        self.config = TigerCoworkModelConfig(**kwargs)
        if not self.config.api_key:
            raise ValueError(
                "Tiger CoWork token is required. Pass `api_key=...` in the model config "
                "or set the TIGERCOWORK_TOKEN environment variable."
            )
        self._base = self.config.base_url.rstrip("/")

    # ---- HTTP helpers ------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }

    def _submit_task(self, task_text: str) -> str:
        url = f"{self._base}/api/remote/task"
        resp = requests.post(
            url,
            headers=self._headers(),
            json={"task": task_text, **self.config.model_kwargs},
            timeout=self.config.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        task_id = data.get("taskId")
        if not task_id:
            raise RuntimeError(f"Tiger CoWork did not return a taskId: {data!r}")
        logger.info("Submitted Tiger CoWork task %s", task_id)
        return task_id

    def _poll_task(self, task_id: str) -> dict:
        """Poll a task until it reaches a terminal state. Returns the final
        response JSON. Raises RuntimeError on error/timeout."""
        url = f"{self._base}/api/remote/task/{task_id}"
        start = time.time()
        last_activity = start
        last_progress_len = 0

        while True:
            resp = requests.get(url, headers=self._headers(), timeout=self.config.timeout)
            resp.raise_for_status()
            data = resp.json()

            progress = data.get("progress") or []
            if len(progress) > last_progress_len:
                for line in progress[last_progress_len:]:
                    logger.debug("[tigercowork %s] %s", task_id, line)
                last_progress_len = len(progress)
                last_activity = time.time()

            status = data.get("status")
            if status == "completed":
                return data
            if status == "error":
                raise RuntimeError(f"Tiger CoWork task {task_id} errored: {data.get('error')!r}")

            now = time.time()
            if now - start > self.config.poll_max_wait:
                raise RuntimeError(
                    f"Tiger CoWork task {task_id} exceeded poll_max_wait ({self.config.poll_max_wait}s)"
                )
            if now - last_activity > self.config.poll_idle_timeout:
                raise RuntimeError(
                    f"Tiger CoWork task {task_id} idle for >{self.config.poll_idle_timeout}s (no new progress)"
                )

            time.sleep(self.config.poll_interval)

    # ---- Public API (mini Model protocol) ----------------------------------

    def query(self, messages: list[dict[str, Any]], **kwargs) -> dict:
        if not messages:
            raise ValueError("TigerCoworkModel.query called with empty messages")

        task_text = _messages_to_task(messages)

        result: dict | None = None
        for attempt in retry(logger=logger, abort_exceptions=self.abort_exceptions):
            with attempt:
                task_id = self._submit_task(task_text)
                result = self._poll_task(task_id)
        assert result is not None

        content = result.get("result", "") or ""
        content = _normalize_tigercowork_content(content)
        cost = _extract_cost(result)
        GLOBAL_MODEL_STATS.add(cost)

        return {
            "role": "assistant",
            "content": content,
            "extra": {
                "actions": self._parse_actions(content),
                "response": result,
                "cost": cost,
                "timestamp": time.time(),
            },
        }

    def _parse_actions(self, content: str) -> list[dict]:
        return parse_regex_actions(
            content,
            action_regex=self.config.action_regex,
            format_error_template=self.config.format_error_template,
        )

    def format_message(self, **kwargs) -> dict:
        return kwargs

    def format_observation_messages(
        self, message: dict, outputs: list[dict], template_vars: dict | None = None
    ) -> list[dict]:
        return format_observation_messages(
            outputs,
            observation_template=self.config.observation_template,
            template_vars=template_vars,
            multimodal_regex=self.config.multimodal_regex,
        )

    def get_template_vars(self, **kwargs) -> dict[str, Any]:
        return self.config.model_dump()

    def serialize(self) -> dict:
        cfg = self.config.model_dump(mode="json")
        cfg.pop("api_key", None)  # never persist secrets
        return {
            "info": {
                "config": {
                    "model": cfg,
                    "model_type": f"{self.__class__.__module__}.{self.__class__.__name__}",
                },
            }
        }


# ---- helpers ---------------------------------------------------------------


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_TOOL_CALL_RE = re.compile(r"\[TOOL_CALL\]\s*(.*?)\s*\[/TOOL_CALL\]", re.DOTALL)


def _normalize_tigercowork_content(content: str) -> str:
    """Normalize Tiger CoWork server responses so mini-swe-agent's regex
    action parser can find exactly one ```bash``` block.

    Strips ``<think>...</think>`` blocks and rewrites
    ``[TOOL_CALL]{"command": "..."}[/TOOL_CALL]`` blocks into fenced bash blocks.
    """
    if not content:
        return content
    content = _THINK_RE.sub("", content)

    def _replace(match: re.Match) -> str:
        body = match.group(1).strip()
        cmd: str | None = None
        try:
            data = json.loads(body)
            if isinstance(data, dict):
                val = data.get("command") or data.get("cmd") or data.get("bash")
                if isinstance(val, str):
                    cmd = val
                elif isinstance(val, list):
                    cmd = " ".join(str(v) for v in val)
        except (ValueError, TypeError):
            cmd = body
        if cmd is None:
            cmd = body
        return f"```bash\n{cmd}\n```"

    content = _TOOL_CALL_RE.sub(_replace, content)
    return content.strip()


def _as_text(content: Any) -> str:
    """Flatten mini's message content (string or list of parts) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(part.get("text") or part.get("content") or "")
            else:
                parts.append(str(part))
        return "\n".join(p for p in parts if p)
    return str(content)


_ROLE_TAG = {
    "system": "SYSTEM",
    "user": "USER",
    "assistant": "ASSISTANT",
    "tool": "TOOL",
}


def _messages_to_task(messages: list[dict]) -> str:
    """Flatten mini's multi-turn message list into a single task prompt for
    the remote-task API.

    The remote-task endpoint is stateless — it does not maintain conversation
    history between submissions. To preserve context across agent turns we
    serialize the full message list into a single text blob with role tags
    and let Tiger CoWork re-read the whole transcript on every turn.
    """
    parts: list[str] = []
    for m in messages:
        role = m.get("role", "user")
        tag = _ROLE_TAG.get(role, role.upper())
        text = _as_text(m.get("content", ""))
        if not text:
            continue
        parts.append(f"[{tag}]\n{text}")
    parts.append(
        "[INSTRUCTION]\n"
        "Continue the conversation as the ASSISTANT. Respond with exactly ONE "
        "```bash``` code block containing the next command to run, or submit "
        "your final answer per the SYSTEM instructions above."
    )
    return "\n\n".join(parts)


def _extract_cost(result: Any) -> float:
    """Best-effort cost extraction from the task response. Tiger CoWork's
    remote-task API does not expose per-call pricing, so this almost always
    returns 0."""
    if not isinstance(result, dict):
        return 0.0
    usage = result.get("usage")
    if isinstance(usage, dict):
        for key in ("cost", "total_cost"):
            val = usage.get(key)
            if isinstance(val, (int, float)):
                return float(val)
    for key in ("cost", "total_cost"):
        val = result.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return 0.0
