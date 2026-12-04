"""Claude provider for app.llm, using the official Anthropic SDK. Reads ANTHROPIC_API_KEY."""
import json
import os

import anthropic

from app.llm import LLMError

DEFAULT_MODEL = "claude-sonnet-5-5"
TIMEOUT_SECONDS = 120.0


def model():
    return os.environ.get("CLAUDE_MODEL", DEFAULT_MODEL)


class ClaudeChat:
    """One conversation with Claude: send, feed back tool results or a correction, send again."""

    def __init__(self, system, user, reply_schema, tools):
        self.client = anthropic.Anthropic(timeout=TIMEOUT_SECONDS)
        self.system = system
        self.messages = [{"role": "user", "content": user}]
        self.reply_schema = reply_schema
        # strict: tool arguments are guaranteed to match the schema
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"],
                       "strict": True} for t in tools]

    def send(self):
        """Returns (tool_calls, text); tool_calls is a list of (id, name, arguments dict)."""
        request = {"model": model(), "max_tokens": 16000, "system": self.system, "messages": self.messages,
                   # Structured output: the final reply is constrained to this JSON schema.
                   "output_config": {"format": {"type": "json_schema", "schema": self.reply_schema}},
                   # If a safety classifier declines the request, the API re-runs it on a fallback model.
                   "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        if self.tools:
            request["tools"] = self.tools
        try:
            response = self.client.beta.messages.create(**request)
        except anthropic.AuthenticationError as exc:
            raise LLMError("Claude rejected the API key: %s" % exc.message, blocked=True)
        except anthropic.PermissionDeniedError as exc:
            raise LLMError("Claude key lacks permission: %s" % exc.message, blocked=True)
        except anthropic.NotFoundError as exc:
            raise LLMError("Claude model %s not found: %s" % (model(), exc.message))
        except anthropic.RateLimitError as exc:
            raise LLMError("Claude rate limit: %s" % exc.message)
        except anthropic.APIStatusError as exc:
            raise LLMError("Claude HTTP %s: %s" % (exc.status_code, exc.message))
        except anthropic.APIConnectionError as exc:
            raise LLMError("Cannot reach Claude: %s" % exc)
        if response.stop_reason == "refusal":
            raise LLMError("Claude declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError("Claude's reply was cut off at max_tokens")
        self.messages.append({"role": "assistant", "content": response.content})
        calls = [(block.id, block.name, block.input) for block in response.content if block.type == "tool_use"]
        text = "".join(block.text for block in response.content if block.type == "text")
        return calls, text

    def add_tool_results(self, results):
        """results: list of (tool_call_id, result). All results go back in one user message."""
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call_id, "content": json.dumps(result, default=str)}
            for call_id, result in results]})

    def add_correction(self, text):
        self.messages.append({"role": "user", "content": text})
