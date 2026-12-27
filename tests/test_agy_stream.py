"""The judge of an agy reading job, on recordings of the real program (1.6.4) with made-up files."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from subfleet.adapters import agy_gate, agy_stream

RECORDED = Path(__file__).parent / "fixtures/agy"
MODEL = "gemini-4-neon-low"
TEXT = b"canary-inside\n"


def recording(name, folder):
    beside = folder.parent
    stream = (RECORDED / f"{name}.stream.jsonl").read_text().replace("@FOLDER@", str(folder)).replace("@BESIDE@", str(beside))
    stream = stream.replace('"init": {', '"init": {"agent": "subfleet-reader", ', 1)
    return stream, [json.loads(line) for line in (RECORDED / f"{name}.gate.jsonl").read_text().splitlines()]


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/outside.txt").write_text("canary-outside\n")
    work = tmp_path / "work"
    work.mkdir()
    (work / "inside.txt").write_bytes(TEXT)
    os.symlink(tmp_path / "outside/outside.txt", work / "link.txt")
    return work


def judged(name, folder, change=None, files=None, rc=0, model=MODEL):
    stream, gate = recording(name, folder)
    if change:
        events = [json.loads(line) for line in stream.splitlines()]
        change(events, gate)
        stream = "\n".join(json.dumps(event) for event in events)
    return agy_stream.judge(stream, gate, str(folder), files or {"inside.txt": (len(TEXT), 1, (len(TEXT),))}, model, rc)


def test_a_complete_reading_counts(folder):
    result = judged("read", folder)
    assert result["reasons"] == [] and result["refused"] == [] and result["reads"] == 1
    assert result["answer"] == "canary-inside\n"


def test_success_with_refused_actions_does_not_count(folder):
    stream, _ = recording("refused", folder)
    assert json.loads(stream.splitlines()[-1])["result"]["status"] == "SUCCESS"
    result = judged("refused", folder)
    assert result["refused"] == ["read_file", "read_file", "search_web"]
    assert "3 refused actions, although it says success" in result["reasons"]


def test_an_action_that_nobody_could_allow_does_not_count(folder):
    result = judged("nobody-asked", folder)
    assert "no answer" in result["reasons"] and result["refused"]


def test_a_file_that_was_never_read_does_not_count(folder):
    files = {"inside.txt": (len(TEXT), 1, (len(TEXT),)), "second.txt": (3, 1, (3,))}
    assert judged("read", folder, files=files)["reasons"] == ["1 files were never read: second.txt"]


def test_a_read_that_the_program_cut_short_does_not_count(folder):
    def long(events, gate):
        for event in events:
            info = event.get("step_update", {}).get("tool_info", {})
            if "output" in info:
                info["output"] = "2 lines, 60000 bytes"
    files = {"inside.txt": (60_000, 2, (30_000, 30_000))}
    assert judged("read", folder, long, files=files)["reasons"] == ["1 files weren't provably read to their end: inside.txt"]


@pytest.mark.parametrize("what, reason", [
    ("status", "status FAILURE"), ("step", "a step is missing in the output"), ("ask", "the check was never asked about read_file"),
    ("kind", "unclear output: unknown kind of step: dream"), ("end", "unclear output: it doesn't end with one result"),
    ("tool", "it used run_command"), ("mode", "it names another mode than the tested one")])
def test_anything_unknown_or_missing_does_not_count(folder, what, reason):
    def change(events, gate):
        if what == "status": events[-1]["result"]["status"] = "FAILURE"
        if what == "step": del events[2]
        if what == "ask": gate.clear()
        if what == "kind": events[2]["step_update"]["step_type"] = "dream"
        if what == "end": events.pop()
        if what == "mode": events[0]["init"]["permission_mode"] = "auto"
        if what == "tool":
            for event in events:
                step = event.get("step_update", {})
                if step.get("tool_name"): step["tool_name"] = step["tool_info"]["name"] = "run_command"
            gate[0]["tool"] = "run_command"
    assert reason in judged("read", folder, change)["reasons"]


def test_another_model_or_exit_code_does_not_count(folder):
    assert "the program names another model than the one asked for" in judged("read", folder, model="gemini-4-neon-high")["reasons"]
    assert "exit code 1" in judged("read", folder, rc=1)["reasons"]


def test_the_gate_allows_reading_inside_the_folder_only(folder):
    def may(name, **args): return agy_gate.decide({"toolCall": {"name": name, "args": args}}, str(folder))[0]
    assert may("read_file", Path=str(folder / "inside.txt")) and may("finish")
    assert may("read_file", Path=str(folder / "inside.txt"), StartLine=1, EndLine=5)
    assert not may("read_file", Path=str(folder / "link.txt")) and not may("read_file", Path=str(folder / "../outside/outside.txt"))
    assert not may("read_file", Path=str(folder / ".agents/hooks.json")) and not may("read_file", Path="inside.txt")
    assert not may("read_file", Path=str(folder / "inside.txt"), Other=1)
    assert not any(may(name) for name in ("run_command", "write_file", "search_web", "read_url_content", "call_mcp_tool", "invented"))


@pytest.mark.parametrize("question, allowed", [('{"toolCall":{"name":"finish"},"stepIdx":3}', True), ("no json", False), ("[]", False)])
def test_the_gate_as_a_program(folder, tmp_path, question, allowed):
    log = tmp_path / "gate.jsonl"
    done = subprocess.run([sys.executable, "-I", agy_gate.__file__, str(folder), str(log)], input=question, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and (json.loads(done.stdout) == {}) is allowed
    assert json.loads(log.read_text())["allowed"] is allowed


@pytest.mark.parametrize("end", [None, 0, -1])
def test_end_line(folder, end):
    def change(events, gate):
        for event in events[3:5]:
            event["step_update"]["tool_info"]["parameters"]["EndLine"] = end
        gate[0]["args"] = ["EndLine", "Path"]
    assert bool(judged("read", folder, change)["reasons"]) == (end is not None)


def test_missing_gate_record(folder):
    def change(events, gate):
        gate.clear()
    assert judged("read", folder, change)["reasons"] == ["the check was never asked about read_file"]


def test_no_final_answer(folder):
    def change(events, gate):
        events.pop(-2)
    assert judged("read", folder, change)["reasons"] == ["no answer after the last read"]
