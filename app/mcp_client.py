"""MCP client used by the Pay and Reject nodes to reach the payments MCP server.

Starts `python -m app.mcp_server` as a child process on first use, performs the MCP handshake,
and keeps the session open. Point MCP_SERVER_COMMAND at a different command to use a real
payments server instead of the bundled mock.
"""
import atexit
import json
import os
import shlex
import subprocess
import sys
import threading

from app import tools

PROTOCOL_VERSION = "2025-06-18"


class MCPError(Exception):
    pass


class Session:
    def __init__(self, db_path):
        self.db_path = db_path
        command = shlex.split(os.environ["MCP_SERVER_COMMAND"]) if os.environ.get("MCP_SERVER_COMMAND") \
            else [sys.executable, "-m", "app.mcp_server"]
        self.process = subprocess.Popen(
            command, cwd=str(tools.ROOT), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            universal_newlines=True, bufsize=1, env={**os.environ, "INVOICE_DB": str(db_path)})
        self.next_id = 0
        self.server = self.request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                  "clientInfo": {"name": "invoice-flow", "version": "1.0.0"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _send(self, message):
        try:
            self.process.stdin.write(json.dumps(message) + "\n")
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise MCPError("MCP server is not running: %s" % exc)

    def request(self, method, params=None):
        self.next_id += 1
        request_id = self.next_id
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise MCPError("MCP server closed the connection")
            message = json.loads(line)
            if message.get("id") != request_id:
                continue  # a notification or a stale reply
            if "error" in message:
                raise MCPError(message["error"].get("message", "MCP error"))
            return message["result"]

    def alive(self):
        return self.process.poll() is None

    def close(self):
        if self.alive():
            self.process.terminate()


_lock = threading.Lock()
_session = None


def _get_session():
    global _session
    if _session is None or not _session.alive() or _session.db_path != tools.DB_PATH:
        if _session is not None:
            _session.close()
        _session = Session(tools.DB_PATH)
    return _session


@atexit.register
def close():
    global _session
    if _session is not None:
        _session.close()
        _session = None


def list_tools():
    with _lock:
        return _get_session().request("tools/list")["tools"]


def call_tool(name, arguments, log=lambda *a: None):
    """Call a tool on the MCP server and return its result. Raises MCPError if the tool fails."""
    arguments = {key: value for key, value in arguments.items() if value is not None}
    with _lock:
        result = _get_session().request("tools/call", {"name": name, "arguments": arguments})
    text = "".join(block.get("text", "") for block in result.get("content", []) if block.get("type") == "text")
    if result.get("isError"):
        log("MCP %s failed: %s" % (name, text))
        raise MCPError("%s: %s" % (name, text))
    payload = result.get("structuredContent")
    if payload is None:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {"text": text}
    log("MCP %s(%s) → %s" % (name, ", ".join("%s=%r" % (k, v if not isinstance(v, str) or len(v) < 60 else v[:57] + "…")
                                                for k, v in arguments.items()), json.dumps(payload)))
    return payload
