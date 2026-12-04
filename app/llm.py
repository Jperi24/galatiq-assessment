"""Optional LLM layer: xAI Grok first, Claude as the fallback, rules if neither is configured.

Configured through environment variables (a `.env` file in the repo root is loaded automatically):

    XAI_API_KEY        Switches Grok on (https://api.x.ai/v1, OpenAI-compatible).
    LLM_BASE_URL       Use another OpenAI-compatible server instead, e.g. a local Ollama at
                       http://localhost:11434/v1 for running with no internet. Also switches it on.
    LLM_MODEL          Model for the above. Default grok-3.
    ANTHROPIC_API_KEY  Switches Claude on. Used when Grok is not configured or a Grok call fails.
    CLAUDE_MODEL       Default claude-sonnet-5-5.

Every call goes through `ask`, which gives the three agent capabilities one shape:
function calling (the model calls the Python tools it is given), structured output (the reply is
constrained to a JSON schema by the provider's API) and self-correction (a reply that fails
validation is sent back to the model with the reason).
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_BASE_URL = "https://api.x.ai/v1"
TIMEOUT_SECONDS = 60
MAX_TOOL_STEPS = 6
COOLDOWN_SECONDS = 300  # how long a provider that refused our key (no credits, bad key) is skipped


class LLMError(Exception):
    """`blocked` marks account-level refusals (bad key, no credits) that will not succeed on retry."""

    def __init__(self, message, blocked=False):
        super().__init__(message)
        self.blocked = blocked


_skip_until = {}  # provider name -> (time it may be tried again, why it was skipped)


def load_env(path=Path(__file__).resolve().parent.parent / ".env"):
    """Read KEY=value lines from .env. Variables already set in the environment win."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))


load_env()


def _config():
    return {"key": os.environ.get("XAI_API_KEY", ""),
            "base_url": os.environ.get("LLM_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            "model": os.environ.get("LLM_MODEL", "grok-3")}


def providers():
    """Configured providers, in the order they are tried."""
    names = []
    if os.environ.get("XAI_API_KEY") or os.environ.get("LLM_BASE_URL"):
        names.append("grok")
    if os.environ.get("ANTHROPIC_API_KEY"):
        names.append("claude")
    return names


def available():
    return bool(providers())


def _model(name):
    if name == "grok":
        return _config()["model"]
    from app import llm_claude

    return llm_claude.model()


def describe():
    """Models in use, leaving out any provider currently skipped for refusing our key."""
    models = [_model(name) for name in providers() if time.time() >= _skip_until.get(name, (0, ""))[0]]
    return {"enabled": bool(providers()), "models": models}


# ---------------------------------------------------------------- schemas and tools
def schema(**properties):
    """JSON schema for a structured reply: an object with exactly these properties, all required."""
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def tool(fn, description, properties):
    """Describe a Python function so the model can call it. `properties` is JSON-schema properties."""
    return {"fn": fn, "name": fn.__name__, "description": description, "parameters": schema(**properties)}


# ---------------------------------------------------------------- Grok / OpenAI-compatible provider
class OpenAIChat:
    """One conversation with an OpenAI-compatible /chat/completions endpoint (xAI Grok by default)."""

    def __init__(self, system, user, reply_schema, tools):
        self.messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        self.reply_schema = reply_schema
        self.tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                        "parameters": t["parameters"]}} for t in tools]

    def send(self):
        """Returns (tool_calls, text); tool_calls is a list of (id, name, arguments dict)."""
        cfg = _config()
        body = {"model": cfg["model"], "messages": self.messages, "temperature": 0,
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "reply", "schema": self.reply_schema, "strict": True}}}
        if self.tools:
            body["tools"] = self.tools
        request = urllib.request.Request(
            cfg["base_url"] + "/chat/completions", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["key"]})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                message = json.loads(response.read())["choices"][0]["message"]
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:500].decode(errors="replace")
            try:
                detail = json.loads(detail).get("error") or detail
                detail = detail.get("message", detail) if isinstance(detail, dict) else detail
            except ValueError:
                pass
            detail = str(detail).split(". ")[0][:160]
            raise LLMError("HTTP %s: %s" % (exc.code, detail), blocked=exc.code in (401, 402, 403))
        except (urllib.error.URLError, OSError, KeyError, IndexError, ValueError) as exc:
            raise LLMError("%s: %s" % (type(exc).__name__, exc))
        raw_calls = message.get("tool_calls") or []
        self.messages.append({"role": "assistant", "content": message.get("content") or "",
                              **({"tool_calls": raw_calls} if raw_calls else {})})
        calls = []
        for call in raw_calls:
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append((call.get("id"), call["function"]["name"], args))
        return calls, message.get("content") or ""

    def add_tool_results(self, results):
        for call_id, result in results:
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, default=str)})

    def add_correction(self, text):
        self.messages.append({"role": "user", "content": text})


def _chat(provider, system, user, reply_schema, tools):
    if provider == "grok":
        return OpenAIChat(system, user, reply_schema, tools)
    from app import llm_claude

    return llm_claude.ClaudeChat(system, user, reply_schema, tools)


# ---------------------------------------------------------------- the agent loop
def _parse_json(content):
    text = (content or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON object in the reply")
    return json.loads(text[start:end + 1])


def _short(value, limit=600):
    text = json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + "…"


def _converse(chat, required, by_name, check, retries, trace):
    attempts, steps = 0, 0
    while True:
        calls, text = chat.send()
        if calls:
            steps += 1
            if steps > MAX_TOOL_STEPS:
                raise LLMError("too many tool calls")
            results = []
            for call_id, name, args in calls:
                try:
                    result = by_name[name](**args)
                except Exception as exc:  # report the failure to the model so it can recover
                    result = {"error": "%s: %s" % (type(exc).__name__, exc)}
                trace.append("TOOL %s(%s) → %s" % (name, ", ".join("%s=%r" % kv for kv in args.items()), _short(result, 200)))
                results.append((call_id, result))
            chat.add_tool_results(results)
            continue
        try:
            answer = _parse_json(text)
            missing = [key for key in required if key not in answer]
            problem = ("missing keys: " + ", ".join(missing)) if missing else (check(answer) if check else None)
        except ValueError as exc:
            answer, problem = None, "not valid JSON (%s)" % exc
        if not problem:
            return answer
        attempts += 1
        if attempts > retries:
            raise LLMError("no usable answer after %d attempts: %s" % (attempts, problem))
        trace.append("RETRY reply rejected (%s); sent back to the model to correct" % problem)
        chat.add_correction("That reply was not usable: %s. Reply again with only a JSON object containing the keys: %s."
                            % (problem, ", ".join(required)))


def ask(system, user, reply_schema, tools=None, check=None, retries=2, log=lambda *a: None):
    """One agent step: returns a dict matching `reply_schema` (build it with `schema(...)`).

    - Function calling: the model may call any of `tools`; results are fed back until it answers.
    - Structured output: the provider constrains the reply to `reply_schema`.
    - Self-correction: a reply that fails `check` (a function returning an error string or None),
      or is somehow malformed, is sent back with the reason, up to `retries` times.
    - Providers are tried in order (Grok, then Claude); if one fails the next takes over.

    What happened is reported through `log` as lines starting LLM / TOOL / RETRY / OUTPUT.
    """
    tools = tools or []
    by_name = {t["name"]: t["fn"] for t in tools}
    names = providers()
    if not names:
        raise LLMError("no LLM configured")
    last_error = None
    for name in names:
        until, why = _skip_until.get(name, (0, ""))
        if time.time() < until:
            last_error = LLMError("%s: %s" % (name, why))
            continue
        trace = []
        try:
            answer = _converse(_chat(name, system, user, reply_schema, tools), reply_schema["required"],
                               by_name, check, retries, trace)
        except LLMError as exc:
            last_error = LLMError("%s: %s" % (name, exc))
            if exc.blocked:  # no point asking again on every call; retry after the cooldown
                _skip_until[name] = (time.time() + COOLDOWN_SECONDS, str(exc))
            continue
        log("LLM %s%s" % (_model(name), " · tools offered: " + ", ".join(by_name) if by_name else ""))
        for line in trace:
            log(line)
        log("OUTPUT " + _short(answer))
        return answer
    raise last_error
