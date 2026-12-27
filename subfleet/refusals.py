"""Public handler refusals, apart from request decoding and argument errors (C-25.7).

A handler raises `ProtocolError` or `AdapterError` with a `reason` from this
closed vocabulary and, where its template names a value, `details` holding that
value. The text a client sees is built here from the template and values that
pass their checks. A value that fails its check selects the next, less specific
template for the reason; the last one names no value. The exception's own
message, its args and its repair text are never inputs: they stay with the
exception for its direct callers and reach daemon.log only, scrubbed whole
(`log_detail`). A job's records keep the same public text (`refusal_detail`).
"""
from __future__ import annotations

import errno
import os
import re
import string
from datetime import datetime
from typing import Any

from . import ids
from .contracts import HOLD_NOTE_CREDENTIAL_RULE, HOLD_NOTE_RULE, JOB_ID_SLUG_MAX, JobState, Sandbox
from .sessions.registry import CONVERSATION_FIX

PUBLIC_REVIEW_REFUSALS = frozenset({"review-round-limit", "review-same-family", "same-family-consent"})
RESUME_SAME_FAMILY_FIX = "resume from a session of the other family, or submit a fresh review with consent"

# Checkout checks select these fixed diagnostics and repairs at their raise
# sites. Neither exception text nor a path is used to select a public message.
CHECKOUT_REFUSALS = {
    "checkout-missing": ("push requires a committed Git checkout with an origin (checkout not there)",
                         "restore the checkout or resubmit from a committed full clone with an origin"),
    "origin-missing": ("push requires a checkout with an origin URL in its local config",
                       "restore origin in the checkout, or omit --push-branch"),
    "baseline-missing": ("push requires a checkout HEAD naming a committed baseline",
                         "commit a baseline on a feature branch and resubmit"),
    "shallow": ("push requires a full clone: the checkout is shallow",
                "run git fetch --unshallow there, or push it yourself"),
    "alternates": ("the checkout borrows objects through objects/info/alternates",
                   "run git repack -a -d and remove objects/info/alternates, or pass --in-place"),
    "partial": ("the checkout is a partial clone with missing objects",
                "clone it without --filter, or pass --in-place"),
    "metadata-missing": ("checkout metadata is missing", "restore the checkout metadata and resubmit"),
    "metadata-symlink": ("checkout metadata is a symlink or symlink loop",
                         "replace the symlink with regular checkout metadata and resubmit"),
    "metadata-special": ("checkout metadata is not a regular file",
                         "restore regular checkout metadata and resubmit"),
    "metadata-large": ("checkout metadata exceeds its read budget",
                       "use a checkout with bounded metadata, or omit --push-branch"),
    "metadata-unreadable": ("checkout metadata cannot be read", "check repository permissions and resubmit"),
    "gitdir-invalid": ("checkout gitdir is invalid or is a symlink or special file",
                       "restore a regular gitdir file or directory and resubmit"),
    "config-utf8": ("checkout metadata is not UTF-8 (UnicodeDecodeError)",
                    "repair the checkout metadata encoding and resubmit"),
    "config-header": ("checkout config has a line before its section (MissingSectionHeaderError)",
                      "repair the checkout config section headers and resubmit"),
    "config-invalid": ("checkout config cannot be parsed", "repair the checkout config and resubmit"),
    "protected-branch": ("writable in-place jobs require a feature branch",
                         "choose a feature branch or omit --in-place"),
    "object-special": ("baseline object is not a regular file", "resubmit from a full clone with regular objects"),
    "sparse": ("baseline object is sparse; sparse objects are refused",
               "resubmit from a full clone without sparse objects, or pass --in-place"),
    "object-budget": ("baseline object copy exceeds the object budget",
                      "use a smaller full clone, pass --in-place, or omit --push-branch"),
    "object-changed": ("baseline object changed while copying", "wait for checkout writes to finish and resubmit"),
}

#: The fix of `claude-subscription-refused`: `claude.ORG_BLOCK_CAUSES` word for word
#: (a test compares them). Both known causes, neither asserted, and no promised outcome.
CLAUDE_REFUSAL_CAUSES = (
    "Either the account's subscription lapsed or was cancelled, or an org admin "
    "disabled Claude Code; once the account is subscribed with Claude Code allowed, "
    "run `subfleet lanes enroll` again."
)

# reason -> (message, fix), the most specific form. `{name}` is a checked value.
#: C-12.12: the fix for a full-access request the policy does not name.
FULL_ACCESS_FIX = 'add the task to full_access.tasks in policy.json ("*" allows every job), or pass -s workspace-write'
FULL_ACCESS_RESUME_FIX = ('add the task to full_access.tasks in policy.json ("*" allows every job), '
                          'or submit the work as a new dispatch with -s workspace-write')
FULL_ACCESS_RESUME = "full_access_resume"
FULL_ACCESS_ISOLATED = "full_access_isolated"
FULL_ACCESS_UNSUPPORTED = "full_access_unsupported"
FULL_ACCESS_KIND_FIX = "use the sandbox supported by this job"


def full_access_policy_fix(details: dict) -> str:
    if details.get(FULL_ACCESS_ISOLATED) is True:
        return "use read-only access for an isolated review or gate round"
    if details.get(FULL_ACCESS_UNSUPPORTED) is True:
        return FULL_ACCESS_KIND_FIX
    return FULL_ACCESS_RESUME_FIX if details.get(FULL_ACCESS_RESUME) is True else FULL_ACCESS_FIX


HANDLER_MESSAGES: dict[str, tuple[str, str | None]] = {
    "no-review-model": ("No eligible review model is configured.", "configure a Codex or Claude reviewer"),
    "agy-settings": ("Set providers.agy.binary, providers.agy.version and providers.agy.sha256.", None),
    "agy-salt": ("The folder for agy's secret mark must be private.", "check .subfleet-agy in Subfleet's state folder"),
    "agy-salt-file": ("The file with agy's secret mark isn't valid.", "check .subfleet-agy/salt in Subfleet's state folder"),
    "agy-long-line": ("A line exceeds 40,000 bytes", "wrap the long line, or hand the file over in another form"),
    "agy-folder": ("agy reads a job folder of its own, not a link to one.", "give a folder that holds only the files to read"),
    "agy-file-name": ("Hidden or non-printable name", "give a folder without hidden files, .git included"),
    "agy-file-names": ("Conflicting file names", "rename files that differ only in case, and any brief.md"),
    "agy-file-kind": ("Links and special files are forbidden", "put copies of the files into the folder"),
    "agy-file-count": ("More than 200 files", "give a folder with only the files to read"),
    "agy-file-size": ("More than 4 MB", "give a folder with only the files to read"),
    "agy-empty": ("Empty job folder", "put the files to read into the job folder"),
    "agy-brief": ("The brief with its list of files is too long for one read.", "shorten the brief, or give fewer files"),
    "agy-slow": ("agy timed out", None),
    "agy-command": ("agy command unavailable", None),
    "agy-hooks": ("Existing user hooks are forbidden", None),
    "agy-credential": ("agy is enrolled with its own sign-in on this Mac.", None),
    "agy-usage": ("Unknown agy usage", None),
    "agy-signed-out": ("agy is not signed in", "run agy login"),
    "agy-accounts": ("More than one agy account", None),
    "agy-job": ("agy only accepts standalone reading jobs", None),
    "agy-model": ("Unsupported agy model or conflicting effort", None),
    "agy-changed": ("agy settings changed during preparation", None),
    "agy-prepare": ("Cannot verify agy or prepare the reading folder", None),
    "agy-version": ("agy isn't the version and file that the policy names.", None),
    "agy-login": ("Could not verify the native agy login.", "run agy login"),
    "agy-read-only": ("agy accepts only fresh read-only dispatches without shell, network, MCP or review.",
                      "choose a different provider for this job"),
    # Jobs, requests and lists.
    "unknown-job": ("unknown job {job_id}", None),
    "different-payload": ("request id already used with a different payload by job {job_id}", None),
    "turn-submit": ("conversation turns are created by the daemon, not submitted",
                    "send a message with message.submit"),
    "turn-block": ("a turn job needs its conversation's turn block", None),
    "unknown-pinned-model": ("unknown pinned model {pin!r}", "pin a model from the live policy"),
    "why-task": ("why: unknown task", "choose a task from the live policy's chains"),
    "why-tier": ("why: unknown tier", "choose a tier from the live policy's tiers"),
    "resume-only-model": ("the pinned model is resume-only", "use {model} for new jobs and turns"),
    "needs-shell": ("needs a shell: {model} runs {sandbox} jobs without one",
                    "pass -s workspace-write, or pin a Codex model"),
    "list-kind": ("kind must name a job kind", None),
    "list-include-turns": ("include_turns must be true or false", None),
    "list-last": ("last must be a nonnegative integer", None),
    "wait-deadline": ("deadline_s must be a number", None),
    "batch-object": ("batch must be an object with id, label, index and size", None),
    "batch-id": ("batch.id must contain 1 to 128 characters", None),
    "batch-label": ("batch.label must contain 1 to 80 characters", None),
    "batch-index": ("batch.index and batch.size must satisfy 1 <= index <= size <= 256", None),
    "reserve-reason": ("unmeasured_reserve_reason must contain 1 to 2000 characters of reason/evidence", None),
    "reserve-dispatch": ("unmeasured reserve authorization requires a fresh dispatch with explicit "
                         "pinned_lane and pinned_model", None),
    "caller-family": ("caller_family must be claude, codex or null", None),
    "review-same-family": ("review: the pinned model or lane belongs to the caller's family",
                           "pin a model or lane of the other family, or pass -m naming a same-family "
                           "model with --allow-same-family"),
    "same-family-consent": ("review: --allow-same-family is refused inside a Subfleet job",
                            "submit without --allow-same-family, or give consent from outside the job"),
    "review-fields": ("--subject and --round require --task review; --round also requires --subject", None),
    "review-subject": ("review_subject must contain 1 to 2000 printable characters", None),
    "review-round": ("review_round must be a positive whole number from 1 to 4", None),
    "review-round-limit": ("review: {review_subject} has had 4 rounds; a fifth needs a person. "
                           "Hand the PR to its hub (~/reviews/hubs.md) or queue a decision for Max.", None),
    "review-round-held": ("review: the next round is held by active job {job_id}",
                           "wait for that review to finish, then submit again"),
    # Where a job writes (C-6.5, C-11.1, C-13.2).
    "workdir-tmp": ("workdir is under /tmp", "pass --allow-tmp or use a durable workdir"),
    "isolated-review-root": ("an isolated review's root cannot be /, the account's home folder or a folder "
                             "that holds it", "pass -D with the folder under review"),
    "isolated-review-cwd": ("an isolated review cannot start in /, the account's home folder or a folder that "
                            "holds it", "pass -C with a neutral folder: an empty one outside any repository "
                                        "and outside /tmp"),
    "policy-workdir": ("{task} jobs write by policy, and {repository}",
                       "commit a baseline or run it from a repository, or pass -s read-only "
                       "to run it here without writing"),
    "writable-repository": ("writable jobs require a committed git repository",
                            "initialize a feature branch and commit a baseline, or pass -s read-only"),
    "review-publish": ("reviews cannot publish", "omit --push-branch"),
    "writable-branch": ("writable job refused on {branch}",
                        "Check out a task branch before submitting a writable job."),
    "inspect-workdir": ("could not inspect the workdir",
                        "submit again; raise caps.workspace_git_timeout_s if this repository is slow"),
    "inspect-writer": ("could not inspect the worktree of {job_id}", "submit again"),
    "output-path": ("cannot resolve output path", "remove the symlink loop or choose a different -o path"),
    "out-path-held": ("output path is held by another job", "use a different -o path or resolve quarantine"),
    "out-path-live": ("out_path is held by a live job", "use a different -o path or wait for its owner"),
    "path-lease": ("workdir is held by a live job", "wait for the current writer or choose another worktree"),
    "worktree-lease": ("worktree has a lease", "resolve its owner before reusing the workspace"),
    "worktree-writer": ("worktree is held by a live writable job ({job_id})",
                        "wait for the current writer or choose another worktree"),
    "conversation-writer": ("worktree is being written by a conversation turn ({job_id})",
                            "wait for the conversation's turn to end, or run the job in its own "
                            "worktree (without --in-place)"),
    "workspace-prepare": ("could not allocate the worktree; daemon.log has git's output",
                          "check repository and state-root permissions"),
    # C-6.20: a tree that needs cutting again while a lock, whoever took it, stands on its registration.
    "worktree-locked": ("the job's worktree needs cutting again and a lock stands on its registration",
                        "run git worktree unlock on it, then submit again"),
    "worktree-unproven": ("the job's worktree could not be proved safe to rebuild; daemon.log has details",
                           "preserve any work there and resolve the worktree before submitting again"),
    # C-6.8: entries git 2.55 would refuse, so the add could not carry its pinned `core.fsmonitor=false`.
    "worktree-git-config": ("git would refuse the daemon's GIT_CONFIG_COUNT entries, so no worktree can be "
                            "added; daemon.log has git's reason",
                            "correct or remove GIT_CONFIG_COUNT and its GIT_CONFIG_KEY_<n> and "
                            "GIT_CONFIG_VALUE_<n> entries where the daemon is started, then restart it"),
    # D-SH1 round 6 (C-6.6): a policy review's copy of its caller's uncommitted work.
    "uncommitted-copy": ("the caller's uncommitted files changed while they were copied", "submit again"),
    "uncommitted-apply": ("the caller's uncommitted changes could not be copied into the worktree",
                          "submit again, or pass -s read-only to review the checkout in place"),
    # One session's writers (C-6.4, C-6.5, C-23.54).
    "revive-writer": ("session has a live writable job ({job_id}) and a revive is a second instance of it",
                      "wait for {job_id}, or kill it before reviving or dispatching"),
    "unidentified-writer": ("session has a live writable job ({job_id}) and the submitting instance "
                            "cannot be identified",
                            "submit from the session's own shell (CLAUDE_PID), or wait for {job_id}"),
    "other-writer": ("session already has a live writable job ({job_id}) from another instance",
                     "dispatch from that instance, or wait for or kill {job_id}"),
    "writer-cap": ("session already holds {count} live writable jobs (caps.max_writable_per_session {limit})",
                   "wait for one to finish, or raise the cap in policy.json"),
    "writer-changed": ("session has a live writable job ({job_id}) this submission was not checked against",
                       "submit again"),
    "revive-held": ("session already has a live revive ({job_id})",
                    "subfleet runs show {job_id}, or kill it before reviving again"),
    "conversation-session": ("{session_verb} refused: session belongs to a conversation and continues only in its conversation",
                             CONVERSATION_FIX),
    # Parents, gates and reserves.
    "parent-cancelled": ("parent is cancelled", "submit an independent job"),
    "parent-child-cap": ("parent child budget exhausted (caps.max_child_jobs)",
                         "use a new parent job, or raise or remove the cap in policy.json"),
    "gate-round-held": ("gate already has a reserved peer round",
                        "wait for or explicitly abandon the existing gate round"),
    "gate-review-cwd": ("gate review cwd must be a neutral directory under the state root",
                        "allocate the peer cwd under SUBFLEET_HOME outside any repository"),
    # Resume and revive (C-12.9, C-26.13).
    "resume-parent": ("resume requires its source parent_job_id", None),
    "resume-conversation": ("resume refused: {job_id} is a conversation turn, and a conversation's "
                            "session continues only in its conversation", CONVERSATION_FIX),
    "resume-source-active": ("source job is still active or quarantined",
                             "wait for its completion or resolve containment before resuming"),
    "resume-no-attempt": ("source job has no provider attempt", "submit a fresh job"),
    "resume-no-session": ("source attempt has no recorded native session", "submit a fresh job"),
    "resume-retention": ("resume refused: {job_id} is being archived by retention", "retry in a minute"),
    "resume-mcp-mismatch": ("a resume starts its source's MCP servers (C-12.9)",
                            "resume without --mcp, or submit a fresh job naming the servers it needs"),
    "resume-mcp-unreadable": ("the source job's MCP servers cannot be read",
                              "submit a fresh job naming them with --mcp"),
    "continuation-manifest-unreadable": ("the resume or revive manifest could not be read",
                                         "check access to the job's manifest.json and resubmit"),
    "resume-identity-missing": ("resume source identity is missing", "resubmit the resume from the original job"),
    "resume-identity-mismatch": ("no policy entry serves the recorded model {model}",
                                 "add a resume_only entry with id {model} to the policy"),
    "resume-provider": ("{provider} cannot resume a session in place",
                        "use `subfleet sessions handoff` to continue this session"),
    "isolation-resume": ("isolated review cannot resume a contextual session", "submit a fresh isolated review job"),
    "isolation-resume-claude": ("isolated review cannot resume a contextual Claude session",
                                "submit a fresh isolated review job"),
    "isolation-resume-codex": ("isolated review cannot resume a contextual Codex thread",
                               "submit a fresh isolated review job"),
    # MCP servers (C-12.9).
    "mcp-read-only": ("a read-only job starts no MCP servers (C-12.9)",
                      "pass -s workspace-write for a job that needs them, or drop --mcp"),
    "mcp-provider": ("only a Claude launch starts MCP servers, and this job runs on {provider} (C-12.9)",
                     "pin a Claude model (-m opus, -m sonnet) or a --tier whose chain has one, or drop --mcp"),
    "mcp-chain": ("only a Claude launch starts MCP servers, and this job's chain from its tier has no "
                  "Claude model (C-12.9)",
                  "pin a Claude model (-m opus, -m sonnet) or a --tier whose chain has one, or drop --mcp"),
    "mcp-workdir-changed": ("the workdir no longer offers the requested MCP servers", "submit with a new request id"),
    "claude-mcp-config": ("the job's MCP config cannot give the servers it names",
                          "submit the job again with --mcp naming servers its workdir offers"),
    # Isolated review (C-6.5, C-23.3).
    "isolation-sandbox": ("isolated review requires -s read-only and -D REVIEW_ROOT",
                          "pass -I -s read-only -D REVIEW_ROOT"),
    "isolation-env": ("isolated review inherits {variable}",
                      "use an unmanaged review environment without {variable}"),
    "isolation-requirements": ("isolated Codex review has managed requirements",
                               "use a Codex lane without managed requirements"),
    "isolation-layer": ("isolated Codex review has an unsupported {layer} configuration layer",
                        "use a lane with no managed or nonempty {layer} configuration layer"),
    "isolation-inspect": ("cannot safely inspect isolated Codex configuration or MCP inventory",
                          "use a lane whose config layers and MCP inventory can be inspected"),
    # Host push (C-8.5).
    "push-dispatch-only": ("host push is supported for dispatch jobs", "submit a dispatch with --push-branch"),
    "push-read-only": ("host push needs a writable job: it writes its bundle in its workspace",
                       "pass -s workspace-write, or omit --push-branch"),
    "push-in-place-main": ("writable in-place jobs require a feature branch",
                           "choose a feature branch or omit --in-place"),
    "push-refused": ("host push refused; the daemon log names the check",
                     "omit --push-branch, or choose an unprotected branch in an allowed origin after "
                     "the hub enables push policy"),
    "push-location": ("workspace refused: {checkout_problem} ({errno_name})", "{checkout_fix}"),
    "push-checkout": ("host push workspace refused: {checkout_problem} ({errno_name})", "{checkout_fix}"),
    "push-workspace-gone": ("host push workspace disappeared after preparation",
                            "resubmit the job to rebuild its checkout"),
    # Providers, guards and credentials.
    "unknown-provider": ("unknown provider", None),
    "adapter-missing": ("{provider} adapter has no constructor", None),
    "guard-missing": ("Codex guard preflight is not installed", "install the Codex adapter and reviewed guard files"),
    "guard-preflight": ("Codex guard preflight refused the writable job ({guard_kind})", "rerun subfleet doctor"),
    # A verdict that rests on no answer says so, and never asks for a restore (C-14.2):
    # the fixes are `guard.preflight`'s own (`_TIMEOUT_FIX`, `_PROBE_FIX`).
    "guard-preflight-timeout": ("Guard preflight timed out: guard trust is unverified, not mismatched",
                                "Check local CPU/I/O pressure and daemon scheduling, then repeat the guard "
                                "preflight; raise CODEX_GUARD_PREFLIGHT_TIMEOUT (seconds, default 60) for the "
                                "daemon if Codex startup is legitimately slow on this machine. A timeout does "
                                "not establish guard-file or version drift; trust remains unverified."),
    "guard-preflight-probe": ("Guard preflight refused: the Codex app-server could not be probed; guard trust "
                              "is unverified, not mismatched",
                              "Read stderr_tail and exit_status in the attempt's guard-preflight.json (or run "
                              "`subfleet doctor --live`) for the app-server's own error; trust remains "
                              "unverified."),
    # C-14.2 (D-SH1 round 8): any review on Codex, read-only included; the fix is
    # `guard.preflight._PUBLISH_FIX`, word for word.
    "guard-preflight-publish": ("Codex guard preflight refused the review: the never-rules guard verified, but "
                                "Codex did not trust the review's publish hook",
                                "Read the hooks/list answer in the attempt's guard-preflight.json: it must list "
                                "<state root>/publish-guard/review-publish-hook once, enabled and trusted. subfleet "
                                "doctor does not check this hook. Until it verifies, run the review on a Claude "
                                "model (for example -m opus)."),
    "codex-guard-required": ("Writable Codex jobs require the never-rules guard",
                             "Run the guard trust preflight and supply its hooks override."),
    # C-12.12, D-FULL-ACCESS1: a full-access request the daemon or the Codex launch refuses.
    "codex-full-access-refused": ("full access requires a writable, non-isolated job of a supported kind",
                                  "use the sandbox supported by this job"),
    "full-access-kind": ("this job kind does not support full access", FULL_ACCESS_KIND_FIX),
    "full-access-isolated": ("an isolated review reads only, never with full access",
                             "pass -s read-only for an isolated review"),
    # Legacy reason retained in the handler vocabulary (C-16.2).
    "full-access-review": ("a review never runs with full access: its launch must not publish",
                           "pass -s workspace-write, or drop -s for the review's own worktree"),
    "full-access-policy": ("the policy does not allow full access for {task} jobs", FULL_ACCESS_FIX),
    "full-access-resume": ("a resume keeps its source's access; its source is not a full-access job",
                           "submit a new dispatch with -s danger-full-access"),
    "codex-publish-hook-required": ("Writable Codex reviews require the review publish hook",
                                    "Run the guard trust preflight with the publish hook and supply its hooks override."),
    # C-12.4, #221 review r2 P3-7: the installed hook is run once before launch.
    "publish-hook-self-test": ("the review publish hook did not deny a gh write when it was tested before launch",
                               "check that the hook's interpreter and the subfleet package it imports are in place "
                               "(daemon.log names the failure), then submit again"),
    "codex-home-mismatch": ("Codex credential home does not match the lane",
                            "Resolve CODEX_HOME from this lane's original home."),
    "codex-thread-id": ("Codex resume requires a thread id", "Use the original attempt's native_session_id and lane."),
    "turn-manifest": ("turn job has no turn manifest", "the dispatcher creates turn jobs"),
    "turn-guard": ("a Codex turn needs the verified never-rules guard", None),
    "api-key-home": ("API-key home refused", "log this lane into a subscription account"),
    "auth-json-unreadable": ("lane auth.json is unreadable", "log this lane in again"),
    "auth-json-not-object": ("lane auth.json is not an object", "log this lane in again"),
    "credential-env-inherited": ("lane environment credential names a variable every launch inherits",
                                 "store the lane OAuth token under a daemon variable no launch inherits"),
    "credential-env": ("could not resolve lane environment credential",
                       "set the lane's credential variable in the daemon environment to the lane OAuth token"),
    "credential-kind": ("unsupported credential kind for provider", None),
    # D-ST1: the test-only keychain guard (credentials.py); both of its raises read the same.
    "keychain-test-guard": ("refusing personal keychain read under pytest",
                            "provide an isolated credential runner or executable"),
    "credential-keychain": ("could not resolve lane keychain credential",
                            "unlock the configured credential store and verify the lane reference with agent-secret"),
    "claude-keychain-read": ("claude: could not read the lane keychain item",
                             "check the enrolled keychain item with agent-secret"),
    "claude-keychain-missing": ("claude: no keychain token for the lane",
                                "run claude setup-token while signed into the lane account, then store it "
                                "in the enrolled keychain item"),
    "claude-keychain-empty": ("claude: the lane keychain item is empty",
                              "re-enrol the lane with a fresh claude setup-token credential"),
    "claude-credential-kind": ("claude: unknown credential kind",
                               "a Claude lane is either kind 'keychain-token' or kind 'home'"),
    # Lanes: enrollment (C-1.3, C-1.4, C-10.6).
    "enroll-name": ("lanes enroll: name a credential (a home directory or a claude-quota-<email> keychain item)",
                    None),
    "enroll-credential": ("lanes enroll: the credential is neither a home directory nor a "
                          "claude-quota-<email> item", None),
    "enroll-owner": ("lanes enroll: owner must be v1 or v2", None),
    "enroll-bound": ("lanes enroll: the credential is already lane {lane_id}", "subfleet lanes list"),
    "enroll-quarantined": ("enrollment containment is quarantined; its lane remains fenced", None),
    "enroll-receipt": ("enrollment ended without an exit receipt", None),
    "reenroll-desktop": ("re-enrollment requires a non-desktop v2-owned lane", None),
    "reenroll-owner": ("re-enrollment cannot change ownership; use lanes transfer", None),
    "reenroll-changed": ("lane changed during re-enrollment", None),
    "reenroll-live-attempt": ("lane still has a live or quarantined attempt", None),
    "reenroll-lease": ("lane still has an execution lease", None),
    "reenroll-leased": ("lane acquired an execution lease during re-enrollment", None),
    "reenroll-identity": ("re-enrollment could not verify the existing account identity", None),
    "reenroll-account": ("re-enrollment found a different account; use a separate credential reference", None),
    "codex-enroll-home": ("Codex enrollment requires a subscription home",
                          "Use a Codex home signed into a paid ChatGPT subscription."),
    "codex-api-key": ("API-key Codex homes are refused",
                      "Sign into a paid ChatGPT subscription in the lane home and enroll again."),
    "codex-token-missing": ("Codex home has no readable subscription token",
                            "Sign into a paid ChatGPT subscription in the lane home and enroll again."),
    "codex-free-plan": ("Free ChatGPT plans are refused",
                        "Sign into a paid ChatGPT subscription in the lane home and enroll again."),
    "codex-account-missing": ("Codex home has no account id or email",
                              "Sign into a paid ChatGPT subscription in the lane home and enroll again."),
    "claude-credential-provider": ("claude: the credential is for another provider",
                                   "enrol a Claude credential with the Claude adapter"),
    "claude-authenticate": ("claude: the credential did not authenticate",
                            "run claude setup-token while signed into the lane account, then store it "
                            "in the enrolled keychain item"),
    # C-9.3: Claude Code's refusal, its causes unasserted. The line is quoted only when it
    # is one Claude Code was recorded printing, and the fix is `claude.ORG_BLOCK_CAUSES`.
    "claude-subscription-refused": ('claude: Claude Code refused subscription access for this account: '
                                    '"{claude_refusal}" (error kind {error_kind})', CLAUDE_REFUSAL_CAUSES),
    "claude-account-mismatch": ("claude: the credential reference and the signed-in account do not match",
                                "rebind the lane to the account its credential really holds (C-1.3)"),
    "claude-account-missing": ("claude: cannot determine the account for the credential",
                               "name the keychain item claude-quota-<email>, or point the lane at a home "
                               "whose .claude.json carries oauthAccount.emailAddress"),
    "claude-profile-account": ("claude: the profile endpoint answered without naming an account",
                               "retry enrolment; if it persists, the credential is not a Claude Code OAuth "
                               "token and cannot be bound to an account (C-10.6)"),
    # Lanes: holds, releases and transfers (C-9.6, C-10.4).
    "unknown-lane": ("lanes {action}: unknown lane {lane_id}", "subfleet lanes list"),
    "hold-until-past": ("lanes hold: --until must be in the future; hold is not in force", None),
    "hold-until": ("lanes hold: --until must be an ISO 8601 instant", None),
    # The rule a note broke (`contracts.hold_note`), never the note (review r1 of #263).
    "hold-note": ("lanes hold: {hold_rule}", None),
    "release-limits-note": ("lanes release --limits: --note is required", None),
    "release-limits-none": ("lanes release --limits: no open provider-limit or credits closures", None),
    "release-limits-reported": ("lanes release --limits: reported clock; provider clocks cannot be released by hand",
                                None),
    "bump-not-allowed": ("bump: this caller is not allowed by admission.bump_callers", None),
    "bump-unknown-job": ("bump: no such job", None),
    "bump-not-waiting": ("bump: only a queued or waiting detached job can be bumped", None),
    "bump-cap": ("bump: two jobs already have live priority bumps", None),
    # Tasks: an operator's hold on one task at admission (C-11.10, D-TASKHOLD1).
    "unknown-task": ("tasks: unknown task {task}",
                     "name a task the policy's chains route; subfleet run --help lists them"),
    "task-hold-note": ("tasks hold: --note is required: one line of printable characters, at most 160, "
                       "and no credential", None),
    "task-hold-until": ("tasks hold: --until must be a later ISO 8601 instant", None),
    "task-hold-condition": ("tasks: hold note does not match --if-note-prefix", None),
    "tasks-target": ("tasks: choose a task or --sandbox workspace-write, never both", None),
    "tasks-action": ("tasks: the action is list, hold or release", None),
    "transfer-lane": ("lanes transfer: name a lane", None),
    "transfer-owner": ("lanes transfer: --to must be v1 or v2", None),
    "transfer-blocked": ("lanes transfer: the lane cannot move yet; the dry run's blocker says why",
                         "subfleet lanes transfer <lane> --to v2 --dry-run shows the plan"),
    "transfer-held": ("lanes transfer: lane {lane_id} is held (credential-refused={lane_variable}): "
                      "it holds no credential to move",
                      "point the lane at a daemon variable no launch inherits in lanes.json (same lane id, "
                      "provider and account), restart the daemon, then transfer it"),
    "transfer-live": ("lanes transfer: the lane has live work",
                      "wait for its work or containment to finish, then run this again"),
    "transfer-v1-edit": ("lanes transfer: this transfer edits a v1 roster file",
                         "re-run with --i-understand-v1-edit (a backup is written beside it)"),
    "transfer-roster": ("lanes transfer: a roster file cannot be read or edited safely; "
                        "the daemon log names it", None),
    "transfer-lanes-json": ("lanes transfer: lanes.json is not valid JSON; refusing to edit it",
                            "repair lanes.json or remove it"),
    "transfer-relocate": ("lanes transfer: could not relocate the lane home; the daemon log names both paths",
                          "move it by hand and run this again; the re-run sees the home already in place "
                          "and finishes the record and the flip"),
    # Operator commands (C-19).
    "errors-hours": ("errors: --hours must be a finite positive number", None),
    "errors-hours-range": ("errors: --hours is outside the supported date range", None),
    "operations-target": ("name a lane or all", None),
    "unknown-provider-lane": ("unknown {provider} lane {lane_id}", "subfleet lanes list"),
    "operations-dry-run": ("dry_run must be a boolean", None),
    "canonical-model": ("canonical-model: name a model", None),
    "desktop-login": ("desktop login is never a Subfleet lane operation", None),
    "login-lane": ("login codex: name one existing lane", None),
    "login-owner": ("transfer this lane to v2 before re-enrollment", None),
    "login-enabled": ("login requires a disabled lane; healthy bindings are not replaced", None),
    "login-busy": ("lane still has live work or an execution lease", None),
    "cards-target": ("cards: the only target is 'refresh'", None),
    "operations-command": ("unknown operator command", None),
    # Retention's delete path (C-8.7, d2660).
    "retention-delete-action": ("retention delete: action must be dry-run, apply, status or stop", None),
    "retention-delete-dormant": ("retention delete: retention is dormant (SUBFLEET_RETENTION_DORMANT=1)", None),
    "retention-delete-limit": ("retention delete: --limit must be a positive integer", None),
    "retention-delete-request": ("retention delete: the request is invalid",
                                 "check it with subfleet retention delete --request FILE --dry-run, "
                                 "which names the field"),
    "retention-delete-busy": ("retention delete: a request is already running",
                              "wait for it, or stop it with subfleet retention delete --stop"),
    # Notices, pings and sessions (C-15.8, C-23.39).
    "notice-ack-fingerprints": ("notice.ack: give one fingerprint per id, or none", None),
    "notice-ack-fingerprint-type": ("notice.ack: every fingerprint is a string, as the listing gives it", None),
    "notice-withdraw-fingerprints": ("notice.withdraw: give one fingerprint per id, or none", None),
    "notice-withdraw-fingerprint-type": ("notice.withdraw: every fingerprint is a string, as the listing gives it",
                                         None),
    "notice-withdraw-job": ("notice.withdraw: a job's notice is its terminal record and is acknowledged, "
                            "never withdrawn (C-15.8)", "subfleet notices --session <id> --ack"),
    "notice-state": ("unknown notice state", None),
    "ping-text": ("ping: text must be a string (C-15.8)", None),
    "ping-session": ("ping: no session named, and alerts.operator_session is not set; a notice addressed "
                     "to no session is never read (C-15.8)", "name the session: subfleet ping --session <id> TEXT"),
    "sessions-id": ("sessions {action}: session_id is required", None),
    "sessions-action": ("unknown sessions action", None),
}

# reason -> less specific forms, tried in order when a value fails its check.
# The last form of every reason that names a value names none.
LESS_SPECIFIC: dict[str, tuple[tuple[str, str | None], ...]] = {
    "review-round-held": (("review: the next round is held by an active job",
                            "wait for that review to finish, then submit again"),),
    "review-round-limit": (("review: this subject has had 4 rounds; a fifth needs a person. "
                            "Hand the PR to its hub (~/reviews/hubs.md) or queue a decision for Max.", None),),
    "conversation-session": (("session belongs to a conversation and continues only in its conversation", CONVERSATION_FIX),),
    "push-location": (("workspace refused: {checkout_problem}", "{checkout_fix}"),
                      ("workspace refused; the daemon log names the check", "choose a committed feature branch in a full clone")),
    "push-checkout": (("host push workspace refused: {checkout_problem}", "{checkout_fix}"),
                      ("host push workspace refused; the daemon log names the check",
                       "resubmit from a full clone whose origin and HEAD still name the commit to start from, or omit --push-branch")),
    "guard-preflight": (("Codex guard preflight refused the writable job", "rerun subfleet doctor"),),
    "unknown-job": (("unknown job", None),),
    "different-payload": (("request id already used with a different payload", None),),
    "unknown-pinned-model": (("unknown pinned model {model!r}", HANDLER_MESSAGES["unknown-pinned-model"][1]),
                             ("unknown pinned model", HANDLER_MESSAGES["unknown-pinned-model"][1])),
    "resume-only-model": (("the pinned model is resume-only", "choose a model from models.list for new work"),),
    "needs-shell": (("needs a shell: the pinned launch runs without one", HANDLER_MESSAGES["needs-shell"][1]),),
    "full-access-policy": (("the policy does not allow full access for this job", FULL_ACCESS_FIX),),
    "policy-workdir": (("these jobs write by policy, and {repository}", HANDLER_MESSAGES["policy-workdir"][1]),
                       ("these jobs write by policy, outside a committed repository",
                        HANDLER_MESSAGES["policy-workdir"][1])),
    "writable-branch": (("writable job refused on a protected branch", HANDLER_MESSAGES["writable-branch"][1]),),
    "inspect-writer": (("could not inspect a live writer's worktree", "submit again"),),
    "worktree-writer": (("worktree is held by a live writable job", HANDLER_MESSAGES["worktree-writer"][1]),),
    "conversation-writer": (("worktree is being written by a conversation turn",
                             HANDLER_MESSAGES["conversation-writer"][1]),),
    "revive-writer": (("session has a live writable job and a revive is a second instance of it",
                       "wait for the live job, or kill it before reviving or dispatching"),),
    "unidentified-writer": (("session has a live writable job and the submitting instance cannot be identified",
                             "submit from the session's own shell (CLAUDE_PID), or wait for the live job"),),
    "other-writer": (("session already has a live writable job from another instance",
                      "dispatch from that instance, or wait for or kill the live job"),),
    "writer-cap": (("session already holds its allowed live writable jobs (caps.max_writable_per_session)",
                    HANDLER_MESSAGES["writer-cap"][1]),),
    "writer-changed": (("session has a live writable job this submission was not checked against",
                        "submit again"),),
    "revive-held": (("session already has a live revive",
                     "inspect or kill the live job before reviving again"),),
    "resume-conversation": (("resume refused: a conversation's session continues only in its conversation",
                             HANDLER_MESSAGES["resume-conversation"][1]),),
    "resume-retention": (("resume refused: the source job is being archived by retention", "retry in a minute"),),
    "resume-provider": (("provider cannot resume a session in place", HANDLER_MESSAGES["resume-provider"][1]),),
    "resume-identity-mismatch": (("resume source identity is missing or does not match this attempt",
                                  "resubmit the resume from the original job"),),
    "mcp-provider": (("only a Claude launch starts MCP servers (C-12.9)", HANDLER_MESSAGES["mcp-provider"][1]),),
    "isolation-env": (("isolated review inherits a managed settings variable",
                       "use an unmanaged review environment"),),
    "isolation-layer": (("isolated Codex review has an unsupported configuration layer",
                         "use a lane with no managed or nonempty configuration layer"),),
    "adapter-missing": (("provider adapter has no constructor", None),),
    "enroll-bound": (("lanes enroll: the credential is already bound to a lane", "subfleet lanes list"),),
    "hold-note": ((f"lanes hold: {HOLD_NOTE_RULE}", None),),
    "unknown-lane": (("lanes {action}: unknown lane", "subfleet lanes list"),
                     ("lanes: unknown lane", "subfleet lanes list")),
    "transfer-held": (("lanes transfer: lane {lane_id} is held: its credential variable is one no lane "
                       "may name, so it holds no credential to move", HANDLER_MESSAGES["transfer-held"][1]),
                      ("lanes transfer: the lane is held: its credential variable is one no lane may name, "
                       "so it holds no credential to move", HANDLER_MESSAGES["transfer-held"][1])),
    "unknown-provider-lane": (("unknown {provider} lane", "subfleet lanes list"),
                              ("unknown lane", "subfleet lanes list")),
    "sessions-id": (("sessions: session_id is required", None),),
    "unknown-task": (("tasks: unknown task", HANDLER_MESSAGES["unknown-task"][1]),),
    "claude-subscription-refused": (
        ('claude: Claude Code refused subscription access for this account: "{claude_refusal}"',
         CLAUDE_REFUSAL_CAUSES),
        ("claude: Claude Code refused subscription access for this account (error kind {error_kind})",
         CLAUDE_REFUSAL_CAUSES),
        ("claude: Claude Code refused subscription access for this account", CLAUDE_REFUSAL_CAUSES)),
}

FALLBACK: tuple[str, None] = ("operation: request was refused", None)

#: `details` key a by-policy refusal carries (d261): the task whose policy made the job write.
BY_POLICY = "by_policy"
_BY_POLICY_FIX = "pass -s read-only"

#: `details` key an `unknown-pinned-model` refusal of a resume carries (C-12.4): the pin
#: is its source attempt's, which the caller cannot change, so the repair is a fresh job.
RESUME_PIN = "resume_pin"
RESUME_PIN_FIX = "submit a fresh job: a resume always runs on its source's model"

_MODEL_TOKEN = re.compile(r"[A-Za-z0-9._+:/@\[\]-]+")

_SHAPES = {
    # Only rendered with !r. A malformed pin can include surrounding whitespace.
    "pin": re.compile(r"(?s).{0,200}\Z"),
    "review_subject": re.compile(r"[^\x00-\x1f\x7f]{1,2000}\Z"),
    "job_id": re.compile(r"[0-9]{8}-[0-9]{6}-[a-z0-9-]{1," + str(JOB_ID_SLUG_MAX) + r"}\Z"),
    "lane_id": re.compile(r"(?:codex|claude|agy)-[1-9][0-9]{0,8}\Z"),
    # A policy task name; the policy file is the operator's, the value still has a shape.
    "task": re.compile(r"[a-z][a-z0-9-]{0,39}\Z"),
    "model": re.compile(r"[a-z][a-z0-9._-]{0,79}\Z"),
}


#: A guard preflight verdict kind (`guard.preflight`) and its repair (C-14.2): the
#: kinds `checked` admits are this table's, so each one renders its own repair.
GUARD_REPAIRS = {
    "trust": "rerun subfleet doctor",
    "version": "install the supported Codex version, then rerun subfleet doctor",
    "config": "correct the guard preflight configuration, then rerun subfleet doctor",
    "environment": "restore the required directories and binaries, then rerun subfleet doctor",
}


def _choices() -> dict[str, tuple[str, ...]]:
    from .adapters.claude import SUBSCRIPTION_REFUSAL_LINES
    from .adapters.claude_stream import AUTH_ERROR_KINDS
    from .adapters.isolation import CODEX_LAYERS, MANAGED_ENV
    from .launch_env import ALLOWED_NAMES, SESSION_PROBE_NAMES, TEST_SESSION_NAMES, refused_reference
    return {
        # `lanes` actions, then `sessions` actions: the daemon names them, never the caller.
        "action": ("hold", "release", "release --limits", "transfer", "retire", "unretire", "revived", "nudged"),
        # `lanes hold --note`: the rule a note broke, each a contract text (C-9.6).
        "hold_rule": (HOLD_NOTE_RULE, HOLD_NOTE_CREDENTIAL_RULE),
        "repository": ("this repository has no commit yet", "this directory is not a git repository"),
        "variable": MANAGED_ENV,
        "layer": CODEX_LAYERS,
        "branch": ("main", "master"),
        "provider": ("claude", "codex", "agy"),
        "sandbox": tuple(sandbox.value for sandbox in Sandbox),
        "session_verb": ("resume", "revive"),
        "guard_kind": tuple(GUARD_REPAIRS),
        "checkout_problem": tuple(message for message, _ in CHECKOUT_REFUSALS.values()),
        "checkout_fix": tuple(fix for _, fix in CHECKOUT_REFUSALS.values()),
        "errno_name": tuple(errno.errorcode.values()),
        # C-9.3: a Claude credential or organisation error kind, and a refusal line a
        # recorded stream shows Claude Code printing, each matched whole, never free text.
        "error_kind": AUTH_ERROR_KINDS,
        "claude_refusal": SUBSCRIPTION_REFUSAL_LINES,
        # D-ENV2: a held lane's variable, a name and never a value: each listed,
        # session or probe name that is refused. A harness hook is not listed, so
        # its refusal takes the next form, which names none.
        "lane_variable": tuple(sorted(name for name in (*ALLOWED_NAMES, *TEST_SESSION_NAMES, *SESSION_PROBE_NAMES)
                                      if refused_reference(name))),
    }


_COUNTS = ("count", "limit")


def value_names() -> frozenset[str]:
    """Every value name a template may format; each has a check (`checked`)."""
    return frozenset((*_choices(), *_SHAPES, *_COUNTS))


def fields(template: str | None) -> tuple[str, ...]:
    """The value names a template formats."""
    if template is None:
        return ()
    return tuple(name for _, name, _, _ in string.Formatter().parse(template) if name is not None)


def checked(name: str, value: Any) -> bool:
    """Is `value` one this module renders for `name`? Only exact types are read."""
    if name in _COUNTS:
        return type(value) is int and 0 <= value < 10 ** 9
    if type(value) is not str:
        return False
    if name == "review_subject" and not value.isprintable():
        return False
    choices = _choices()
    if name in choices:
        return value in choices[name]
    shape = _SHAPES.get(name)
    if shape is None or shape.fullmatch(value) is None:
        return False
    # Read from each hyphen as well: a job id's slug is the caller's name (review r6, P2).
    return not ids.holds_credential(value)


def archive_name(job_id: str, name: Any) -> bool:
    """Only the requested id or a collision suffix from Retirement._archive_name."""
    return (type(name) is str and len(name) <= 255 and name.startswith(job_id)
            and (name == job_id or re.fullmatch(r"\.(?:[2-9]|[1-9][0-9]+)", name[len(job_id):]) is not None))


def retirement_stamp(when: Any) -> bool:
    if type(when) is not str or len(when) != 20 or not when.isascii():
        return False
    try:
        datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ")
        return True
    except ValueError:
        return False


def retirement_outcome(state: Any, rc: Any) -> bool:
    if state is None:
        return rc is None
    return (type(state) is str and state in JobState and JobState(state).terminal
            and (rc is None or type(rc) is int and -(2 ** 31) <= rc < 2 ** 31))


def retired_job_details(details: Any) -> dict[str, Any] | None:
    """Only checked archive names, UTC stamps and terminal outcomes (C-16.2)."""
    if type(details) is not dict or not checked("job_id", details.get("job_id")):
        return None
    job_id = details["job_id"]
    if set(details) == {"job_id", "archives"}:
        names = details["archives"]
        if (type(names) is list and len(names) > 1 and all(archive_name(job_id, n) for n in names)
                and len(set(names)) == len(names)):
            return {"job_id": job_id, "archives": names.copy()}
        return None
    stamp = "retired_at" if "retired_at" in details else "archived_at"
    if set(details) - {"archive"} != {"job_id", stamp, "state", "rc"}:
        return None
    if not archive_name(job_id, details.get("archive", job_id)) or not retirement_stamp(details[stamp]):
        return None
    if not retirement_outcome(details["state"], details["rc"]):
        return None
    return details.copy()


def task_hold_condition_details(details: Any) -> dict[str, Any] | None:
    """A checked blocking hold for the wire (C-11.10).

    A blocking hold has the same four keys and types as a hold reply. This is
    deliberately apart from the generic template values: no free-text value is
    added to that vocabulary. Notes pass the hold's shape checks and its whole
    credential scrubber; supported notes therefore stay as status shows them.
    """
    from . import task_holds
    from .sessions.handoff import scrub_secrets

    if type(details) is not dict or set(details) != {"task_hold"}:
        return None
    hold = details["task_hold"]
    if type(hold) is not dict:
        return None
    field = "sandbox" if "sandbox" in hold else "task"
    if set(hold) != {field, "until", "note", "since"}:
        return None
    task, until, note, since = (hold[name] for name in (field, "until", "note", "since"))
    if field == "sandbox" and task != task_holds.SANDBOX:
        return None
    if (type(task) is not str or not task or not task.isprintable() or ids.holds_credential(task)
            or type(until) is not str or (since is not None and type(since) is not str)
            or type(note) is not str or len(note) > task_holds.NOTE_MAX or not note.isprintable()):
        return None
    try:
        task_holds.instant(until)
        if since is not None:
            task_holds.instant(since)
    except (ValueError, TypeError, OverflowError):
        return None
    clean, _ = scrub_secrets(note, strip_reminders=True, whole=True)
    if ids.holds_credential(clean):
        return None
    return {"task_hold": {field: task, "until": until, "note": clean, "since": since}}


def _model_choices(models: Any) -> dict[str, str]:
    """Check both sides of each name/ID pair before including it in public text."""
    if type(models) is not dict:
        return {}
    return {name: model_id for name, model_id in models.items()
            if all(type(v) is str and v.strip() and not ids.holds_credential(v)
                   for v in (name, model_id))}


def _model_text(value: str) -> str:
    """Keep ordinary identifiers bare. Quote whitespace, delimiters and controls."""
    return value if _MODEL_TOKEN.fullmatch(value) else repr(value)


def render(reason: Any, details: Any = None) -> tuple[str, str | None]:
    """The public message and fix for a handler refusal's reason and details."""
    if type(reason) is not str or reason not in HANDLER_MESSAGES:
        return FALLBACK
    details = details if type(details) is dict else {}
    for message, fix in (HANDLER_MESSAGES[reason], *LESS_SPECIFIC.get(reason, ())):
        names = (*fields(message), *fields(fix))
        if all(checked(name, details.get(name)) for name in names):
            values = {name: details[name] for name in names}
            message, fix = message.format(**values), fix.format(**values) if fix is not None else None
            break
    else:                                   # unreachable while the last forms name no value
        return FALLBACK
    if reason == "unknown-job" and retired_job_details(details) and "archives" not in details:
        name = details.get("archive", details["job_id"])
        fix = f"subfleet retention restore {name} --to <folder>"
    if reason == "task-hold-condition":
        checked_hold = task_hold_condition_details(details)
        if checked_hold is not None:
            hold = checked_hold["task_hold"]
            target = f"sandbox {hold['sandbox']}" if "sandbox" in hold else f"task {hold['task']}"
            message += f": {target}, until {hold['until']}, note {hold['note']!r}"
            if hold['since'] is not None:
                message += f", since {hold['since']}"
    if reason == "guard-preflight" and checked("guard_kind", details.get("guard_kind")):
        kind = details["guard_kind"]
        if kind == "trust":
            message += "; verify hook SHA-256, TRUST and the pinned Codex version"
        # The renderer never raises: a kind admitted without a repair gets the generic one.
        fix = GUARD_REPAIRS.get(kind, HANDLER_MESSAGES["guard-preflight"][1])
    if reason == "unknown-pinned-model":
        choices = _model_choices(details.get("models"))
        if choices:
            message += "; policy models: " + ", ".join(
                f"{_model_text(name)} ({_model_text(mid)})" for name, mid in choices.items())
        # release/217 classifies these substrings before consulting the code.
        # Escape one character inside each marker, even in a policy name or ID.
        message = message.replace("'policy' is not a valid Sandbox", r"'policy' is not a valid \x53andbox")
        message = message.replace("unknown op", r"unknown \x6fp")
        pin = values.get("pin", "")
        trimmed = pin.strip()
        if details.get(RESUME_PIN) is True:
            fix = RESUME_PIN_FIX
        elif trimmed != pin and trimmed in choices:
            fix = f"did you mean {trimmed!r}?"
    if reason == "full-access-policy":
        fix = full_access_policy_fix(details)
    if details.get(BY_POLICY) is True:
        # d261: a writer's refusal of a job its caller did not ask to write.
        task = details.get("task") if checked("task", details.get("task")) else "these"
        message = f"{message} ({task} jobs write by policy)"
        fix = (fix + "; or " if fix else "") + _BY_POLICY_FIX
    return message, fix


def check_fresh_model(policy: dict, short: str) -> None:
    """C-11.11: a new job or conversation must use a model available for fresh work."""
    from .adapters.base import AdapterError
    from .policy import default_model

    entry = policy["models"][short]
    if entry.get("resume_only"):
        details = {"model": default_model(policy, entry["provider"])}
        message, fix = render("resume-only-model", details)
        raise AdapterError(message, code=7, fix=fix, reason="resume-only-model", details=details)


def refusal(code: int, message: str, fix: str | None = None) -> dict[str, Any]:
    return {"ok": False, "code": int(code), "message": message, "fix": fix}


def handler_refusal(error: BaseException) -> tuple[str, str | None]:
    """Reconstruct public text without rendering an exception or its repair."""
    return render(getattr(error, "reason", None), getattr(error, "details", None))


def by_policy(details: dict | None, task: str | None) -> dict:
    """`details` marked as a refusal of a job that writes because its task's policy says so."""
    return {**(details if type(details) is dict else {}), BY_POLICY: True, "task": task}


def refusal_detail(error: BaseException) -> str:
    """A refusal as a job's records keep it (its notice, an attempt's detail): the
    public message and fix (`protocol.refusal_text`), as the wire would show them."""
    from .protocol import refusal_text
    message, fix = refusal_text(error)
    return message + (f"; fix: {fix}" if fix else "")


#: An exception class name a record may carry; anything else reads as `Exception`.
_CLASS_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def class_name(error: BaseException) -> str:
    name = type(error).__name__
    return name if _CLASS_NAME.match(name) else "Exception"


def errno_text(error: BaseException) -> str | None:
    """`[Errno N] <os.strerror(N)>` for an OS error with a known errno, else None."""
    number = getattr(error, "errno", None) if isinstance(error, OSError) else None
    if type(number) is not int or number not in errno.errorcode:
        return None
    return f"[Errno {number}] {os.strerror(number)}"


def fixed_error(error: BaseException) -> str:
    """An exception as a record a client reads may name it (C-25.7): its class name,
    and for an OS error its validated errno and `os.strerror` text; never its
    message, args or filename, which `scrubbed_words` gives daemon.log."""
    text = errno_text(error)
    return class_name(error) + (f": {text}" if text else "")


#: How much of one diagnostic daemon.log keeps.
LOG_LINE_MAX = 2000


def scrubbed_line(text: str, limit: int = LOG_LINE_MAX) -> str:
    """`text` for the local daemon.log only: scrubbed whole, folded, scrubbed again
    and cut without splitting a marker (C-25.5, `suggestions.scrubbed_line`)."""
    from .conversations.suggestions import scrubbed_line as line
    return line(text, limit)


def scrubbed_words(error: BaseException) -> str:
    """An exception's own words, `<class>: <text>`, for the local daemon.log only
    (`scrubbed_line`); its class alone when its text cannot be rendered."""
    try:
        text = f"{class_name(error)}: {error}"
    except Exception:                       # noqa: BLE001 - what cannot be rendered is not logged
        return class_name(error)
    return scrubbed_line(text)


def detail_line(op: str, error: BaseException, *, subject: str = "request") -> str | None:
    """A refusal's own words as daemon.log keeps them, scrubbed whole first (C-25.7):
    what its public template leaves out, such as which host-push check refused,
    which roster file a transfer could not read, or the OS error an argument check
    met. `subject` and `op` say what was refused: `request show`, or `job <id>` for
    a refusal a job's records keep. None when the template is all there is, or the
    words cannot be rendered."""
    from .protocol import REFUSAL_MESSAGES
    reason = getattr(error, "reason", None)
    try:
        words = str(error)
        if type(reason) is str and reason in REFUSAL_MESSAGES and words == REFUSAL_MESSAGES[reason]:
            return None                     # a request error: its template is all there is
        text = f"{subject} {op} refused ({class_name(error)}): {words}"
        fix = getattr(error, "fix", None)
        if fix:
            text += f"; fix: {fix}"
    except Exception:                       # noqa: BLE001 - what cannot be rendered is not logged
        return None
    return scrubbed_line(text)


def log_detail(log, op: str, error: BaseException, *, subject: str = "request") -> None:
    """`detail_line`, for the local daemon.log only."""
    line = detail_line(op, error, subject=subject)
    if line is not None:
        log.info("%s", line)
