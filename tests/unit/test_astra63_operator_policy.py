"""D-CODEX-0177: an operator policy with `astra63` needs no code change.

The install adds `astra63 = gpt-6.3-astra`, retargets `astra` to gpt-6.3-astra,
moves every Codex chain slot (luna, terra61, sol62) to astra63, keeping sol62
after it in a slot that is a list, and names astra63 the Claude family's
default reviewer. Nothing in the code refuses that policy: `run -m` passes any
name to the daemon, which resolves it against the policy (C-11.1), and
`review_family_defaults` takes any other-family models key (C-6.23). The fixed
choice lists stay: the gate's peers (C-6.24) and the handoff targets reach
gpt-6.3-astra through the retargeted `astra`. The chains are the live policy's
shapes with the install's move applied.
"""

from __future__ import annotations

import argparse
import json

import pytest

from subfleet import cli, scheduler
from subfleet.adapters.base import AdapterError
from subfleet.conversations.service import policy_model
from subfleet.daemon import _resume_pin
from subfleet.gate import cli as gate_cli
from subfleet.gate.errors import GateError
from subfleet.gate.service import resolve_peer
from subfleet.policy import (DEFAULT_POLICY_PATH, REVIEW_FAMILY_DEFAULTS, PolicyError, load_policy,
                             resolve_model, review_family_defaults, routing_chain)
from subfleet.sessions.cli import HANDOFF_TARGETS
from tests.unit.test_scheduler import job, lane, view

TIERS = ("trivial", "easy", "standard", "hard")
CHAINS = {
    "lookup": ["astra63", ["astra63", "haiku", "sonnet"], "opus", "astra63"],
    "research": ["astra63", ["astra63", "haiku", "sonnet"], "opus", "astra63"],
    "review": ["astra63", ["haiku", "sonnet"], ["astra63", "sol62", "opus"], ["astra63", "sol62", "opus"]],
    "build": ["astra63", ["haiku", "sonnet"], "opus", "astra63"],
    "sweep": ["astra63", ["astra63", "haiku", "sonnet"], "astra63", "astra63"],
    "authored-prose": ["opus"] * 4,
    "strategy": ["opus"] * 4,
    "adjudication": ["opus"] * 4,
}
#: Every task's route from each tier, as `routing_chain` walks it; reviews also
#: per caller family. The same routes are in runs/build-r2/policy-diff.json.
ROUTES = {
    ("lookup", None): [["astra63", "haiku", "sonnet", "opus"], ["astra63", "haiku", "sonnet", "opus"],
                       ["opus", "astra63"], ["astra63"]],
    ("research", None): [["astra63", "haiku", "sonnet", "opus"], ["astra63", "haiku", "sonnet", "opus"],
                         ["opus", "astra63"], ["astra63"]],
    ("review", None): [["astra63", "haiku", "sonnet", "sol62", "opus"], ["haiku", "sonnet", "astra63", "sol62", "opus"],
                       ["astra63", "sol62", "opus"], ["astra63", "sol62", "opus"]],
    ("review", "claude"): [["astra63", "sol62"]] * 4,
    ("review", "codex"): [["opus", "haiku", "sonnet"], ["opus", "haiku", "sonnet"], ["opus"], ["opus"]],
    ("build", None): [["astra63", "haiku", "sonnet", "opus"], ["haiku", "sonnet", "opus", "astra63"],
                      ["opus", "astra63"], ["astra63"]],
    ("sweep", None): [["astra63", "haiku", "sonnet"], ["astra63", "haiku", "sonnet"], ["astra63"], ["astra63"]],
}


@pytest.fixture
def policy(tmp_path):
    value = json.loads(DEFAULT_POLICY_PATH.read_text())
    models = value["models"]
    models["terra61"] = {"provider": "codex", "id": "gpt-6.1-terra", "effort": "medium"}
    models["astra"] = {**models["astra"], "id": "gpt-6.3-astra"}
    models["astra63"] = {"provider": "codex", "id": "gpt-6.3-astra", "effort": "ultra"}
    value["chains"] = CHAINS
    value["review_family_defaults"] = {"claude": "astra63"}
    value["reserve"]["models"] = []
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(value, indent=2))
    return load_policy(path)


def test_the_installed_policy_loads_and_names_a_reviewer_for_both_families(policy):
    assert policy["_review_family_warnings"] == []
    assert review_family_defaults(policy) == {"claude": "astra63", "codex": "opus"}
    # The code default keeps serving a policy without astra63; the policy key carries the move.
    assert REVIEW_FAMILY_DEFAULTS == {"claude": "sol62", "codex": "opus"}


def test_astra63_the_retargeted_astra_and_the_retired_id_resolve(policy):
    assert resolve_model(policy, "astra63") == "astra63"
    assert resolve_model(policy, "astra") == "astra"
    assert policy["models"]["astra"]["id"] == policy["models"]["astra63"]["id"] == "gpt-6.3-astra"
    # astra comes first in the models map, so the shared id resolves to it.
    assert resolve_model(policy, "gpt-6.3-astra") == "astra"
    assert resolve_model(policy, "sol", note=False) == "sol62"
    with pytest.raises(PolicyError, match="unknown model 'gpt-6-astra'"):
        resolve_model(policy, "gpt-6-astra")


@pytest.mark.parametrize("task,family", list(ROUTES))
def test_every_codex_slot_routes_astra63(policy, task, family):
    for index, expected in enumerate(ROUTES[task, family]):
        assert routing_chain(policy, task, index, caller_family=family) == expected
    walked = {name for chain in policy["chains"].values() for entry in chain
              for name in (entry if isinstance(entry, list) else [entry])}
    assert not walked & {"luna", "terra61"}
    assert {name for name in walked if policy["models"][name]["provider"] == "codex"} == {"astra63", "sol62"}


@pytest.mark.parametrize("spec,lanes,chosen", [
    (job(task="review", tier="hard", caller_family="claude"), ["claude-1", "codex-1"], "astra63"),
    (job(task="build", tier="hard"), ["claude-1", "codex-1"], "astra63"),
    (job(task="sweep", tier="trivial"), ["codex-1"], "astra63"),
])
def test_the_scheduler_chooses_astra63_on_a_codex_lane(policy, spec, lanes, chosen):
    snapshot = view([lane(identity) for identity in lanes])
    decision = scheduler.evaluate(policy, snapshot, spec)
    assert decision.chosen_model == chosen and decision.chosen_lane == "codex-1"


def test_claude_reviews_demand_astra63_and_keep_sol62(policy):
    spec = job(task="review", tier="standard", caller_family="claude")
    assert scheduler.demand_models(policy, spec) == frozenset({"astra63", "sol62"})


def test_run_passes_astra63_to_the_daemon_unchanged(capsys):
    args = cli.build_parser().parse_args(["run", "-m", "astra63", "task"])
    cli._apply_deprecations(args)
    assert args.m == "astra63"
    assert capsys.readouterr().err == ""


def test_the_fixed_choice_lists_reach_gpt63_through_astra(policy, tmp_path):
    parser = argparse.ArgumentParser()
    gate_cli.configure(parser)
    assert parser.parse_args(["plan", str(tmp_path / "plan.md"), "--peer", "astra"]).peer == "astra"
    assert resolve_peer(policy, "astra") == "astra"
    assert resolve_peer(policy, "gpt-6.3-astra") == "astra"
    assert resolve_peer(policy, "sol") == "sol62"
    # The second name of a gate peer's model is that peer, so `--peer sol` keeps
    # working under a policy that retires `sol` to astra63. Any other model is refused.
    assert resolve_peer(policy, "astra63") == "astra"
    assert resolve_peer({**policy, "retired": {**policy["retired"], "sol": "astra63"}}, "sol") == "astra"
    for other in ("terra61", "opus"):
        with pytest.raises(GateError, match="fable, sol62, astra"):
            resolve_peer(policy, other)
    assert "astra" in HANDOFF_TARGETS


def test_conversations_and_resumes_keep_the_alias_or_the_source_id(policy):
    assert policy_model(policy, "codex", "astra63") == "astra63"
    assert policy_model(policy, "codex", "gpt-6.3-astra") == "astra"
    assert _resume_pin(policy, "astra63", "gpt-6.3-astra") == "astra63"
    assert _resume_pin(policy, "astra", "gpt-6.3-astra") == "astra"
    # C-12.4: an attempt that ran on gpt-6-astra before the install is not resumed
    # on 6.3. No entry holds its source ID, so the strict resume is refused.
    with pytest.raises(AdapterError) as refusal:
        _resume_pin(policy, "astra", "gpt-6-astra")
    assert (refusal.value.reason, refusal.value.code) == ("resume-identity-mismatch", 7)
    assert "gpt-6-astra" in refusal.value.fix
