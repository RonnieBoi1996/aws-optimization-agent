"""The tool-use loop every agent runs: model <-> aws-insights tools (MCP).

Flow per turn: call the model; run every tool it asked for through the MCP
client; send all results back in ONE user message; repeat. The loop ends when
the model calls its submit tool (a local tool, e.g. `submit_proposals`) and
code accepts the submission, or when
max_agent_turns or the run's token budget is reached.

Tool results are untrusted AWS data: each one is scrubbed of secret-looking
values and wrapped in <untrusted_data> before the model sees it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from optimizer.core.llm import LLM, ModelRole, PromptPrefix
from optimizer.observability.tracing import tracer
from optimizer.safety.scrub import scrub, untrusted_block

log = logging.getLogger(__name__)

SUBMIT_TOOL_NAME = "submit_proposals"
MAX_TOOL_RESULT_CHARS = 30_000


@dataclass
class AgentResult:
    submitted: list[dict] | None  # None = the agent never submitted
    turns: int
    stop: str                      # "submitted" | "max_turns" | "no_tool_call" | "refusal"
    tool_calls: list[str] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)  # [{resource_arn, reason}] the agent chose not to propose
    submit_input: dict | None = None  # the accepted submit call's full input


# Returns None to accept a submission, or an error message to send back to the
# model (it then gets another turn to fix it, within max_turns).
SubmitCheck = Callable[[dict], str | None]


def mcp_tools_to_anthropic(mcp_tools: list[Any]) -> list[dict]:
    """MCP tool definitions -> Anthropic tool definitions, sorted by name.

    Sorting makes the order independent of the server's internals, so the
    tool list is byte-identical on every run (section 8.3).

    Args:
        mcp_tools: Tool definitions as listed by an MCP server.

    Returns:
        Anthropic tool definitions (name, description, input_schema), sorted by name.
    """
    out = []
    for t in sorted(mcp_tools, key=lambda t: t.name):
        schema = dict(t.input_schema or {"type": "object", "properties": {}})
        schema.pop("title", None)
        out.append({"name": t.name, "description": t.description or "", "input_schema": schema})
    return out


def inline_refs(schema: dict) -> dict:
    """Replace pydantic's $ref/$defs with the definitions themselves.

    Args:
        schema: A JSON schema as produced by pydantic, possibly with $defs.

    Returns:
        The same schema with every $ref replaced by its definition and $defs removed.
    """
    defs = schema.get("$defs", {})

    def walk(node):
        """Recursively replace $ref nodes with their definitions.

        Args:
            node: Any part of the schema (dict, list or scalar).

        Returns:
            The node with references resolved.
        """
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(defs[node["$ref"].split("/")[-1]])
            return {k: walk(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(schema)


def submit_tool(item_schema: dict, description: str) -> dict:
    """Build the tool the agent calls once at the end to hand in its proposals.

    Args:
        item_schema: JSON schema of one proposal (AgentProposal).
        description: What the tool is for, shown to the model.

    Returns:
        An Anthropic tool definition taking `proposals` and an optional `skipped` list.
    """
    return {
        "name": SUBMIT_TOOL_NAME,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": {
                "proposals": {"type": "array", "items": inline_refs(item_schema)},
                # Not acted on by code: it's for humans and the eval, so a miss can be
                # told apart from "looked at it and decided against it".
                "skipped": {
                    "type": "array",
                    "description": "Resources a tool flagged that you decided NOT to propose, with why.",
                    "items": {"type": "object", "additionalProperties": False,
                              "properties": {"resource_arn": {"type": "string"}, "reason": {"type": "string"}},
                              "required": ["resource_arn", "reason"]},
                },
            },
            "required": ["proposals"],
        },
    }


def clean_skipped(raw: Any, limit: int = 50) -> list[dict]:
    """Keep only well-formed {resource_arn, reason} items, bounded and scrubbed (model output).

    Args:
        raw: The `skipped` value from the model's submit call (anything).
        limit: Maximum number of items to keep.

    Returns:
        A list of {"resource_arn", "reason"} dicts, truncated and with secrets scrubbed.
    """
    out = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and isinstance(item.get("resource_arn"), str) and isinstance(item.get("reason"), str):
            out.append({"resource_arn": item["resource_arn"][:300], "reason": scrub(item["reason"][:500])})
    return out[:limit]


def _tool_result_text(result: Any) -> tuple[str, bool]:
    """Turn an MCP tool result into text for the model.

    Args:
        result: The MCP CallToolResult.

    Returns:
        (text, is_error): the result's text (or its structured content as JSON), truncated to
        MAX_TOOL_RESULT_CHARS, and whether the tool reported an error.
    """
    texts = [getattr(b, "text", "") for b in result.content if getattr(b, "type", "") == "text"]
    text = "\n".join(texts) or json.dumps(result.structured_content or {}, default=str)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + "\n... [truncated]"
    return text, bool(result.is_error)


async def run_tool_loop(*, llm: LLM, agent: str, role: ModelRole, prefix: PromptPrefix,
                        task: str, mcp_client: Any, max_turns: int,
                        submit_name: str = SUBMIT_TOOL_NAME,
                        check_submit: SubmitCheck | None = None) -> AgentResult:
    """Run one agent: model turn, tool calls, repeat until it submits or runs out of turns.

    Each turn the model may call its MCP tools; results go back wrapped as untrusted data. The
    loop ends when the model calls the submit tool and `check_submit` accepts the payload.

    Args:
        llm: The model client (logs every call to the run log).
        agent: Agent name, e.g. "cost" (used in logs, spans and usage).
        role: Model role from config.yaml ("smart" or "fast").
        prefix: The cached part of the prompt: tools, system prompt, context.
        task: The per-run instruction that follows the cached prefix.
        mcp_client: Connected MCP client for this agent's tool server.
        max_turns: Maximum number of model calls.
        submit_name: Name of the tool that ends the loop.
        check_submit: Optional check on the submit payload; returns a problem text to make the
            model retry, or None to accept.

    Returns:
        AgentResult with the submitted proposals (None if it never submitted), the number of
        turns, why it stopped, the tools it called and what it skipped.
    """
    history: list[dict] = []
    calls: list[str] = []
    reminded = False

    for turn in range(1, max_turns + 1):
        # The SDK call blocks; a thread lets parallel agents wait on the API at the same time.
        response = await asyncio.to_thread(llm.call, agent=agent, role=role, prefix=prefix, task=task,
                                           history=history)
        # Append the assistant turn UNCHANGED (it may hold thinking blocks the API expects back).
        history.append({"role": "assistant", "content": response.content})
        # Keep what the model said and submitted in the run log (RunLog scrubs it):
        # without this, a missed finding can't be explained after the fact.
        if getattr(llm, "run_log", None):
            text = "\n".join(getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text")
            submit = [b.input for b in response.content
                      if getattr(b, "type", "") == "tool_use" and b.name == submit_name]
            llm.run_log.event("assistant_turn", agent=agent, turn=turn, text=text[:4000],
                              submit_input=submit[0] if submit else None)

        if response.stop_reason == "refusal":
            return AgentResult(None, turn, "refusal", calls)

        tool_uses = [b for b in response.content if b.type == "tool_use"]
        if not tool_uses:
            if reminded:
                return AgentResult(None, turn, "no_tool_call", calls)
            reminded = True
            history.append({"role": "user", "content": [{"type": "text", "text":
                f"Finish by calling {submit_name}."}]})
            continue

        results, accepted = [], None
        for tu in tool_uses:
            calls.append(tu.name)
            if tu.name == submit_name:
                payload = dict(tu.input or {})
                problem = check_submit(payload) if check_submit else None
                if problem:  # code rejected it: say why and let the model try again
                    log.info("%s: %s rejected by checks", agent, submit_name)
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "is_error": True,
                                    "content": f"Not accepted. Fix these problems and call {submit_name} "
                                               f"again:\n{problem}"})
                else:
                    accepted = payload
                    results.append({"type": "tool_result", "tool_use_id": tu.id, "content": "Received."})
                continue
            started = time.monotonic()
            with tracer.start_as_current_span(f"tool.{tu.name}") as span:
                try:
                    result = await mcp_client.call_tool(tu.name, tu.input or {})
                    text, is_error = _tool_result_text(result)
                except Exception as e:  # a broken tool must not crash the run
                    text, is_error = f"tool failed: {type(e).__name__}: {e}", True
                span.set_attributes({"agent": agent, "tool": tu.name, "turn": turn, "result_chars": len(text),
                                     "is_error": is_error})
            ms = round((time.monotonic() - started) * 1000, 1)
            log.info("%s: tool %s -> %d chars in %.0f ms%s", agent, tu.name, len(text), ms, " (error)" if is_error else "")
            if getattr(llm, "run_log", None):
                llm.run_log.event("tool_call", agent=agent, tool=tu.name, turn=turn, duration_ms=ms,
                                  result_chars=len(text), is_error=is_error, args=tu.input or {})
            results.append({"type": "tool_result", "tool_use_id": tu.id, "is_error": is_error,
                            "content": untrusted_block(f"tool:{tu.name}", text)})

        # All results of this turn go back in ONE message (keeps parallel tool use working).
        history.append({"role": "user", "content": results})
        if accepted is not None:
            return AgentResult(list(accepted.get("proposals", []) or []), turn, "submitted", calls,
                               clean_skipped(accepted.get("skipped")), accepted)

    return AgentResult(None, max_turns, "max_turns", calls)
