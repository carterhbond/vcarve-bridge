"""End-to-end MCP test: design the herb stripper over stdio and queue it.

Run:  python tests/test_herb_stripper.py [bridge_dir]
Uses a temp bridge dir unless one is given.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
bridge = sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="vcb_")
env = dict(os.environ, VCARVE_BRIDGE_DIR=bridge)
proc = subprocess.Popen([sys.executable, str(ROOT / "server" / "vcarve_mcp.py")], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, text=True, env=env)
_id = 0


def rpc(method, params=None, notify=False):
    global _id
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if not notify:
        _id += 1
        msg["id"] = _id
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()
    if notify:
        return None
    return json.loads(proc.stdout.readline())


def call(_tool, **args):
    r = rpc("tools/call", {"name": _tool, "arguments": args})["result"]
    text = r["content"][0]["text"]
    if r.get("isError"):
        raise SystemExit(f"{_tool} failed: {text}")
    return text


init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}})
assert init["result"]["serverInfo"]["name"] == "vcarve"
rpc("notifications/initialized", notify=True)
tools = [t["name"] for t in rpc("tools/list")["result"]["tools"]]
print(len(tools), "tools")

print(call("vcarve_new_project", name="Herb Stripper", width=8, height=3.5, thickness=0.5))
print(call("vcarve_add_rectangle", layer="Outline", x=0.5, y=0.625, width=7, height=2.25, corner_radius=0.5))
diams = [3 / 16 + i / 16 for i in range(8)]
x, holes = 1.30, []
for d in diams:
    holes.append({"cx": round(x + d / 2, 5), "cy": 1.75, "diameter": d})
    x += d + 0.35
holes.append({"cx": 0.9, "cy": 1.75, "diameter": 0.25})
print(call("vcarve_add_circle", layer="Holes", circles=holes))
print(call("vcarve_add_profile_toolpath", name="Holes", layer="Holes", side="inside", cut_depth=0.52, tool="1/8 flat"))
print(call("vcarve_add_profile_toolpath", name="Outline", layer="Outline", side="outside", cut_depth=0.52, tool="1/8 flat",
           tabs={"count": 4, "length": 0.25, "thickness": 0.1}))
report = call("vcarve_get_project")
print(report)
assert "Errors: none" in report, report
print(call("vcarve_preview"))
print(call("vcarve_queue_job"))
spec = (Path(bridge) / "job.lua").read_text()
assert "InsertToolpathTabAtPoint" not in spec and "tabs = {" in spec
print("--- job.lua head ---")
print("\n".join(spec.splitlines()[:30]))
proc.stdin.close()
proc.wait(timeout=5)
print("OK, bridge dir:", bridge)
