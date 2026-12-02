"""Minimal MCP client over Streamable HTTP (JSON-RPC 2.0).

Deliberately dependency-light (httpx only) so it does not break when the MCP
SDK changes. Handles both `application/json` and `text/event-stream` replies
and the `Mcp-Session-Id` header.
"""
from __future__ import annotations

import itertools
import json
import threading
from typing import Any

import httpx

PROTOCOL_VERSION = "2025-06-18"


class MCPError(RuntimeError):
    pass


class MCPHttpClient:
    def __init__(self, url: str, api_key: str, timeout: float = 90.0):
        self.url = url
        self._headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        self._http = httpx.Client(timeout=timeout)
        self._ids = itertools.count(1)  # next() on count is atomic under the GIL
        self._session_id: str | None = None
        self._lock = threading.Lock()
        self._initialized = False
        self.tools: dict[str, dict] = {}

    # -- transport ---------------------------------------------------------
    def _post(self, payload: dict) -> dict | None:
        headers = dict(self._headers)
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        r = self._http.post(self.url, headers=headers, json=payload)
        if r.status_code in (401, 403):
            raise MCPError(f"Meko auth failed ({r.status_code}): check MEKO_API_KEY")
        if r.status_code == 202 or not r.content:
            return None
        r.raise_for_status()
        sid = r.headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        ctype = r.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            return self._parse_sse(r.text, payload.get("id"))
        return r.json()

    @staticmethod
    def _parse_sse(text: str, want_id: Any) -> dict | None:
        data_lines: list[str] = []
        found = None
        for line in text.splitlines() + [""]:
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif line == "" and data_lines:
                try:
                    msg = json.loads("\n".join(data_lines))
                except json.JSONDecodeError:
                    msg = None
                data_lines = []
                if isinstance(msg, dict) and msg.get("id") == want_id:
                    found = msg
        return found

    def _rpc(self, method: str, params: dict | None = None) -> Any:
        rid = next(self._ids)
        msg = self._post({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        if msg is None:
            raise MCPError(f"No response to {method}")
        if "error" in msg:
            raise MCPError(f"{method}: {msg['error']}")
        return msg.get("result")

    # -- protocol ----------------------------------------------------------
    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self._rpc("initialize", {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "tripwire", "version": "0.1.0"},
            })
            self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            res = self._rpc("tools/list")
            self.tools = {t["name"]: t for t in (res or {}).get("tools", [])}
            self._initialized = True

    def call_tool(self, name: str, arguments: dict) -> Any:
        self.initialize()  # setup is locked; calls run concurrently (httpx.Client is thread-safe)
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        return self._unwrap(res)

    @staticmethod
    def _unwrap(res: Any) -> Any:
        """MCP tool results arrive as content blocks; Meko returns JSON text."""
        if not isinstance(res, dict):
            return res
        if res.get("structuredContent") is not None:
            out = res["structuredContent"]
            # FastMCP wraps non-object returns as {"result": ...}
            if isinstance(out, dict) and set(out) == {"result"}:
                out = out["result"]
            if isinstance(out, str):  # Meko tools return JSON text
                try:
                    out = json.loads(out)
                except json.JSONDecodeError:
                    pass
            return out
        texts = [c.get("text", "") for c in res.get("content", []) if c.get("type") == "text"]
        joined = "\n".join(texts)
        try:
            out = json.loads(joined)
        except (json.JSONDecodeError, TypeError):
            out = joined
        if res.get("isError") and not (isinstance(out, dict) and "error" in out):
            out = {"error": "tool_error", "detail": out}
        return out
