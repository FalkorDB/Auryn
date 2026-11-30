#!/usr/bin/env python3
"""Measure what an agent actually receives from the Auryn MCP server, per tool call.

Launches `python -m auryn mcp` over stdio exactly as Claude Code does (cwd and
CLAUDE_PROJECT_DIR = the repo), sends a list of tool calls, and reports the size of the
text the agent would read for each (`text_chars`), plus the size of `structuredContent`
when the server sends one. Also reports the connect-time overhead: server instructions
and tool-schema sizes.

    probe.py --home <scratch HOME> --repo <repo dir> --calls calls.json [--show]

`calls.json` is a list of `[label, tool, {args}]`. Use a scratch HOME (the graph store
and config live under it), never your real one.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time


class McpSession:
    def __init__(self, repo: str, home: str, python: str):
        env = dict(os.environ) | {"HOME": home, "CLAUDE_PROJECT_DIR": repo}
        env.pop("AURYN_HOME", None)
        self.proc = subprocess.Popen(
            [python, "-m", "auryn", "mcp"], cwd=repo, env=env, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=1,
        )
        self._id = 0
        self.init = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "answer-size-probe", "version": "0"},
        })
        self._notify("notifications/initialized")

    def _notify(self, method: str) -> None:
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("server closed stdout")
            resp = json.loads(line)
            if resp.get("id") == self._id:
                if "error" in resp:
                    raise RuntimeError(json.dumps(resp["error"]))
                return resp["result"]

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--home", required=True)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--calls", required=True)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--show", action="store_true", help="print each answer's text")
    ap.add_argument("--out", help="write the rows as JSON here")
    a = ap.parse_args()

    calls = json.load(open(a.calls))
    s = McpSession(os.path.abspath(a.repo), os.path.abspath(a.home), a.python)
    rows = []
    try:
        tools = s.request("tools/list")["tools"]
        overhead = {
            "instructions_chars": len(s.init.get("instructions") or ""),
            "tool_count": len(tools),
            "tool_schema_chars": len(json.dumps(tools)),
        }
        print(json.dumps(overhead))
        for label, tool, args in calls:
            t0 = time.monotonic()
            res = s.request("tools/call", {"name": tool, "arguments": args})
            secs = round(time.monotonic() - t0, 2)
            text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
            sc = res.get("structuredContent")
            row = {"label": label, "tool": tool, "args": args, "seconds": secs,
                   "is_error": bool(res.get("isError")), "text_chars": len(text),
                   "structured_chars": len(json.dumps(sc)) if sc is not None else 0,
                   "approx_tokens": round(len(text) / 4)}
            rows.append(row | {"text": text})
            print(json.dumps(row))
            if a.show:
                print(text if len(text) < 12000 else text[:12000] + f"\n... [{len(text)} chars]")
                print("-" * 80)
    finally:
        s.close()
    if a.out:
        json.dump({"overhead": overhead, "rows": rows}, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
