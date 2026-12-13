"""C-23.2–4: fresh, value-free isolation inspection for each provider attempt."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

from .base import AdapterError
from ..contracts import FULL_ACCESS, Sandbox
from ..launch_env import CODEX_SHELL_CONFIG, build_environment, foreign_credentials

MANAGED_ENV = ("CLAUDE_CODE_MANAGED_SETTINGS_PATH", "CLAUDE_CODE_REMOTE_SETTINGS_PATH",
               "CLAUDE_CODE_MOCK_REMOTE_SETTINGS")
# Configuration layer sources a refusal may name (`refusals`); any other is not named.
CODEX_LAYERS = ("system", "project", "mdm", "cloud", "legacyManagedConfigTomlFromFile",
                "legacyManagedConfigTomlFromMdm")
MEMORY_ENV = ("CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD", "CLAUDE_MEMORY_STORES",
              "CLAUDE_CODE_REMOTE_MEMORY_DIR")
CODEX_DISABLED_FEATURES = (
    "apps", "plugins", "remote_plugin", "hooks", "multi_agent", "multi_agent_v2",
    "tool_suggest", "skill_mcp_dependency_install", "computer_use", "browser_use",
    "browser_use_external", "browser_use_full_cdp_access", "in_app_browser",
    "image_generation", "goals", "memories", "shell_snapshot", "shell_snapshot_v2",
)
# Every key of D-ENV3's `CODEX_SHELL_CONFIG` is here too, once.
CODEX_CONFIG = tuple(dict.fromkeys((
    "project_doc_max_bytes=0", *(f"features.{name}=false" for name in CODEX_DISABLED_FEATURES),
    *CODEX_SHELL_CONFIG, 'history.persistence="none"', 'web_search="disabled"',
)))


def validate_isolated_review(sandbox, review_root, env=None, workdir=None):
    """C-6.5, C-23.3: refuse policy overrides rather than discarding them.

    With `workdir` (at launch), also D-REVIEW-CWD1's `review_places`."""
    if sandbox not in (Sandbox.READ_ONLY, FULL_ACCESS) or not review_root:
        raise AdapterError("isolated review requires -D REVIEW_ROOT and read-only or full access",
                           fix="pass -I -s read-only -D REVIEW_ROOT", reason="isolation-sandbox")
    for name in MANAGED_ENV:
        if name in (os.environ if env is None else env):
            raise AdapterError(f"isolated review inherits {name}",
                               fix=f"use an unmanaged review environment without {name}",
                               reason="isolation-env", details={"variable": name})
    if workdir is not None:
        review_places(review_root, workdir)


def _identity(path):
    status = os.stat(path)
    return status.st_dev, status.st_ino


DATA_VOLUME = Path("/System/Volumes/Data")
#: What a broad-folder look treats as a path it cannot read: a missing or unreadable
#: one (OSError), a symlink loop (RuntimeError from `Path.resolve` on Python 3.12) and
#: a NUL in a path (ValueError). None escapes `broad_folder`, so neither of the daemon's
#: checks needs a wrapper of its own.
UNREADABLE = (OSError, RuntimeError, ValueError)


def _homes(home=None):
    """(path, identity) of the account's home folder: $HOME's and the password
    database's, since $HOME may be empty, `/`, a file or another user's; or only
    `home`. A candidate that is not a folder is left out. A home reached through the
    macOS data volume's firmlink is listed under that spelling too, so the folders
    that hold it there (`/System`, `/System/Volumes`) are found."""
    candidates = [home] if home is not None else [os.environ.get("HOME")]
    if home is None:
        try:
            import pwd
            candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
        except (ImportError, KeyError, OSError):
            pass
    found = []
    for candidate in candidates:
        try:
            if not candidate or not os.path.isabs(os.fspath(candidate)):
                continue
            resolved = Path(candidate).resolve()
            status = os.stat(resolved)
        except UNREADABLE:
            continue
        if not stat.S_ISDIR(status.st_mode):
            continue
        target = (status.st_dev, status.st_ino)
        found.append((resolved, target))
        data = DATA_VOLUME.joinpath(*resolved.parts[1:])
        try:
            if data != resolved and _identity(data) == target:
                found.append((data, target))
        except UNREADABLE:
            pass
    return list(dict.fromkeys(found))


def _below(path, names):
    """`path` joined with `names`, or None where one of those names is a symlink:
    a folder holds a home only through folders it contains."""
    for name in names:
        path = path / name
        if stat.S_ISLNK(os.lstat(path).st_mode):
            return None
    return path


def broad_folder(path, home=None):
    """D-REVIEW-CWD1: whether `path` is `/`, the account's home folder (`_homes`) or a
    folder that holds it.

    Compared by file identity (device and inode), so no spelling of the folder itself
    gets past it: another case on a case-insensitive volume, the data volume's
    firmlinked path (/System/Volumes/Data/Users/...), a symlink or `..`. A folder holds
    the home when one of the home's trailing paths under it, with no symlink below the
    folder, is the home itself. A folder that reaches it only through a symlink inside
    it (`/Volumes`, whose `Macintosh HD` links to `/`) does not, as `rg` and `find`
    follow no symlink unless asked. A path that cannot be read (`UNREADABLE`) is not
    broad here: the daemon's submit resolves both folders strictly and refuses a missing
    one. (The CLI checks only that -C is a folder; a launch checks neither.)
    """
    try:
        path = Path(path)
        if _identity(path) == _identity(os.sep):
            return True
    except UNREADABLE:
        return False
    for resolved, target in _homes(home):
        parts = resolved.parts[1:]
        for count in range(len(parts) + 1):
            try:
                candidate = _below(path, parts[len(parts) - count:])
                if candidate is not None and _identity(candidate) == target:
                    return True
            except UNREADABLE:
                continue
    return False


def broad_places(review_root, workdir):
    """D-REVIEW-CWD1 (C-23.2): the refusal for each broad place, the root's first.

    Job 20261208-133116-review started in `/` and, looking for files its brief named,
    ran six `rg --files --hidden` at once over the home and other roots. The CLI names
    every broad place; the daemon at submit (before the prompt read for a request it has
    not accepted, and again when its C-6.2 lookup finds no job) and each adapter at launch
    raise the first (`review_places`), so a stored job's launch refuses it too, with the
    limits D-REVIEW-CWD1's change-log entry lists.
    """
    found = []
    if review_root and broad_folder(review_root):
        found.append(AdapterError(
            "an isolated review's root cannot be /, the account's home folder or a folder that holds it",
            fix="pass -D with the folder under review", reason="isolated-review-root"))
    if workdir and broad_folder(workdir):
        found.append(AdapterError(
            "an isolated review cannot start in /, the account's home folder or a folder that holds it",
            fix="pass -C with a neutral folder: an empty one outside any repository and outside /tmp",
            reason="isolated-review-cwd"))
    return found


def review_places(review_root, workdir):
    """D-REVIEW-CWD1: refuse an isolated review whose root or start folder is broad."""
    found = broad_places(review_root, workdir)
    if found:
        raise found[0]


def claude_env_remove(env=None):
    """C-23.2: remove memory sources before any read-only Claude initialization."""
    names = os.environ if env is None else env
    return (*MEMORY_ENV, *(name for name in names if name.startswith("CLAUDE_COWORK_MEMORY_")))


def _flags(*, guard=False):
    # Only the full-access model launch needs the verified hooks override.
    return [arg for config in CODEX_CONFIG
            for arg in ("-c", "features.hooks=true" if guard and config == "features.hooks=false" else config)]


def inspect_codex(codex_bin, *, home, workdir, env, timeout_s=20, pass_names=()):
    """Read metadata only: no thread, turn, MCP server or provider request starts."""
    from ..guard.preflight import _stop_probe

    clean_env = build_environment(removals=("CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"),
                                  environ=env, pass_names=pass_names)
    # D-ENV3 (review r1 of #270, P2-2): the app-server and the MCP inventory are
    # Codex processes, so no other vendor's credential reaches them.
    for name in foreign_credentials("codex", tuple(clean_env)):
        del clean_env[name]
    clean_env["CODEX_HOME"] = str(Path(home).expanduser().resolve(strict=True))
    messages = [
        {"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "subfleet-isolation", "version": "2"}}},
        {"method": "initialized", "params": {}},
        {"id": 2, "method": "configRequirements/read", "params": {}},
        {"id": 3, "method": "config/read", "params": {"includeLayers": True}},
    ]
    process = subprocess.Popen(
        [codex_bin, "app-server", *_flags()], cwd=workdir, env=clean_env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        process.stdin.write("".join(json.dumps(message) + "\n" for message in messages).encode())
        process.stdin.flush()
        responses, pending, total = {}, b"", 0
        deadline = time.monotonic() + timeout_s
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while set(responses) != {2, 3}:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise ValueError("config inspection timed out")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    raise ValueError("config inspection ended without a response")
                total += len(chunk)
                if total > 8_000_000:
                    raise ValueError("config inspection exceeded size limit")
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    response = json.loads(line)
                    if response.get("id") in (2, 3):
                        responses[response["id"]] = response["result"]
    finally:
        _stop_probe(process)
    # Validate configuration before the separate inventory command runs.
    validate_codex_metadata(responses[2], responses[3], [])
    result = subprocess.run([codex_bin, "mcp", "list", "--json", *_flags()],
                            cwd=workdir, env=clean_env, capture_output=True,
                            text=True, timeout=timeout_s, check=False)
    if result.returncode:
        raise ValueError("MCP inventory failed")
    return responses[2], responses[3], json.loads(result.stdout)


def validate_codex_metadata(requirements, configuration, servers):
    """C-23.3: never include configuration values in a refusal or launch record."""
    if requirements["requirements"] is not None:
        raise AdapterError("isolated Codex review has managed requirements",
                           fix="use a Codex lane without managed requirements", reason="isolation-requirements")
    layers = configuration["layers"]
    if not isinstance(layers, list) or not layers:
        raise ValueError("missing config layers")
    for layer in layers:
        source, config = layer["name"]["type"], layer["config"]
        if not isinstance(config, dict):
            raise ValueError("invalid config layer")
        if source in ("sessionFlags", "user"):
            continue
        if source in ("system", "project") and not config:
            continue
        raise AdapterError(f"isolated Codex review has an unsupported {source} configuration layer",
                           fix=f"use a lane with no managed or nonempty {source} configuration layer",
                           reason="isolation-layer", details={"layer": source})
    if not isinstance(servers, list):
        raise ValueError("invalid MCP inventory")
    configs, seen = [], set()
    for server in servers:
        name = server["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or name in seen:
            raise ValueError("invalid MCP server name")
        seen.add(name)
        transport = server["transport"]["type"]
        if transport == "stdio":
            configs.append(f'mcp_servers.{name}.command="false"')
        elif transport == "streamable_http":
            configs.append(f'mcp_servers.{name}.url="https://invalid.invalid"')
        else:
            raise ValueError("unknown MCP transport")
        configs.append(f"mcp_servers.{name}.enabled=false")
    return configs


def codex_args(codex_bin, *, home, workdir, env, inspector=None, pass_names=(), guard=False):
    """C-23.2, C-23.4: inspect this attempt's lane and disable every named server."""
    try:
        metadata = (inspector(codex_bin, home=home, workdir=workdir, env=env) if inspector else
                    inspect_codex(codex_bin, home=home, workdir=workdir, env=env, pass_names=pass_names))
        configs = validate_codex_metadata(*metadata)
    except AdapterError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        raise AdapterError("cannot safely inspect isolated Codex configuration or MCP inventory",
                           fix="use a lane whose config layers and MCP inventory can be inspected", reason="isolation-inspect") from None
    return ["--ephemeral", "--ignore-user-config", "--ignore-rules", *_flags(guard=guard),
            *(arg for config in configs for arg in ("-c", config))]
