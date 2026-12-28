"""Verify every shared-path edit against the reviewed function inventory."""
import ast
from collections import defaultdict
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import subprocess
import sys


def owners(source):
    names = {}
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for line in range(node.lineno, node.end_lineno + 1):
                names.setdefault(line, node.name)
    return names


def changes(base):
    edits = defaultdict(list)
    for path in ("subfleet/daemon.py", "subfleet/timers.py", "subfleet/scheduler.py"):
        old = subprocess.check_output(["git", "show", f"{base}:{path}"]).decode()
        new = Path(path).read_bytes().decode()
        before, after = owners(old), owners(new)
        a, b = old.splitlines(True), new.splitlines(True)
        for tag, i, j, k, m in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            for sign, lines, start, stop, names in (("-", a, i, j, before), ("+", b, k, m, after)):
                for n in range(start, stop):
                    # Attach separator lines to the preceding definition.
                    owner = names.get(n + 1)
                    if owner is None and not lines[n].strip():
                        owner = names.get(n) or names.get(n - 1)
                    edits[path, owner].append(f"{sign}{n + 1} {lines[n]}")
    return {key: hashlib.sha256("".join(lines).encode()).hexdigest() for key, lines in edits.items()}


def main(base):
    actual = changes(base)
    expected = {}
    for entry in json.loads(Path("tests/agy_places.json").read_text()):
        key = entry["file"], entry["function"]
        if key in expected or not entry["what"] or not entry["why"]:
            raise SystemExit(f"Invalid entry {key}")
        expected[key] = entry["sha256"]
    if actual != expected:
        for key in actual.keys() | expected.keys():
            if actual.get(key) != expected.get(key):
                print(key, actual.get(key, "no change"))
        raise SystemExit("Shared code differs from tests/agy_places.json")
    print(f"Verified {len(actual)} places")


if __name__ == "__main__":
    main(sys.argv[1])
