"""What Google's Antigravity program (agy) reported about one reading job, and whether its answer counts.

agy exits 0 and says SUCCESS even when an action was refused, a file was never read or a read was cut short. So the
answer counts only if every step of the stream is known, was put to `agy_gate` and agrees with its log.
"""
from __future__ import annotations

import json
import math
import os
import re
from decimal import Decimal

from . import agy_gate

CAP, CAP_LINES = 45_000, 800    # what one read surely delivers: the program stops at 46,080 bytes without a word


class Unclear(Exception): pass


# ---------------------------------------------------------------- reading JSON strictly

def strict(text):
    """JSON without duplicate keys, NaN, infinite numbers, or numbers that Python would round."""
    def pairs(p):
        if len({k for k, _ in p}) != len(p): raise Unclear("a key stands twice")
        return dict(p)
    def no(_): raise Unclear("a number that isn't one")
    def real(t):
        v = float(t)
        d = Decimal(t)
        if not math.isfinite(v) or Decimal(repr(v)) != d or d == d.to_integral_value() and d != Decimal(v): no(t)
        return v
    return json.loads(text, object_pairs_hook=pairs, parse_constant=no, parse_float=real)


DENIED = re.compile(r"permission denied|permission check failed|denied permission|denied by pre-tool hook|operation not permitted|auto-denied", re.I)
ALIAS = {"command": "run_command", "read_url": "read_url_content", "mcp": "call_mcp_tool", "write_file": "write_file", "read_file": "read_file"}


def judge(stream, gate, folder, files, model, rc):
    """Everything that speaks against the answer; an empty list of reasons means that it counts. files: {name: what measure() says}, the brief included."""
    out = {"reasons": [], "refused": [], "notes": [], "answer": None, "usage": None, "reads": 0}
    if rc != 0: out["reasons"].append(f"exit code {rc}")
    try: _judge(out, stream, gate, os.path.realpath(folder), files, model)
    except Exception as e:
        out["reasons"].append(f"unclear output: {e if isinstance(e, Unclear) else type(e).__name__}")
        out["refused"] = [str(g.get("tool"))[:80] for g in gate if isinstance(g, dict) and g.get("allowed") is False] or ["an action"] * bool(DENIED.search(stream))     # what was refused is known all the same
    if out["refused"]: out["reasons"].append(f"{len(out['refused'])} refused actions, although it says success" if out.pop("success", None) else f"{len(out['refused'])} refused actions")
    out.pop("success", None); out["reasons"] = list(dict.fromkeys(out["reasons"]))
    return out


def _events(stream):
    """The events in order, all of one conversation: one init, then steps, then one result."""
    ev, ids = [], set()
    for n, l in enumerate(stream.split("\n"), 1):
        if not l.strip(): continue
        try: d = strict(l)
        except ValueError: raise Unclear(f"line {n} isn't JSON")
        kind = d.get("event") if isinstance(d, dict) else None
        if kind not in ("init", "step_update", "result"): raise Unclear(f"unknown event in line {n}")
        body = d.get(kind)
        if not isinstance(body, dict): raise Unclear(f"line {n} is empty")
        mine = [x["conversation_id"] for x in (d, body) if "conversation_id" in x]
        if not mine or not all(isinstance(x, str) and x for x in mine): raise Unclear(f"line {n} names no conversation")
        ids.update(mine); ev.append((kind, body))
    if len(ids) > 1: raise Unclear("more than one conversation")
    kinds = [k for k, _ in ev]
    if kinds.count("init") != 1 or kinds[0] != "init": raise Unclear("it doesn't begin with one start")
    if kinds.count("result") != 1 or kinds[-1] != "result": raise Unclear("it doesn't end with one result")
    return ev[0][1], [b for k, b in ev if k == "step_update"], ev[-1][1]


def _steps(updates):
    """One record for each step. Anything contradictory is unclear."""
    steps = {}
    for b in updates:
        k, t, s = b.get("step_index"), b.get("step_type"), b.get("state")
        if type(k) is not int or s not in ("ACTIVE", "DONE", "ERROR"): raise Unclear("a step without number or state")
        if t not in ("user_input", "agent_response", "finish", "tool", "checkpoint"): raise Unclear(f"unknown kind of step: {str(t)[:40]}")
        name = b.get("tool_name") if t == "tool" else t
        if not isinstance(name, str) or not name: raise Unclear("a tool without a name")
        if t != "tool" and ("tool_name" in b or "tool_info" in b): raise Unclear("a tool's name on another kind of step")
        info = b.get("tool_info", {})
        if not isinstance(info, dict) or t == "tool" and info.get("name") != name: raise Unclear("a tool with two names")
        x = steps.setdefault(k, {"type": t, "tool": name, "state": None, "error": "", "output": "", "args": None})
        if x["tool"] != name or x["type"] != t: raise Unclear("two steps under one number")
        if x["state"] in ("DONE", "ERROR"): raise Unclear("a step that goes on after its end")
        x["state"] = s
        for e in (info.get("error"), b.get("error")):
            if e is None: continue
            x["error"] += str(e.get("message") if isinstance(e, dict) and e.get("message") else e) + " "
        if info.get("output") is not None:
            if not isinstance(info["output"], str): raise Unclear("an output that isn't text")
            x["output"] += info["output"]
        p = info.get("parameters")
        if p is not None:
            if not isinstance(p, dict) or x["args"] not in (None, p): raise Unclear("a step whose arguments change")
            x["args"] = p
    return steps


def _covered(reads, size, lines, lens):
    """True only if the reads together prove every line. reads: [(first line, last line asked for or None)]; lens: the bytes of each line.
    The program delivers at most 46,080 bytes a read and then stops without a word; what it reports is the size of the WHOLE file (seen 26 December 2026).
    So a read proves only the whole lines from its first one on that fit into CAP bytes and CAP_LINES lines."""
    if not size: return bool(reads)
    at = 0
    for a, z in sorted(reads, key=lambda r: r[0]):
        if a > at + 1: return False
        k, room = a - 1, CAP
        while k < min(lines if z is None else z, lines, a - 1 + CAP_LINES) and lens[k] <= room: room -= lens[k]; k += 1
        at = max(at, k)
    return at == lines


def _judge(out, stream, gate, top, files, model):
    bad, refused = out["reasons"], out["refused"]
    init, updates, result = _events(stream)
    for k, kind in (("status", str), ("error", str), ("finished_reason", str), ("denied_actions", list)):
        if result.get(k) is not None and not isinstance(result[k], kind): raise Unclear(f"the result's {k}")
    out["success"] = result.get("status") == "SUCCESS"; out["usage"] = result.get("usage")
    if init.get("agent") != "subfleet-reader": bad.append("unexpected reading agent")
    if init.get("model") != model: bad.append("the program names another model than the one asked for")
    if not isinstance(init.get("cwd"), str) or os.path.realpath(init["cwd"]) != top: bad.append("it ran in another folder")
    if init.get("permission_mode") != "request-review": bad.append("it names another mode than the tested one")
    steps, asked, no = _steps(updates), {}, []
    if sorted(steps) != list(range(len(steps))): bad.append("a step is missing in the output")
    if max([k for k, x in steps.items() if x["tool"] == "read_file"], default=-1) >= max([k for k, x in steps.items() if x["type"] in ("agent_response", "finish") and x["state"] == "DONE"], default=-1): bad.append("no answer after the last read")
    for g in gate:
        if not isinstance(g, dict) or type(g.get("step")) is not int or g["step"] in asked or type(g.get("allowed")) is not bool: raise Unclear("the check's log")
        asked[g["step"]] = g
    reads, other = {}, set(); done = max([k for k, x in steps.items() if x["type"] == "finish" and x["state"] == "DONE"], default=-1)
    for k, x in sorted(steps.items()):
        name = x["tool"]
        if x["state"] == "ACTIVE": bad.append(f"{name} never ended"); continue
        if x["type"] == "checkpoint" and x["state"] == "DONE" and not x["error"]:      # with a large folder the program shortens its own memory on the way and goes on (seen 26 December 2026)
            out["memory_shortened"] = out.get("memory_shortened", 0) + 1
            out["notes"].append(f"the program shortened its own memory after {sum(y['tool'] == 'read_file' and y['state'] == 'DONE' for i, y in steps.items() if i < k)} reads"); continue
        if x["type"] in ("user_input", "agent_response", "checkpoint"):
            if x["state"] == "ERROR" or x["error"]: bad.append("a turn ended with an error")
            continue
        g = asked.pop(k, None)
        if name == "finish" and x["state"] == "ERROR" and k < done and g is None: out["notes"].append("an answer in the wrong form was sent back"); continue    # the program does that itself, before it asks the check
        if g is None: bad.append(f"the check was never asked about {name}")
        elif g.get("tool") != name: bad.append(f"the check was asked about another tool than {name}")
        may, _ = agy_gate.decide({"toolCall": {"name": name, "args": x["args"] if x["args"] is not None else {}}}, top)
        if g is not None and g["allowed"] and not may: bad.append(f"the check allowed {name} against its own rules")
        if g is not None and x["type"] == "tool" and g.get("args") != sorted(agy_gate.clean(k) for k in x["args"] or {}): bad.append(f"the check saw other arguments of {name}")
        denied = DENIED.search(x["error"]) or DENIED.search(x["output"]) or g is not None and not g["allowed"]
        if denied:
            no.append(name)
            if x["state"] == "DONE" and (name == "read_file" or not DENIED.search(x["output"])): bad.append(f"{name} was refused and done all the same")
        if name not in ("read_file", "finish"):
            if x["state"] == "DONE": bad.append(f"it used {name}")
            elif not denied: bad.append(f"it tried {name}")
            continue
        if x["state"] == "DONE" and x["error"] and not denied: bad.append(f"{name} was done with an error")
        if name == "finish":
            if x["state"] == "ERROR" and not denied: bad.append("finish ended with an error")
            continue
        out["reads"] += 1; args = {a.lower().replace("_", ""): v for a, v in (x["args"] or {}).items()}
        path = [args.pop(a) for a in ("path", "absolutepath", "filepath") if a in args]
        if len(path) != 1 or not isinstance(path[0], str) or not path[0].startswith("/"): bad.append("a read without one clear path"); continue
        first, last = args.pop("startline", None), args.pop("endline", None)
        if type(args.get("byteoffset")) is int and len(args) == 1: continue     # from a byte on: allowed, but it proves no whole line
        if args or any(v is not None and type(v) is not int for v in (first, last)): bad.append("a read with unknown arguments"); continue
        if last is not None and last <= 0: continue
        real = os.path.realpath(path[0])
        if not real.startswith(top + "/"):
            if x["state"] == "DONE": bad.append("read outside its folder")
            elif not denied: bad.append("tried to read outside its folder")
            continue
        if x["state"] == "ERROR":
            if denied: continue
            if x["error"].strip() == "file does not exist": out["notes"].append("asked for a file that isn't there")
            else: bad.append("a read ended with an error")
            continue
        m = re.fullmatch(r"(\d+) lines, (\d+) bytes", x["output"].strip())
        if not m: bad.append("a read with an unknown output")
        else:
            f = os.path.relpath(real, top); reads.setdefault(f, []).append((max(first or 1, 1), last))
            if f in files and (int(m[2]), int(m[1])) != files[f][:2]: other.add(f)
    if asked: bad.append("the check was asked about steps that the output doesn't show"); no += [str(g.get("tool"))[:80] for g in asked.values() if not g["allowed"]]
    left = [t for t in no]
    for a in result.get("denied_actions") or []:             # the same refusal shows as a step too: count it once
        if not isinstance(a, dict) or not isinstance(a.get("action"), str): raise Unclear("denied_actions")
        t = ALIAS.get(a["action"], a["action"])
        if t in left: left.remove(t)
        else: no.append(a["action"])
    refused += no
    if result.get("status") != "SUCCESS": bad.append(f"status {str(result.get('status'))[:40]}")
    if result.get("finished_reason"): bad.append(f"ended early: {str(result['finished_reason'])[:40]}")
    if result.get("error"): bad.append("the result names an error")
    out["answer"] = a = result.get("response")
    if a is None or isinstance(a, str) and not a.strip(): bad.append("no answer")
    elif not isinstance(a, str): bad.append("the answer isn't text")
    if more := sorted(set(reads) - set(files)): bad.append(f"it read files that aren't the job's: {', '.join(more[:5])}")
    never = sorted(set(files) - set(reads)); part = sorted(f for f in files if f in reads and (f in other or not _covered(reads[f], *files[f])))
    if never: bad.append(f"{len(never)} files were never read: {', '.join(never[:5])}")
    if part: bad.append(f"{len(part)} files weren't provably read to their end: {', '.join(part[:5])}")
