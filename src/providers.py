"""Pluggable LLM providers for Local AI Code Agent.

A provider converts a provider-neutral message history + tool schemas into a
backend API call and returns a normalized assistant message:

    {"role": "assistant",
     "content": "<text>",
     "tool_calls": [
        {"id": "<id>", "function": {"name": "<name>", "arguments": {<dict>}}}
     ]}

Neutral history message shapes understood by every provider:
    {"role": "system",    "content": str}
    {"role": "user",      "content": str}
    {"role": "assistant", "content": str, "tool_calls": [ ... ] }   # optional
    {"role": "tool",      "tool_name": str, "tool_call_id": str, "content": str}

Tool schemas use the OpenAI/Ollama function shape:
    {"type": "function", "function": {"name", "description", "parameters": {...}}}

Supported backends:
  * OllamaProvider    - local models via Ollama (default, no key required)
  * OpenAIProvider    - any OpenAI-compatible Chat Completions endpoint
                        (OpenAI, OpenRouter, Groq, Together, DeepSeek, Mistral,
                         LM Studio, vLLM, llama.cpp server, ...)
  * AnthropicProvider - Anthropic Messages API (Claude)
"""
from __future__ import annotations

import http.client
import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class AgentError(Exception):
    pass


class BadToolCallError(AgentError):
    """Ollama could not parse the tool call the model wrote. Retrying usually works.

    Ollama reports it two ways: HTTP 500 before any output, or an `{"error": ...}` line inside a
    stream that already started (HTTP 200)."""

    @property
    def truncated(self) -> bool:
        """The model stopped in the middle of the call, rather than writing bad escapes."""
        text = str(self).lower()
        return "unexpected end of json" in text or "unexpected eof" in text


# Model-name fragments that indicate the model can accept images (vision).
_VISION_PATTERNS = (
    "llava", "vision", "-vl", "vl-", "vl:", "bakllava", "moondream", "minicpm-v",
    "gpt-4o", "4o-", "gpt-4.1", "o4-", "chatgpt-4o", "pixtral", "gemini",
    "claude-3", "claude-4", "claude-opus", "claude-sonnet", "claude-haiku",
    "internvl", "cogvlm", "phi-3-vision", "phi-3.5-vision", "phi-4-multimodal",
    "granite-vision", "mistral-small-3", "qwen2-vl", "qwen2.5-vl", "qwen-vl",
)


def model_is_vision(model: str) -> bool:
    """Best-effort guess from the model name whether it can read images."""
    m = (model or "").lower()
    return any(p in m for p in _VISION_PATTERNS)


def _http_json(url: str, payload=None, headers=None, timeout: int = 180, method=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            return raw
    except HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:4000]
        raise AgentError(f"HTTP {e.code} from {url}: {detail}") from e
    except (URLError, TimeoutError, OSError) as e:
        raise AgentError(f"Request to {url} failed: {e}") from e


def model_size_billions(model: str) -> float:
    """Parameter count from a model name such as gpt-oss:120b or qwen3-30b-a3b (0 when unknown)."""
    sizes = [float(x) for x in re.findall(r"(?<![0-9A-Za-z.])(\d+(?:\.\d+)?)\s*[bB](?![a-z])", model or "")]
    return sizes[0] if sizes else 0.0


class BaseProvider:
    name = "base"
    requires_key = False

    def __init__(self, config: dict):
        self.config = config
        self.temperature = float(config.get("temperature", 0.1))
        self.max_tokens = int(config.get("max_tokens", 1024))

    def models(self) -> list[str]:
        raise NotImplementedError

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Ollama
# --------------------------------------------------------------------------- #
def _json_complete(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except (ValueError, TypeError):
        return False


class OllamaProvider(BaseProvider):
    name = "ollama"
    requires_key = False

    def __init__(self, config: dict):
        super().__init__(config)
        self.base_url = config.get("ollama_url", "http://localhost:11434").rstrip("/")
        self.num_ctx = int(config.get("num_ctx", 12288))
        self._cfg_ctx = self.num_ctx
        self.last_prompt_tokens = None  # what Ollama says the last prompt really cost
        self.on_progress = None  # optional callback(chars_generated_so_far)

    def models(self) -> list[str]:
        raw = _http_json(self.base_url + "/api/tags",
                         headers={"Content-Type": "application/json"}, timeout=10)
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return []
        return [m.get("name", "") for m in data.get("models", []) if m.get("name")]

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        payload = {
            "model": model,
            "messages": self._to_wire(messages),
            "tools": tools,
            "stream": True,
            "keep_alive": "10m",
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.context_for(model),
                "num_predict": self.output_tokens_for(model),  # room for whole files in write_file
            },
        }
        # Stream so the socket timeout applies per chunk, not to the whole reply:
        # a slow GPU can take minutes to write a large file, which used to time out.
        body = json.dumps(payload).encode("utf-8")
        for attempt in range(2):
            got = self._stream_once(body)
            text_parts, tool_call_parts, thinking, done, done_reason, saw_any = got
            if done or tool_call_parts:
                break
            # No `done` chunk: Ollama (or the SSH tunnel to it) dropped the stream mid-reply.
            # A partial reply must not be treated as complete; retry the request once.
            if self.on_progress:
                self.on_progress(0)
            time.sleep(1.5)
        else:
            raise AgentError("The connection to Ollama dropped before the reply finished (twice). "
                             "If Ollama runs on another machine through a tunnel, check the tunnel "
                             "is up (curl http://localhost:11434/api/version) and try again.")
        streamed_text = "".join(text_parts)
        if (not tool_call_parts and not streamed_text.strip() and thinking.strip()
                and "think" not in payload):
            # qwen3 & co. sometimes spend the whole turn thinking and stop (done_reason "stop")
            # with no answer and no tool call; nudging just repeats it. The same turn with
            # thinking switched off answers. Models that can't switch it off (gpt-oss) 400 here.
            try:
                # qwen3 answers when thinking is switched off. gpt-oss cannot switch it off and, without
                # its reasoning, forgets the task and greets the user instead, so it just gets another try.
                retry_payload = payload if "gpt-oss" in (model or "").lower() else dict(payload, think=False)
                retry = self._stream_once(json.dumps(retry_payload).encode("utf-8"))
            except AgentError:
                retry = None
            if retry and (retry[1] or "".join(retry[0]).strip()):
                text_parts, tool_call_parts, _, done, done_reason, saw_any = retry
                streamed_text = "".join(text_parts)

        tool_calls = []
        for index in sorted(tool_call_parts):
            part = tool_call_parts[index]
            if part["argument_fragments"]:
                raw_args = "".join(part["argument_fragments"])
                try:
                    args = json.loads(raw_args)
                except json.JSONDecodeError as exc:
                    raise AgentError(
                        f"Ollama returned invalid JSON arguments for tool "
                        f"{part['name'] or '(unknown)'}: {exc}"
                    ) from exc
            else:
                args = part["arguments"]

            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise AgentError(
                    f"Ollama returned non-object arguments for tool "
                    f"{part['name'] or '(unknown)'}."
                )
            if not part["name"]:
                raise AgentError("Ollama returned a tool call without a function name.")

            tool_calls.append({
                "id": part["id"],
                "function": {"name": part["name"], "arguments": args},
            })

        out = self._normalize({"role": "assistant", "content": streamed_text, "tool_calls": tool_calls})
        out["thinking"] = thinking
        out["done_reason"] = done_reason
        return out

    def context_for(self, model):
        """Context window for `model`. The shipped default (12288) means "pick by model size": a 120B model
        on a big machine needs room to hold the files it reads, while small GPUs keep the small window."""
        if self.num_ctx != self._cfg_ctx:      # changed at runtime (garbled-output recovery): honour it
            return self.num_ctx
        if self._cfg_ctx == 12288:
            size = model_size_billions(model)
            return 65536 if size >= 60 else 24576 if size >= 20 else 12288
        return self.num_ctx

    def output_tokens_for(self, model):
        if self.max_tokens <= 4096 and self.context_for(model) >= 24576:
            return 8192                        # big models think a lot and write whole files
        return max(4096, self.max_tokens)

    def _stream_once(self, body: bytes):
        req = Request(self.base_url + "/api/chat", data=body, headers={"Content-Type": "application/json"})
        text_parts, think_parts, tool_call_parts = [], [], {}
        saw_any, done, done_reason, n_chars, checked_at = False, False, "", 0, 0
        try:
            with urlopen(req, timeout=600) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    saw_any = True
                    if chunk.get("error"):
                        problem = f"Ollama error: {chunk['error']}"
                        if "error parsing tool call" in problem:
                            raise BadToolCallError(problem)
                        raise AgentError(problem)
                    msg = chunk.get("message") or {}
                    piece = msg.get("content") or ""
                    text_parts.append(piece)
                    # Thinking models (qwen3, gpt-oss) stream reasoning in a separate field.
                    think = msg.get("thinking") or ""
                    think_parts.append(think)
                    n_chars += len(piece) + len(think)
                    for tc in msg.get("tool_calls") or []:
                        fn = tc.get("function") or {}
                        # Ollama sends each COMPLETE call in its own chunk, with the index inside
                        # `function`. Keying on the position within the chunk (always 0) merged
                        # write_file + run_command into one corrupted call.
                        index = fn.get("index", tc.get("index"))
                        args = fn.get("arguments")
                        if index is None:
                            # No index: a string fragment continues the previous call while that
                            # call's JSON is still incomplete; anything else is a new call.
                            last = tool_call_parts.get(len(tool_call_parts) - 1)
                            continuing = (last is not None and isinstance(args, str)
                                          and last["argument_fragments"]
                                          and not _json_complete("".join(last["argument_fragments"])))
                            index = len(tool_call_parts) - (1 if continuing else 0)
                        part = tool_call_parts.setdefault(index, {
                            "id": "", "name": "", "arguments": None, "argument_fragments": []})
                        if tc.get("id"):
                            part["id"] = tc["id"]
                        if fn.get("name"):
                            part["name"] = fn["name"]
                        if isinstance(args, str):
                            part["argument_fragments"].append(args)
                        elif isinstance(args, dict):
                            if part["arguments"] is None:
                                part["arguments"] = {}
                            if not isinstance(part["arguments"], dict):
                                raise AgentError("Ollama mixed string and object tool arguments.")
                            part["arguments"].update(args)
                    if self.on_progress:
                        self.on_progress(n_chars)
                    # Abort symbol-soup early instead of generating thousands of junk tokens.
                    text_len = sum(len(t) for t in text_parts)
                    if text_len >= 160 and text_len - checked_at >= 160:
                        checked_at = text_len
                        from agent_support import looks_garbled
                        if not tool_call_parts and looks_garbled("".join(text_parts)):
                            done, done_reason = True, "garbled"
                            break
                    if chunk.get("done"):
                        done, done_reason = True, chunk.get("done_reason") or "stop"
                        self.last_prompt_tokens = chunk.get("prompt_eval_count")
                        break
        except HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:2000]
            if e.code == 400 and "does not support tools" in detail:
                raise AgentError("This model cannot call tools, so it cannot work as an agent. Pick a "
                                 "tool-capable model (qwen2.5-coder, qwen3, llama3.1, gpt-oss).") from e
            if e.code == 500 and "error parsing tool call" in detail:
                raise BadToolCallError(f"HTTP {e.code} from Ollama: {detail}") from e
            raise AgentError(f"HTTP {e.code} from Ollama: {detail}") from e
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            raise AgentError(f"Request to Ollama failed: {e}. Is Ollama running (ollama serve), "
                             "or is the tunnel to it up?") from e
        return text_parts, tool_call_parts, "".join(think_parts), done, done_reason, saw_any

    def reload(self, model: str) -> None:
        """Unload the model so the next request loads it fresh. Fixes Ollama's
        corrupted-GPU-state bug (output turns into symbol soup like ')'D5C2E,D594%')."""
        try:
            _http_json(self.base_url + "/api/generate", {"model": model, "keep_alive": 0},
                       headers={"Content-Type": "application/json"}, timeout=60)
        except AgentError:
            pass

    @staticmethod
    def _to_wire(messages: list[dict]) -> list[dict]:
        # Ollama /api/chat wants images as a list of raw base64 strings on the message.
        out = []
        for m in messages:
            if m.get("role") == "user" and m.get("images"):
                wm = {"role": "user", "content": m.get("content", ""),
                      "images": [img["data"] for img in m["images"] if img.get("data")]}
                out.append(wm)
            else:
                out.append({k: v for k, v in m.items() if k != "images" and not k.startswith("_")})
        return out

    @staticmethod
    def _normalize(message: dict) -> dict:
        calls = []
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function", {})
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError as exc:
                    raise AgentError(
                        f"Invalid JSON arguments for tool {fn.get('name', '(unknown)')}: {exc}"
                    ) from exc
            if args is None:
                args = {}
            if not isinstance(args, dict):
                raise AgentError(
                    f"Arguments for tool {fn.get('name', '(unknown)')} must be a JSON object."
                )
            calls.append({"id": tc.get("id", ""),
                          "function": {"name": fn.get("name", ""), "arguments": args}})
        return {"role": "assistant", "content": message.get("content", ""),
                "tool_calls": calls}


# --------------------------------------------------------------------------- #
# OpenAI-compatible Chat Completions
# --------------------------------------------------------------------------- #
class OpenAIProvider(BaseProvider):
    name = "openai"
    requires_key = True

    def __init__(self, config: dict):
        super().__init__(config)
        self.base_url = config.get("openai_base_url", "https://api.openai.com/v1").rstrip("/")
        self.api_key = config.get("openai_api_key", "").strip()

    def _headers(self):
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = "Bearer " + self.api_key
        return h

    def models(self) -> list[str]:
        try:
            raw = _http_json(self.base_url + "/models", headers=self._headers(), timeout=15)
            data = json.loads(raw) if raw else {}
            ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
            return sorted(ids)
        except AgentError:
            return []

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        payload = {
            "model": model,
            "messages": self._to_wire(messages),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        raw = _http_json(self.base_url + "/chat/completions", payload,
                         headers=self._headers(), timeout=300)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise AgentError(f"Invalid JSON from OpenAI endpoint: {e}") from e
        choices = data.get("choices") or []
        if not choices:
            raise AgentError(f"OpenAI endpoint returned no choices: {str(data)[:500]}")
        return self._normalize(choices[0].get("message", {}))

    @staticmethod
    def _to_wire(messages: list[dict]) -> list[dict]:
        out = []
        for m in messages:
            role = m.get("role")
            if role == "tool":
                out.append({"role": "tool",
                            "tool_call_id": m.get("tool_call_id", m.get("tool_name", "")),
                            "content": m.get("content", "")})
            elif role == "assistant":
                entry = {"role": "assistant", "content": m.get("content") or ""}
                calls = m.get("tool_calls") or []
                if calls:
                    entry["tool_calls"] = [
                        {"id": c.get("id") or f"call_{i}", "type": "function",
                         "function": {"name": c["function"]["name"],
                                      "arguments": json.dumps(c["function"].get("arguments", {}))}}
                        for i, c in enumerate(calls)
                    ]
                out.append(entry)
            elif role == "user" and m.get("images"):
                parts = [{"type": "text", "text": m.get("content", "")}]
                for img in m["images"]:
                    media = img.get("media_type", "image/png")
                    parts.append({"type": "image_url",
                                  "image_url": {"url": f"data:{media};base64,{img['data']}"}})
                out.append({"role": "user", "content": parts})
            else:
                out.append({"role": role, "content": m.get("content", "")})
        return out

    @staticmethod
    def _normalize(message: dict) -> dict:
        calls = []
        for tc in message.get("tool_calls") or []:
            fn = tc.get("function", {})
            args = fn.get("arguments", "{}")
            if isinstance(args, str):
                try:
                    args = json.loads(args or "{}")
                except json.JSONDecodeError:
                    args = {}
            calls.append({"id": tc.get("id", ""),
                          "function": {"name": fn.get("name", ""), "arguments": args}})
        return {"role": "assistant", "content": message.get("content") or "",
                "tool_calls": calls}


# --------------------------------------------------------------------------- #
# Anthropic Messages
# --------------------------------------------------------------------------- #
class AnthropicProvider(BaseProvider):
    name = "anthropic"
    requires_key = True

    def __init__(self, config: dict):
        super().__init__(config)
        self.base_url = config.get("anthropic_base_url", "https://api.anthropic.com").rstrip("/")
        self.api_key = config.get("anthropic_api_key", "").strip()

    def _headers(self):
        return {"Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01"}

    def models(self) -> list[str]:
        from config import ANTHROPIC_MODEL_SUGGESTIONS
        try:
            raw = _http_json(self.base_url + "/v1/models", headers=self._headers(), timeout=15)
            data = json.loads(raw) if raw else {}
            ids = [m.get("id", "") for m in data.get("data", []) if m.get("id")]
            return ids or list(ANTHROPIC_MODEL_SUGGESTIONS)
        except AgentError:
            return list(ANTHROPIC_MODEL_SUGGESTIONS)

    @staticmethod
    def _to_wire_tools(tools: list[dict]) -> list[dict]:
        out = []
        for t in tools:
            fn = t.get("function", {})
            out.append({"name": fn.get("name", ""),
                        "description": fn.get("description", ""),
                        "input_schema": fn.get("parameters", {"type": "object", "properties": {}})})
        return out

    @staticmethod
    def _to_wire_messages(messages: list[dict]):
        system_text = ""
        wire: list[dict] = []
        pending_tool_results: list[dict] = []

        def flush_tool_results():
            nonlocal pending_tool_results
            if pending_tool_results:
                wire.append({"role": "user", "content": pending_tool_results})
                pending_tool_results = []

        for m in messages:
            role = m.get("role")
            if role == "system":
                system_text += (("\n" if system_text else "") + (m.get("content") or ""))
            elif role == "user":
                flush_tool_results()
                # The API rejects empty text blocks (an image sent with no words did that).
                text = m.get("content") or ""
                content = [{"type": "text", "text": text}] if text.strip() else []
                for img in m.get("images") or []:
                    content.append({"type": "image", "source": {
                        "type": "base64", "media_type": img.get("media_type", "image/png"),
                        "data": img["data"]}})
                wire.append({"role": "user", "content": content or [{"type": "text", "text": "(empty message)"}]})
            elif role == "assistant":
                flush_tool_results()
                calls = m.get("tool_calls") or []
                raw = m.get("_anthropic_content")
                # Replay Claude's own content blocks unchanged (thinking blocks included):
                # current models always think and expect those blocks back as they were.
                if raw and [b.get("id") for b in raw if b.get("type") == "tool_use"] == \
                        [c.get("id") for c in calls]:
                    wire.append({"role": "assistant", "content": raw})
                    continue
                blocks = []
                text = m.get("content") or ""
                if text.strip():
                    blocks.append({"type": "text", "text": text})
                for i, c in enumerate(m.get("tool_calls") or []):
                    blocks.append({"type": "tool_use",
                                   "id": c.get("id") or f"call_{i}",
                                   "name": c["function"]["name"],
                                   "input": c["function"].get("arguments", {})})
                if not blocks:
                    blocks = [{"type": "text", "text": "(no reply)"}]
                wire.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                pending_tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": m.get("tool_call_id", m.get("tool_name", "")),
                    "content": m.get("content") or "(no output)",
                })
        flush_tool_results()
        return system_text, wire

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        system_text, wire = self._to_wire_messages(messages)
        # No `temperature`: current Claude models (Opus 5.5/5, Fable, Sonnet 5.5, Haiku 5.5) reject
        # it with HTTP 400. Thinking is always on for them, so leave room for it in max_tokens
        # (16000 keeps a non-streaming request comfortably under the timeout).
        payload = {
            "model": model,
            "system": system_text,
            "messages": wire,
            "max_tokens": max(self.max_tokens, 16000),
        }
        if tools:
            payload["tools"] = self._to_wire_tools(tools)
        raw = _http_json(self.base_url + "/v1/messages", payload,
                         headers=self._headers(), timeout=600)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            raise AgentError(f"Invalid JSON from Anthropic endpoint: {e}") from e
        if data.get("type") == "error":
            raise AgentError(f"Anthropic error: {data.get('error')}")
        text_parts, calls = [], []
        for i, block in enumerate(data.get("content") or []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                calls.append({"id": block.get("id", f"call_{i}"),
                              "function": {"name": block.get("name", ""),
                                           "arguments": block.get("input", {})}})
        stop = data.get("stop_reason") or ""
        if stop == "refusal":
            details = data.get("stop_details") or {}
            raise AgentError("Claude declined this request (safety refusal"
                             + (f", category: {details.get('category')}" if details.get("category") else "")
                             + "). Rephrase the task or pick another model.")
        return {"role": "assistant", "content": "".join(text_parts), "tool_calls": calls,
                "thinking": "".join(b.get("thinking") or "" for b in data.get("content") or []
                                    if b.get("type") == "thinking"),
                "done_reason": "length" if stop == "max_tokens" else (stop or "stop"),
                "_anthropic_content": data.get("content") or []}


# ---------------------------------------------------------------------------
# TeamEmpire DGX Agent
# ---------------------------------------------------------------------------

class DGXAgentProvider(BaseProvider):
    """Connect to the hosted TeamEmpire Forge agent."""

    name = "dgx"
    requires_key = True
    endpoint = "https://voice-api.teamempire.org/v1/agents/forge/respond"

    def __init__(self, config: dict):
        super().__init__(config)
        import secrets_store
        self.api_key = secrets_store.get("dgx_api_key").strip()

    def models(self) -> list[str]:
        return ["forge"] if self.api_key else []

    def chat(self, model: str, messages: list[dict], tools: list[dict]) -> dict:
        if not self.api_key:
            raise AgentError(
                "DGX Agent API key is missing. Add it in Settings."
            )

        # The DGX full_agent service manages its own tools and execution.
        # Send the latest user message; its response is plain text in "reply".
        user_messages = [
            m.get("content", "")
            for m in messages
            if m.get("role") == "user"
        ]
        if not user_messages:
            raise AgentError("There is no user message to send to DGX.")

        message = user_messages[-1]
        if not isinstance(message, str):
            message = str(message)

        raw = _http_json(
            self.endpoint,
            {"message": message},
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.api_key,
                "User-Agent": "curl/8.7.1",
            },
            timeout=600,
        )

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AgentError(f"DGX returned invalid JSON: {exc}") from exc

        if data.get("error"):
            raise AgentError(f"DGX Agent error: {data['error']}")

        reply = data.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            raise AgentError(
                f"DGX returned no reply: {str(data)[:500]}"
            )

        return {
            "role": "assistant",
            "content": reply,
            "tool_calls": [],
        }


PROVIDERS = {
    "ollama": OllamaProvider,
    "openai": OpenAIProvider,
    "anthropic": AnthropicProvider,
    "dgx": DGXAgentProvider,
}


def build_provider(config: dict) -> BaseProvider:
    name = config.get("provider", "ollama")
    cls = PROVIDERS.get(name, OllamaProvider)
    return cls(config)


def active_model(config: dict) -> str:
    return {
        "ollama": config.get("ollama_model", ""),
        "openai": config.get("openai_model", ""),
        "anthropic": config.get("anthropic_model", ""),
        "dgx": "forge",
    }.get(config.get("provider", "ollama"), "")
