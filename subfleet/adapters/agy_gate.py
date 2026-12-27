#!/usr/bin/python3 -I
"""The question that agy asks before EVERY tool call (a PreToolUse hook for all tools). argv: FOLDER LOGFILE.

Allowed: read_file of a file inside FOLDER (links resolved, not .agents), and finish. Everything else is refused, unknown
names and arguments included. It never grants anything itself: {} leaves the call to agy's normal rules. The log holds
names, step number, argument names and the decision; no contents and no paths. It runs as a file of its own, outside the
package, so it imports the standard library only.
"""
import json
import os
import re
import sys


def decide(d, folder):
    t = d.get("toolCall"); t = t if isinstance(t, dict) else {}
    name, args = t.get("name"), t.get("args")
    if name == "finish": return True, "finish"
    if name != "read_file": return False, "tool not allowed"
    if not isinstance(args, dict): return False, "no arguments"
    key = lambda k: k.lower().replace("_", "")
    paths = [v for k, v in args.items() if key(k) in ("path", "absolutepath", "filepath")]
    for k, v in args.items():
        if key(k) in ("path", "absolutepath", "filepath"): continue
        if key(k) == "endline" and v is None: continue
        if key(k) not in ("startline", "endline", "byteoffset") or type(v) is not int or v < 0: return False, "an unknown argument"
    if len(paths) != 1 or not isinstance(paths[0], str) or not paths[0].startswith("/"): return False, "no single absolute path"
    top, real = os.path.realpath(folder), os.path.realpath(paths[0])
    if not real.startswith(top + "/"): return False, "outside the folder"
    if (real[len(top) + 1:].split("/")[0]).lower() == ".agents": return False, "the check's own files"
    return True, "inside the folder"


def clean(v): return re.sub(r"[^A-Za-z0-9 ._()-]", "?", str(v))[:80]


def gate_main():
    ok, why, line = False, "unreadable question", {}
    try:
        d = json.load(sys.stdin); ok, why = decide(d, sys.argv[1]); t = d.get("toolCall") or {}
        line = {"step": d.get("stepIdx") if isinstance(d.get("stepIdx"), int) else None, "tool": clean(t.get("name")), "model": clean(d.get("modelName")), "args": sorted(clean(k) for k in t["args"]) if isinstance(t.get("args"), dict) else None}
    except Exception: ok = False
    try:
        with open(sys.argv[2], "a") as f: f.write(json.dumps({**line, "allowed": ok, "why": why}) + "\n")
    except Exception: ok, why = False, "the check can't write its log"
    print(json.dumps({} if ok else {"decision": "deny", "reason": f"SUBFLEET-GATE: Refused ({why}). This job may only read files in its own folder with read_file."}))

if __name__ == "__main__":
    gate_main()
