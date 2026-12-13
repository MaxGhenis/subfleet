"""A text over the scrubber's budget keeps a scrubbed head and tail (C-23.14, C-23.36,
C-25.5); credential-read suppression classifies an input of any size (C-23.14).

Review of 7da13417, finding 2: the 262,144-character cap had replaced a whole text
with one marker: a long answer or thinking block vanished from the timeline, a
brief over the cap was dispatched as the marker alone, and any tool input over it
was shown as a credential read. These tests hold the replacement to what a scrub of
the whole text would remove (a differential property against it), to its limit, to
its work bound, and to the old behavior within the budget. The blocks that span
lines are resolved over the whole text, since a key or reminder longer than any
lookbehind had shown through a first design's tail (review of the fix, F1, F2).

`test_wrapper_flag_runs_are_matched_in_linear_time` compares the matcher's CPU on
two input sizes (`tests.cpu_scaling`). It detects super-linear growth, a quadratic
regression, and not a constant-factor slowdown (#230 review r1;
`tests/unit/test_cpu_scaling.py` pins that scope). Its one absolute bound, the
original 0.5 s of CPU at 64 KiB, is far above what the call costs, so it catches
only a gross slowdown.

`Zq…` strings are made-up values shaped like secrets; none is, or was, a credential.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

import hypothesis
import hypothesis.strategies as st
import pytest

from subfleet.conversations import redact
from subfleet.policy import DEFAULT_POLICY_PATH, HANDOFF_BRIEF_MAX_CHARS, PolicyError, load_policy
from subfleet.sessions import handoff, scrub_release
from tests import regex_reads
from tests.cpu_scaling import COUNT_GROWTH_MAX, GROWTH_RATIO_MAX

BUDGET = handoff.MAX_SCRUB_CHARS
HEAD = handoff.EXCERPT_CHARS
TAIL = handoff.EXCERPT_CHARS
PROSE = "ordinary words in a line of prose, with nothing in it worth hiding\n"


def prose(n: int, line: str = PROSE) -> str:
    """Exactly `n` characters of ordinary lines (the last one may be cut)."""
    return (line * (n // len(line) + 1))[:n]


def around(position: int, shape: str, total: int, *, before: str = "", after_line: str = PROSE) -> str:
    """`total` characters of prose with `shape` starting at `position`."""
    text = before + prose(position - len(before)) + shape
    return text + prose(total - len(text), after_line)


# --- within the budget: exactly scrub, then truncate ------------------------------------

FRAGMENTS = st.sampled_from([
    "password = ", "\"hunter2Zq9\"", "Bearer ", "Zq1abcdef99", "\n", " ", "=", ":", "api_key",
    "-----BEGIN PRIVATE KEY-----\n", "-----END PRIVATE KEY-----\n", "<system-reminder>",
    "</system-reminder>", "Authorization: ", "token", "sk-ant-" + "A" * 20, "ordinary text ",
    "data:image/png;base64,", "QUJD" * 10, "https://user:Zq7pass@host/", "--password ",
])


def _bound_path(scrubbed: str, limit: int) -> str:
    """Which of `truncate`'s paths a limit takes for a text within the budget."""
    length = len(scrubbed.strip())
    if length <= limit:
        return "within the budget: not cut"
    marker = f"\n… [{length - limit:,} characters omitted] …\n"
    return "within the budget: cut" if limit > len(marker) else "within the budget: elided"


@hypothesis.settings(max_examples=200, deadline=None)
@hypothesis.given(parts=st.lists(FRAGMENTS, max_size=40), limit=st.integers(0, 400),
                  strip=st.booleans())
def test_within_the_budget_it_is_scrub_then_truncate(parts, limit, strip):
    """C-23.36: the bounded scrub changes nothing for a text within the budget."""
    text = "".join(parts)
    scrubbed, count = handoff.scrub_secrets(text, strip_reminders=strip)
    hypothesis.event(_bound_path(scrubbed, limit))
    assert handoff.scrub_bounded(text, limit, strip_reminders=strip) == (handoff.truncate(scrubbed, limit), count)
    assert handoff.scrub_bounded(text, None, strip_reminders=strip) == (scrubbed, count)


@hypothesis.settings(max_examples=200, deadline=None)
@hypothesis.given(parts=st.lists(FRAGMENTS, min_size=1, max_size=40), short=st.integers(1, 200),
                  strip=st.booleans())
def test_within_the_budget_a_text_its_limit_cuts_is_the_whole_scrub_cut(parts, short, strip):
    """C-23.36 (#239 round 9): the property above with a limit `short` characters under
    the length of the whole-text scrub, so that every case is cut or elided (CI run
    40545353102's case is cut, and only some of the property's are): the bounded scrub is
    that scrub, cut, and is release's wherever the two scrubbers write the same."""
    text = "".join(parts)
    scrubbed, count = handoff.scrub_secrets(text, strip_reminders=strip)
    hypothesis.assume(scrubbed.strip())
    limit = max(0, len(scrubbed.strip()) - short)
    hypothesis.event(_bound_path(scrubbed, limit))
    out = handoff.scrub_bounded(text, limit, strip_reminders=strip)
    assert out == (handoff.truncate(scrubbed, limit), count)
    if scrub_release.scrub_secrets(text, strip_reminders=strip)[0] == scrubbed:
        assert out[0] == scrub_release.scrub_bounded(text, limit, strip_reminders=strip)[0]


def test_within_the_budget_ci_40545353102_password_thrice_at_30_is_scrub_then_truncate():
    """C-23.36, CI run 40545353102's counterexample to the property above (#239 round 9):
    a text within the budget that its limit cuts is the whole-text scrub, cut. Round 8
    composed release's cut pieces instead, each kept for the runs the head's scrub of the
    whole text holds; that scrub holds no `p`, the piece release's cut leaves of
    `password`, so the piece became `[REDACTED]` and the result was cut again:
    `[`, then 9 characters omitted. Both scrubbers write the same here, so the result is
    release's too."""
    text = "password = " * 3
    for strip in (False, True):
        assert handoff.scrub_secrets(text, strip_reminders=strip) == ("password = [REDACTED] = [REDACTED] = ", 2)
        assert handoff.scrub_bounded(text, 30, strip_reminders=strip) == ("p\n… [6 characters omitted] …\n=", 2)
        assert handoff.scrub_bounded(text, 30, strip_reminders=strip) == \
            scrub_release.scrub_bounded(text, 30, strip_reminders=strip)
    assert handoff.clean(text, 30) == ("p\n… [6 characters omitted] …\n=", 2)


# --- over the budget: what the excerpts keep ------------------------------------------

def test_an_oversized_text_keeps_a_scrubbed_head_and_tail_within_the_work_bound(monkeypatch):
    """C-23.14, C-25.5: the head and the tail of a long block survive, scrubbed, joined by one
    marker that gives release's count of the characters left out (until #239 round 10 a second
    cut wrote one that counted 6 or 13, review r9b P2-1), and no matcher is given more than
    one excerpt."""
    seen: list[int] = []
    real = handoff._scrub
    monkeypatch.setattr(handoff, "_scrub", lambda text, strip: (seen.append(len(text)), real(text, strip))[1])
    text = ('first line, api_key = "Zq1headsecret99"\n' + prose(400_000)
            + 'last lines, password = "Zq2tailsecret99"\n' + prose(2_000))
    out, count = handoff.scrub_bounded(text, redact.TEXT_EVENT_MAX, strip_reminders=True)
    assert len(out) <= redact.TEXT_EVENT_MAX
    assert out.startswith('first line, api_key = "[REDACTED]"')
    assert 'last lines, password = "[REDACTED]"' in out
    assert "Zq1" not in out and "Zq2" not in out and count == 2
    released = scrub_release.scrub_bounded(text, redact.TEXT_EVENT_MAX, strip_reminders=True)[0]
    marker = re.compile(r"\n… \[([\d,]+) characters omitted\] …\n")
    assert marker.findall(out) == marker.findall(released) and len(marker.findall(out)) == 1   # release's count
    assert seen and max(seen) <= HEAD and sum(seen) <= BUDGET


def test_a_line_longer_than_an_excerpt_is_left_out_whole():
    """C-23.14: a cut inside a line could split a quoted value from its key, so such a
    line is never cut: a single-line text over the budget keeps only the marker."""
    text = 'password="' + "private value " * 25_000 + '"'
    out, count = handoff.scrub_secrets(text)
    assert out == f"… [{len(text):,} characters omitted] …" and count == 0
    assert "\n" not in out                      # still one line (a diff keeps its line counts)


LEADING = "Zq9leadingvalue77"


@pytest.mark.parametrize("shape", [
    "password =\n" + LEADING + "\n",
    "password\n=\n" + LEADING + "\n",
    "password\n\n=\n\n" + LEADING + "\n",
    "client_secret =\n\"" + LEADING + " and more\"\n",
    "Authorization:\n  " + LEADING + "\n",
    "Bearer\n  " + LEADING + "\n",
    "password = <system-reminder>\nnote\n</system-reminder>" + LEADING + "\n",
], ids=["value-below", "separator-and-value-below", "blank-lines", "quoted-below", "header", "bearer",
        "reminder-between"])
@pytest.mark.parametrize("shift", range(-40, 8, 4))
def test_a_value_whose_name_is_above_the_tail_cut_is_not_shown(shape, shift):
    """C-23.14: the tail cannot see a key, header or `Bearer` above its first line, so
    that line goes (after the scrub, so a key it holds still covers its value)."""
    total = 300_000
    text = around(total - TAIL + shift, "\n" + shape, total)     # its name starts a line
    whole = handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]
    assert LEADING not in whole
    out = handoff.scrub_bounded(text, None, strip_reminders=True)[0]
    assert LEADING not in out


KEY = "-----BEGIN RSA PRIVATE KEY-----\n" + "".join(f"MIIZq{i}keybody{i:02d}\n" for i in range(12)) \
    + "-----END RSA PRIVATE KEY-----\n"
REMINDER = "<system-reminder>\n" + "".join(f"Zq{i} reminder line {i}\n" for i in range(12)) + "</system-reminder>\n"


@pytest.mark.parametrize("block", [KEY, REMINDER], ids=["private-key", "reminder"])
@pytest.mark.parametrize("edge", ["head-end", "tail-start"])
@pytest.mark.parametrize("shift", [-300, -150, -60, -20, -1, 0, 1, 40])
def test_a_block_an_excerpt_edge_cuts_open_is_not_shown(block, edge, shift):
    """C-23.14, C-25.5: a private key or reminder cut by an excerpt's edge shows none
    of its body, as the scrub of the whole text shows none."""
    total = 300_000
    at = (HEAD if edge == "head-end" else total - TAIL) + shift
    text = around(at, block, total)
    out = handoff.scrub_bounded(text, None, strip_reminders=True)[0]
    assert "Zq" not in out
    assert "Zq" not in handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]


def test_a_complete_reminder_in_the_tail_keeps_the_text_before_it():
    """C-25.5: a reminder whole within the tail (as Claude Code appends one to a long
    message) is removed alone; the tail's text before it stays."""
    text = prose(299_000) + "the last words before it\n" + "<system-reminder>Zq1 note</system-reminder>\n"
    out = handoff.scrub_bounded(text, 2_000, strip_reminders=True)[0]
    assert out.endswith("the last words before it") and "Zq1" not in out


def test_a_data_uri_across_the_tail_cut_is_omitted():
    """C-23.14: encoded binary a cut separates from its `data:` prefix is not shown."""
    payload = "".join(f"QUJDZq{i:04d}" + "QUJD" * 16 + "\n" for i in range(40))
    total = 300_000
    text = around(total - TAIL - 200, "see data:image/png;base64,\n" + payload + "! done\n", total)
    assert "Zq" not in handoff.scrub_secrets(text, whole=True)[0]
    assert "Zq" not in handoff.scrub_bounded(text, None)[0]


def reviewed_case(before: str, tail: str) -> str:
    """`before` ends where the tail excerpt starts, and `tail` is all of it."""
    tail += "y\n" * ((TAIL - len(tail)) // 2)
    return "x\n" * 80_000 + before + tail + "\n" * (TAIL - len(tail))


#: Each block's body runs on over 16 KiB into the tail, past where the first
#: design's tail began (16,384 characters later), with its lookbehind inside it.
@pytest.mark.parametrize("before,tail,strip,shown", [
    ("<system-reminder>\n" + "r\n" * 9_000,
     "r\n" * 8_200 + "first\nZq1 <system-reminder> quoted\n</system-reminder>\n", True, "Zq1"),
    ("-----BEGIN PRIVATE KEY-----\nk1\n",
     "k\n" * 8_180 + "<system-reminder>-----END PRIVATE KEY-----</system-reminder>\n"
     + "k2\nZq2\n-----END PRIVATE KEY-----\n", True, "Zq2"),
    ("-----BEGIN PRIVATE KEY-----\n" + "QUJD\n" * 4_000,
     "QUJD\n" * 3_300 + "k2\nZq3\n-----BEGIN PRIVATE KEY-----\ni\n-----END PRIVATE KEY-----\n", False, "Zq3"),
    ("data:image/png;base64,\n" + ("QUJD" * 19 + "\n") * 300,
     ("QUJD" * 19 + "\n") * 216 + "Zq4xQUJDQUJD\n", False, "Zq4xQUJDQUJD"),
], ids=["reminder-quoting-its-opener", "key-end-inside-a-reminder", "long-key-nested-begin", "wrapped-data-uri"])
def test_a_block_longer_than_any_lookbehind_is_resolved_whole(before, tail, strip, shown):
    """C-23.14, C-25.5 (review of the first design, F1 and F2): a reminder, private
    key or wrapped data URI that starts over 16 KiB above the tail was judged from a
    lookbehind that could not see its start, and its body showed in the tail. The
    blocks are now resolved over the whole text, as its whole scrub resolves them."""
    text = reviewed_case(before, tail)
    assert len(text) > BUDGET
    assert shown not in handoff.scrub_secrets(text, strip_reminders=strip, whole=True)[0]
    assert shown not in handoff.scrub_bounded(text, None, strip_reminders=strip)[0]


def test_a_data_uri_the_head_cut_leaves_short_is_omitted():
    """C-23.14 (review of the first design, F2): fewer than 32 encoded characters
    before the head's cut had not matched the data URI rule and showed."""
    shape = "\nsee data:image/png;base64,\nZq5xSEADONLY\n"
    text = prose(HEAD - len(shape)) + shape + ("QUJD" * 19 + "\n") * 50 + "! done\n" + prose(200_000)
    assert "Zq5xSEADONLY" not in handoff.scrub_secrets(text, whole=True)[0]
    assert "Zq5xSEADONLY" not in handoff.scrub_bounded(text, None)[0]


def test_blocks_that_shrink_a_text_within_the_budget_leave_it_whole():
    """C-23.14: a long data URI or key resolved first can bring a text within the
    budget; it is then scrubbed and bounded whole, with nothing cut."""
    text = "start\n" + "data:image/png;base64," + "QUJD" * 100_000 + "\nend api_key = Zq6secret99\n"
    assert handoff.scrub_bounded(text, None) == handoff.scrub_secrets(text, whole=True)
    assert "start\n[BASE64 DATA OMITTED]" in handoff.scrub_bounded(text, None)[0]


def exactly(n: int) -> str:
    """`n` characters of prose lines, ending at a line break (for n > 0)."""
    return prose(n - 1) + "\n" if n > 0 else ""


#: Values named on an earlier line, as YAML, headers and wrapped `Bearer` values
#: are written; the scrub of the whole text removes every `Zq` value here.
CHAINED = {
    "yaml-chain": ["db:\n", "  password:\n", "  api_key:\n", "  secret: Zq1s3cret99\n", "  host: x\n"],
    "separator-lines": ["password =\n", "token\n", "=\n", "apikey\n", "=\n", "Zq2s3cret99\n"],
    "header-lines": ["Authorization:\n", "Authorization\n", ":\n", "x password\n", "=\n", "Zq3hunter42\n"],
    "quoted-lines": ["password=\n", '"x token"\n', "=\n", '"password="Zq4s3cret77"\n'],
    "bearer-joins-a-quote": ['password="Zq5hunter2x Bearer\n', 'abcdefgh12345" and more\n'],
    "bearer-below": ["Authorization: Bearer\n", "  Zq7tokenvalue99\n"],
}


@pytest.mark.parametrize("edge", ["head-end", "tail-start"])
@pytest.mark.parametrize("name", sorted(CHAINED))
def test_no_cut_splits_a_value_from_what_names_it_above(name, edge):
    """C-23.14 (review of the round-2 fixes, second pass): a tail that began below a
    key read its first line as a key, whose separator then swallowed the next key
    (`password:` / `api_key:` / `secret: …` showed the secret), and a head that ended
    at `Bearer` missed the quote the whole scrub closes across the break. Excerpts
    are now cut only at a break nothing a rule continues ends before; here every
    break inside each shape is where an excerpt would otherwise be cut."""
    lines = CHAINED[name]
    total = 300_000
    for k in range(1, len(lines)):
        above = "".join(lines[:k])
        at = (HEAD if edge == "head-end" else total - TAIL) - len(above)
        text = exactly(at) + "".join(lines)
        text += exactly(total - len(text))
        values = set(re.findall(r"Zq\d\w+", text))
        whole = handoff.scrub_secrets(text, whole=True)[0]
        assert values and not any(value in whole for value in values), (k, whole[at - 5:at + 200])
        out = handoff.scrub_bounded(text, None)[0]
        assert not any(value in out for value in values), (k, name, edge)


def test_ordinary_lines_ending_in_a_colon_or_quote_are_still_cut_points():
    """C-23.14: a quote or separator ends a line harmlessly unless a key precedes
    it, so code and YAML keep their head and tail (a cut refused at every quote
    or colon had kept nothing of them)."""
    code = "".join(f'def f{i}():\n    return "value {i}"\nconfig{i}:\n  name: "x{i}"\n' for i in range(8_000))
    out = handoff.scrub_bounded(code, 2_000)[0]
    assert out.startswith("def f0():") and out.endswith('name: "x7999"')
    # A line ending in a key word is a cut point unless a `:` or `=` follows it.
    log = "".join(f"{i:06d} refreshed the access token\n" for i in range(12_000))
    out = handoff.scrub_bounded(log, 2_000)[0]
    assert out.startswith("000000 refreshed") and out.endswith("011999 refreshed the access token")


# --- the differential property: never more than a whole scrub shows ---------------------

SHAPES = [
    'password = "{s}"\n', "password =\n{s}\n", "password\n=\n{s}\n", "password\n\n=\n\n{s}\n",
    "Authorization:\n  {s}\n", "Authorization: Bearer {s}\n", "Bearer\n {s}\n", "api_key: {s}\n",
    'client_secret =\n"{s} with spaces"\n', "token={s}\n", "mysql --password {s}\n",
    "postgres://user:{s}@db.example/x\n", "cookie: a={s}; b=Zq{s}\n",
    "-----BEGIN PRIVATE KEY-----\n{s}\n{s}\n-----END PRIVATE KEY-----\n",
    "-----BEGIN EC PRIVATE KEY-----\nMII{s}\n" + "QUJD{s}\n" * 3 + "-----END EC PRIVATE KEY-----\n",
    "<system-reminder>\n{s} note\n</system-reminder>\n", "<system-reminder>{s}</system-reminder>",
    "password = <system-reminder>x</system-reminder>{s}\n",
    "data:image/png;base64,\n" + "QUJD" * 20 + "\n{s}\n",
    "-----END PRIVATE KEY-----\n{s}\n", "</system-reminder>\n{s}\n",       # stray closers
    "-----BEGIN PRIVATE KEY-----\n{s}\n", "<system-reminder>\n{s}\n",     # stray openers
    "sk-ant-{s}AAAAAAAAAAAA\n", "{s}\n",
    "<system-reminder>\n{s} <system-reminder> quoted\n</system-reminder>\n",          # quotes its opener
    "-----BEGIN PRIVATE KEY-----\nk\n<system-reminder>-----END PRIVATE KEY-----</system-reminder>\n{s}\n",
    "data:image/png;base64,\n" + ("QUJD" * 19 + "\n") * 3,                              # a run the filler may go on
    "<system-reminder>\n" + "body\n" * 5_000 + "{s}\n",                                   # long and still open
    "-----BEGIN PRIVATE KEY-----\n" + "QUJD\n" * 5_000 + "{s}\n",
    "db:\n  password:\n  api_key:\n  secret: {s}\n", "password =\ntoken\n=\napikey\n=\n{s}\n",
    'password="{s} Bearer\nabcdefgh1234" x\n', "api_key:\n  token:\n  {s}\n",
    "Authorization:\nAuthorization\n:\nx password\n=\n{s}\n",
    # Values release's scrub shows and the head's hides (#239 round 9): the excerpts keep
    # those gains, as the whole-text scrub does.
    "token:--x_token {s}\n", "sent Cookie: --password\n{s} x\n",
]


@st.composite
def long_texts(draw):
    """A text over the budget with shapes placed across the head's end, across the
    tail's start, and up to 24,000 characters before it, so that an opener there
    and a closer in the tail make one block longer than a lookbehind would see."""
    total = draw(st.integers(BUDGET + 1, BUDGET + 120_000))
    line = draw(st.sampled_from([PROSE, "x = 1\n", "a line with a colon: in it\n",
                                 "    indented code(); # comment\n", "\n"]))
    placed = []
    for n, (anchor, spread) in enumerate([(HEAD, 400), (total - TAIL, 400), (total - TAIL - 24_000, 24_000)]):
        shape = draw(st.sampled_from(SHAPES)).replace("{s}", f"Zq{n}x{draw(st.integers(10**5, 10**6))}")
        placed.append((anchor + draw(st.integers(-spread - len(shape), spread)), shape))
    text, cursor = [], 0
    for at, shape in sorted(placed):
        at = max(at, cursor)
        text += [prose(at - cursor, line), shape]
        cursor = at + len(shape)
    text.append(prose(max(0, total - cursor), line))
    return "".join(text)


@hypothesis.settings(max_examples=80, deadline=None,
                     suppress_health_check=[hypothesis.HealthCheck.too_slow, hypothesis.HealthCheck.data_too_large])
@hypothesis.given(text=long_texts(), strip=st.booleans(), limit=st.sampled_from([None, 0, 5, 40, 2_048, 60_000]))
def test_an_excerpt_never_shows_a_value_the_whole_scrub_removes(text, strip, limit):
    """C-23.14, C-25.5 (invariants): for any text over the budget,
    - every made-up value a scrub of the whole text removes is absent from the excerpts;
    - the result is never longer than its limit;
    - the same text gives the same result."""
    whole = handoff.scrub_secrets(text, strip_reminders=strip, whole=True)[0]
    out, _count = handoff.scrub_bounded(text, limit, strip_reminders=strip)
    for value in set(re.findall(r"Zq\d+x\d+", text)):
        if value not in whole:
            assert value not in out, value
    if limit is not None:
        assert len(out) <= limit
    assert handoff.scrub_bounded(text, limit, strip_reminders=strip) == (out, _count)


# --- D-SCRUB-BOUNDARY1: a block never splits a quoted value --------------------------------
#
# The property's stored counterexample (job 20261104-211650-notice-keep-build, shard 5): the
# whole-text scrub masks quoted values before it resolves blocks, the excerpt rules resolved the
# data URI first, and its body (`[A-Za-z0-9+/=\s]`) ran on through the `x = 1` lines and
# `password = ` to the value's quote, so `[BASE64 DATA OMITTED]"Zq0x100000"` showed the value.

FILLER = "x = 1\n"
DATA_URI = "data:image/png;base64,\n" + ("QUJD" * 19 + "\n") * 3        # SHAPES' "a run the filler may go on"
AFTER = 'password = "{s}"\n'                                               # the value, just after the marker
LIMITS = [None, 0, 40, 2_048]


def filled(*placed: tuple[int, str], total: int) -> str:
    """`total` characters of `x = 1` lines with each `(position, shape)` placed as `long_texts`
    places them (a shape placed inside the one before starts where that one ends)."""
    text, cursor = [], 0
    for at, shape in sorted(placed):
        at = max(at, cursor)
        text += [prose(at - cursor, FILLER), shape]
        cursor = at + len(shape)
    text.append(prose(max(0, total - cursor), FILLER))
    return "".join(text)


def stored_example() -> str:
    """Hypothesis's stored example, rebuilt: 262,145 characters (one over the budget) with the
    data URI at 107,073 (`total - TAIL - 24_000`), `Zq0` at 131,072 (the head excerpt's edge)
    and `Zq1` placed at the tail's start, pushed to the line after it."""
    total = BUDGET + 1
    return filled((total - TAIL - 24_000, DATA_URI), (HEAD, AFTER.format(s="Zq0x100000")),
                  (total - TAIL, AFTER.format(s="Zq1x100000")), total=total)


def within_line_scrub(text: str, strip: bool) -> str:
    """The head's whole-text scrub with quoted values read within a line, as the excerpt rules
    read them: C-23.14's stated difference (a whole-text scrub also pairs quotes across lines)
    taken out, so drawn texts can be checked against it (review r1 of #331)."""
    read = handoff._scrub_named_values
    with mock.patch.object(handoff, "_scrub_named_values",
                           lambda *args, **kwargs: read(*args, **{**kwargs, "multiline": False})):
        return handoff._scrub_rules(text, strip, multiline=True)[0]


def assert_keeps_only_what_the_whole_scrub_keeps(text: str, *, within: bool = False) -> None:
    """The invariants, for each limit and both reminder modes: no made-up value the whole-text
    scrub removes shows; a limit bounds the result; within the budget the result is exactly the
    excerpt scrub, cut; past it the count is the larger of release's and the head's. With
    `within`, a value counts as removed only if `within_line_scrub` removes it too."""
    values = set(re.findall(r"Zq\d+x\d+", text))
    assert values
    for strip in (False, True):
        whole = handoff.scrub_secrets(text, strip_reminders=strip, whole=True)[0]
        if within:
            whole += "\n" + within_line_scrub(text, strip)
        hidden = {value for value in values if value not in whole}
        scrubbed, count = handoff.scrub_secrets(text, strip_reminders=strip)
        for limit in LIMITS:
            out = handoff.scrub_bounded(text, limit, strip_reminders=strip)
            assert not {value for value in hidden if value in out[0]}, (len(text), strip, limit)
            assert limit is None or len(out[0]) <= limit
            if len(text) <= BUDGET:
                assert out == ((scrubbed if limit is None else handoff.truncate(scrubbed, limit)), count)
        if len(text) > BUDGET:
            released = scrub_release.scrub_bounded(text, None, strip_reminders=strip)[1]
            _pieces, _strip, release_count, _heads, head_count = handoff._released_pieces(text, None, strip)
            assert count == max(release_count, head_count) >= released == release_count
            if len(scrub_release._resolve_blocks(text, strip, scrub_release._Tally())) <= BUDGET:
                # One piece: the head's side is the head's own bounded scrub.
                assert head_count == handoff._head_scrub_bounded(text, None, strip_reminders=strip)[1]


def test_the_stored_example_keeps_only_what_the_whole_scrub_keeps():
    """C-23.14, C-25.5 (D-SCRUB-BOUNDARY1), fixed row 1: the stored example, which showed
    `Zq0x100000` after `[BASE64 DATA OMITTED]` on release/217 (a8624a489) for every limit."""
    text = stored_example()
    assert len(text) == BUDGET + 1
    assert text[107_070:107_096] == "x =data:image/png;base64,\n"
    assert text[131_069:131_096] == 'x =password = "Zq0x100000"\n'
    assert "Zq0x100000" not in handoff.scrub_secrets(text, whole=True)[0]
    assert_keeps_only_what_the_whole_scrub_keeps(text)
    assert scrub_release.scrub_bounded(text, None)[1] == 2 and handoff.scrub_bounded(text, None)[1] == 3


@pytest.mark.parametrize("total", [BUDGET - 1, BUDGET, BUDGET + 1, BUDGET + 2],
                         ids=["budget-1", "budget", "budget+1", "budget+2"])
@pytest.mark.parametrize("row", ["after-the-marker", "before-the-marker", "at-each-edge"])
def test_a_value_at_an_omission_marker_keeps_only_what_the_whole_scrub_keeps(row, total):
    """C-23.14, C-23.36, C-25.5 (D-SCRUB-BOUNDARY1), fixed rows 2-4 at one under, at, one over
    and two over the budget: the stored example's filler and data URI with the test's value just
    after its omission marker (2), just before it (3), and two such values, one at each excerpt
    edge (4). Within the budget the bounded scrub is the excerpt scrub, cut, so that scrub keeps
    no such value either."""
    if row == "after-the-marker":
        placed = [(total - TAIL - 24_000, DATA_URI), (HEAD, AFTER.format(s="Zq0x200000"))]
    elif row == "before-the-marker":
        placed = [(total - TAIL - 24_000, AFTER.format(s="Zq0x300000") + DATA_URI)]
    else:
        placed = [(HEAD - 24_000, DATA_URI), (HEAD, AFTER.format(s="Zq0x400000")),
                  (total - TAIL - 24_000, DATA_URI), (total - TAIL, AFTER.format(s="Zq1x400000"))]
    text = filled(*placed, total=total)
    assert len(text) == total
    assert_keeps_only_what_the_whole_scrub_keeps(text)


@pytest.mark.parametrize("edge", ["head-end", "tail-start"])
@pytest.mark.parametrize("gap", [0, 6, 600], ids=["marker-then-value", "a-line-between", "lines-between"])
def test_an_excerpt_edge_keeps_no_value_a_data_uri_split(edge, gap):
    """C-23.14, C-25.5 (D-SCRUB-BOUNDARY1): the same split where the resolved text is still over
    the budget, so the value is at an excerpt's edge and each excerpt is scrubbed on its own."""
    total = 300_000
    shape = DATA_URI + FILLER * (gap // len(FILLER)) + AFTER.format(s="Zq0x500000")
    at = (HEAD if edge == "head-end" else total - TAIL) - len(shape) + len(AFTER.format(s="Zq0x500000"))
    text = filled((at, shape), total=total)
    assert len(scrub_release._resolve_blocks(text, False, scrub_release._Tally())) > BUDGET
    assert_keeps_only_what_the_whole_scrub_keeps(text)


SPLITS = {
    "data-uri-before-separator-and-quote": DATA_URI + 'password = "Zq0x600001"\n',
    "data-uri-before-colon": DATA_URI + 'password: "Zq0x600002"\n',
    "data-uri-inside-the-key": DATA_URI + 'api_key = "Zq0x600003"\n',
    "data-uri-before-escaped-quote": DATA_URI + 'password = \\"Zq0x600004\\"\n',
    "data-uri-key-lines-above": DATA_URI + 'password\n=\n"Zq0x600005"\n',
    "private-key-holds-key-and-quote": "-----BEGIN PRIVATE KEY-----\nAAA\npassword = \"x-----END PRIVATE KEY-----"
                                       "Zq0x600006\" more\n",
    "private-key-closer-in-a-value": "-----BEGIN PRIVATE KEY-----\nk1\npassword = \"-----END PRIVATE KEY-----\"\n"
                                     "Zq0x600007\n-----END PRIVATE KEY-----\n",
    "reminder-holds-key-and-quote": '<system-reminder>password = "</system-reminder>Zq0x600008"\n',
    "reminder-closer-in-a-value": '<system-reminder>\nk1\npassword = "</system-reminder>"\nZq0x600009\n'
                                  "</system-reminder>\n",
    # Review r1's P3 probe rows: the key is a line above the value that holds the closer, which
    # only the window's lines above the closer read (mutant R1, `range(2)` to `range(0)`, showed both).
    "private-key-key-a-line-above": '-----BEGIN PRIVATE KEY-----\nk1\npassword =\n"-----END PRIVATE KEY-----"\n'
                                    "Zq9x100001\n-----END PRIVATE KEY-----\n",
    "reminder-key-a-line-above": '<system-reminder>\nk1\npassword =\n"</system-reminder>"\nZq9x100002\n'
                                 "</system-reminder>\n",
}


@pytest.mark.parametrize("name", sorted(SPLITS))
def test_no_block_leaves_the_rest_of_a_value_it_splits(name):
    """C-23.14 (D-SCRUB-BOUNDARY1): a data URI, private key or reminder that takes a quoted
    value's key, separator or opening quote leaves none of the rest; a private key or reminder
    whose closer the value holds runs on to its next closer, as the whole-text scrub's does once
    it has masked the value. In a short text (the excerpt scrub of the whole text) and a long one
    (a value at the tail's start), with reminders stripped and not."""
    shape = SPLITS[name]
    for text in (shape, around(300_000 - TAIL - len(shape) // 2, shape, 300_000)):
        value = re.search(r"Zq\d+x\d+", text).group()
        for strip in (False, True):
            if value in handoff.scrub_secrets(text, strip_reminders=strip, whole=True)[0]:
                continue                        # the whole-text scrub shows it (a reminder kept)
            assert value not in handoff.scrub_secrets(text, strip_reminders=strip)[0], (name, strip)
            assert value not in handoff.scrub_bounded(text, None, strip_reminders=strip)[0], (name, strip)


def test_a_quoted_data_uri_keeps_the_rest_of_its_line():
    """D-SCRUB-BOUNDARY1: a data URI that closes a quoted string splits no value, so what
    follows it on the line is kept, as before."""
    text = 'img = "data:image/png;base64,' + "QUJD" * 20 + '", alt = "logo"\n'
    assert handoff.scrub_secrets(text) == ('img = "[BASE64 DATA OMITTED]", alt = "logo"\n', 1)


@pytest.mark.parametrize("text", [stored_example(), SPLITS["reminder-closer-in-a-value"] + prose(300_000)],
                         ids=["stored-example", "reminder-and-long-prose"])
@pytest.mark.parametrize("strip", [False, True])
def test_the_head_resolves_the_blocks_as_release_does(text, strip):
    """D-SCRUB-BOUNDARY1 (differential): the head's guarded block step resolves exactly the
    text and count release's `_resolve_blocks` does; it only adds masks."""
    tally, mine = scrub_release._Tally(), handoff._Tally()
    released = scrub_release._resolve_blocks(text, strip, tally)
    resolved, masks = handoff._split_masks(text, strip, mine)
    assert resolved == released and mine.total == tally.total
    assert all(0 <= a < b <= len(resolved) for a, b in masks)


# --- D-SCRUB-BOUNDARY1 fix round 1 (review r1) ------------------------------------------------
#
# P2: the whole-text scrub masks a value that holds a reminder's closer first, so the reminder runs
# on to its next closer and takes whatever closer of a later layer stands in that run (a private
# key's `-----END`). The excerpt rules resolved the later layer over release's text, where that
# closer still ended the key, and the rest of the key showed. A closer an earlier mask covers ends
# no block now. The rows are review r1's answer 3: (b) as it gives it, the others rebuilt from its
# descriptions (its own texts are not in the review).

CASCADES = {
    "a-key-in-the-run-on": "<system-reminder>\nnote Zq3x100001\npassword = \"</system-reminder>\" Zq3x100002\n"
                           "Zq3x100003\n-----BEGIN PRIVATE KEY-----\nZq3x100004\n-----END PRIVATE KEY-----\n"
                           "Zq3x100005\n</system-reminder>\nZq3x100006\n",
    "a-key-opens-in-the-reminder": "<system-reminder>\nnote Zq3x110001\n-----BEGIN PRIVATE KEY-----\nZq3x110002\n"
                                   "password = \"</system-reminder>\" Zq3x110003\nZq3x110004\n</system-reminder>\n"
                                   "-----END PRIVATE KEY-----\nZq3x110005\n",
    "b-key-then-reminder": "-----BEGIN PRIVATE KEY-----\nZq3x200001\n<system-reminder>\nnote\n"
                           "password = \"</system-reminder>\" Zq3x200002\nZq3x200003\n-----END PRIVATE KEY-----\n"
                           "Zq3x200004\n</system-reminder>\nZq3x200005\n-----END PRIVATE KEY-----\nZq3x200006\n",
    "b-without-a-second-end": "-----BEGIN PRIVATE KEY-----\nZq3x210001\n<system-reminder>\nnote\n"
                              "password = \"</system-reminder>\" Zq3x210002\nZq3x210003\n-----END PRIVATE KEY-----\n"
                              "Zq3x210004\n</system-reminder>\nZq3x210005\n",
    "c-key-closer-in-a-value-then-a-data-uri": "-----BEGIN PRIVATE KEY-----\nZq3x300001\n"
                                               "password = \"-----END PRIVATE KEY-----\" Zq3x300002\nZq3x300003\n"
                                               "-----END PRIVATE KEY-----\ndata:image/png;base64," + "QUJD" * 8
                                               + "\nZq3x300004\n",
    "c-data-uri-after-the-closer": "-----BEGIN PRIVATE KEY-----\nZq3x310001\npassword = \"-----END PRIVATE KEY-----"
                                   "data:image/png;base64," + "QUJD" * 8 + "\" Zq3x310002\nZq3x310003\n"
                                   "-----END PRIVATE KEY-----\nZq3x310004\n",
    "d-two-reminders": "<system-reminder>\npassword = \"</system-reminder>\" Zq3x400001\nZq3x400002\n"
                       "<system-reminder>\nZq3x400003\n</system-reminder>\nZq3x400004\n",
    "d-both-closers-in-values": "<system-reminder>\npassword = \"</system-reminder>\" Zq3x410001\nZq3x410002\n"
                                "<system-reminder>\ntoken = \"</system-reminder>\" Zq3x410003\nZq3x410004\n"
                                "</system-reminder>\nZq3x410005\n",
}


def cascade_text(name: str, place: str) -> str:
    """A cascade row within the budget (500 characters of prose either side), or at budget + 4,096
    with the shape ending at the head excerpt's edge or starting the tail's first line."""
    shape = CASCADES[name]
    if place == "short":
        return prose(500) + shape + prose(500)
    total = BUDGET + 4_096
    return around(HEAD - 1 - len(shape) if place == "head-edge" else total - TAIL, shape, total)


@pytest.mark.parametrize("place", ["short", "head-edge", "tail-first-line"])
@pytest.mark.parametrize("name", sorted(CASCADES))
def test_a_closer_an_earlier_layer_masks_ends_no_block(name, place):
    """C-23.14, C-25.5 (D-SCRUB-BOUNDARY1 fix round 1, P2): a reminder whose closer a value holds
    runs on over a private key's closer, as the whole-text scrub's does, so the key runs on to its
    next closer outside every mask and nothing the whole-text scrub hides shows: review r1's row
    (b) showed `Zq3x200005` on 13fd1c8bc, within the budget and at both excerpt edges. Every limit,
    both reminder modes (`assert_keeps_only_what_the_whole_scrub_keeps`)."""
    text = cascade_text(name, place)
    assert (len(text) <= BUDGET) == (place == "short")
    assert_keeps_only_what_the_whole_scrub_keeps(text)


def test_row_b_hides_what_the_whole_scrub_hides():
    """Review r1's row (b), stripped as `clean` strips: the whole-text scrub hides `…200001` to
    `…200005`, and so does every excerpt mode now."""
    text = cascade_text("b-key-then-reminder", "short")
    whole = handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]
    assert [v for v in re.findall(r"Zq3x\d+", text) if v not in whole] == [f"Zq3x20000{i}" for i in range(1, 6)]
    for out in (handoff.scrub_secrets(text, strip_reminders=True)[0], handoff.clean(text, 2_048)[0],
                handoff.scrub_bounded(text, None, strip_reminders=True)[0]):
        assert "Zq3x200005" not in out and "Zq3x200006" in out


# P3: the read cap. Eight windows of 16,380 characters, then a ninth of 32 (131,072 in all, the cap)
# or 33: the ninth is read and only its value goes, or it is not read and the rest of its line goes
# (fail closed). Mutant R2 (no total cap) read the ninth of 33 too, and kept ` KEEPC`.

def read_cap_text(ninth: int) -> str:
    """Nine data URIs, each before `password<spaces>= "Zq2x10000N" KEEP…` on a line whose length is
    its window's (`password` starts the line, so the window is the line)."""
    units = []
    for n, length in enumerate([16_380] * 8 + [ninth], start=1):
        tail = f'= "Zq2x10000{n}" ' + ("KEEPC" if n == 9 else "KEEPA")
        units.append("data:image/png;base64," + "QUJD" * 8 + "\npassword" + " " * (length - 8 - len(tail)) + tail + "\n")
    return "".join(units)


@pytest.mark.parametrize("ninth,read", [(32, True), (33, False)], ids=["ninth-of-32-read", "ninth-of-33-not-read"])
def test_the_split_windows_stop_at_the_read_cap(ninth, read):
    """C-23.14, C-25.5 (D-SCRUB-BOUNDARY1 fix round 1, P3): one `_split_masks` call reads at most
    `_SPLIT_READ_MAX` (131,072) characters of windows; past it a split value's line goes whole."""
    text = read_cap_text(ninth)
    assert len(text) <= BUDGET and handoff._SPLIT_READ_MAX == 8 * 16_380 + 32
    for out in (handoff.scrub_secrets(text)[0], handoff.scrub_bounded(text, None)[0]):
        assert not re.search(r"Zq2x\d+", out)
        assert out.count("KEEPA") == 8 and ("KEEPC" in out) == read


# P1: the split step's work is linear in the text. `_line_start` read back to offset 0 for every
# block (`rfind("\r", 0, at)`), and `_run_start` copied the text before a run longer than its
# stepped scans, so 13fd1c8bc's `scrub_bounded` grew 57-78x from the budget to ten times it on
# review r1's many-block shapes.

GROWTH_SHAPES = {
    "pem-many": ("-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n", False),
    "reminder-many": ("<system-reminder>note</system-reminder>\nx = 1\n", True),
    "datauri-key-many": ("data:image/png;base64," + "QUJD" * 8 + '\ntoken = "Zq9x1"\n', False),
    "datauri-longword-many": ("data:image/png;base64," + "A" * 20_000 + 'password = "Zq9x2"\n', False),
    # Issue #325's step: keys in reminders whose last closer a value holds (one chain of run-ons that
    # never closes), and in reminders whose opener a value holds (a check per reminder).
    "reminder-open-key-many": ('<system-reminder>\n-----BEGIN PRIVATE KEY-----\npassword = "</system-reminder>"\n'
                               "Zq9x3\n-----END PRIVATE KEY-----\n", True),
    "reminder-held-key-many": ('password = "<system-reminder>"\n-----BEGIN PRIVATE KEY-----\n</system-reminder>\n'
                               "Zq9x4\n-----END PRIVATE KEY-----\n", True),
}


def _scrub_probe(script: str, timeout: int = 300) -> dict:
    """A scrub measured in a bounded child of its own, where no other thread retires instructions."""
    source = f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n" + script
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


#: Review r1 of #331, P1-1: one reminder whose opener a value holds, with a second opener inside it
#: (where the whole-text block opens), holding a number of keys that grows with the text, and no
#: private key closer after it. 289f15a5c's walk searched the whole tail again for each key: 1.25 M
#: characters at 100 keys, 80.0 M at 800.
SCALED_GROWTH_SHAPES = {
    "reminder-inner-opener-keys": ("""
def text(total):
    m = max(1, total // 185)
    return ('password = "<system-reminder>"\\n<system-reminder>\\n'
            + "-----BEGIN PRIVATE KEY-----\\nZq9x5\\n-----END PRIVATE KEY-----\\n" * m
            + "</system-reminder>\\n" + "-----END PUBLIC KEY-----\\n" * (5 * m))
""", True),
}


@pytest.mark.parametrize("name", sorted(GROWTH_SHAPES) + sorted(SCALED_GROWTH_SHAPES))
def test_the_split_step_s_work_is_linear_in_the_blocks(name):
    """C-23.14, C-25.5 (D-SCRUB-BOUNDARY1 fix round 1, P1, invariant 4): `scrub_bounded` of a text
    of many blocks at twice the budget and at eight times it. The instructions the CPU retires grow
    under `COUNT_GROWTH_MAX` (linear work about 4x, less its fixed excerpt scrubs; 13fd1c8bc's
    quadratic look-backs about 16x); where the counter is hidden (CI's virtual machines), the CPU
    ratio of the two, taken in turn, stays under `GROWTH_RATIO_MAX`. A scaled shape's blocks grow
    with the text (review r1 of #331, P1-1)."""
    if name in GROWTH_SHAPES:
        unit, strip = GROWTH_SHAPES[name]
        build = f"unit = {unit!r}\ndef text(total):\n    return (unit * (total // len(unit) + 1))[:total]\n"
    else:
        build, strip = SCALED_GROWTH_SHAPES[name]
    measured = _scrub_probe(build + f"strip = {strip!r}\n" + '''
import json
from subfleet.sessions import handoff
from tests.cpu_scaling import best_cpu_ratio, counts_instructions, fewest_instructions

small, large = text(2 * handoff.MAX_SCRUB_CHARS), text(8 * handoff.MAX_SCRUB_CHARS)

def call(t):
    return lambda: handoff.scrub_bounded(t, None, strip_reminders=strip)

if counts_instructions():
    counts = {"small": fewest_instructions(call(small), runs=2), "large": fewest_instructions(call(large), runs=2)}
    print(json.dumps({"kind": "instructions", "ratio": counts["large"] / counts["small"], **counts}))
else:
    print(json.dumps({"kind": "cpu", **best_cpu_ratio(call(large), call(small), rounds=3)}))
''')
    bound = COUNT_GROWTH_MAX if measured["kind"] == "instructions" else GROWTH_RATIO_MAX
    assert measured["ratio"] < bound, measured


# P3: the differential against release's block resolution, over drawn texts that hold what the
# fixed cases above it did not: private keys (with a type and `BLOCK`), each layer's blocks inside
# and across another's, reminder tags in any case, openers with no closer, and values that hold a
# closer.

BLOCK_PARTS = st.sampled_from([
    "-----BEGIN PRIVATE KEY-----\n", "-----END PRIVATE KEY-----\n", "-----BEGIN RSA PRIVATE KEY-----",
    "-----END RSA PRIVATE KEY-----", "-----BEGIN EC PRIVATE KEY BLOCK-----", "-----END EC PRIVATE KEY BLOCK-----",
    "<system-reminder>", "</system-reminder>", "<SYSTEM-REMINDER>", "</System-Reminder>", "<sYsTeM-rEmInDeR>\n",
    'password = "', 'token = "', '"', "'", "\n", "x = 1\n", "Zq7x100001 ", "data:image/png;base64,", "QUJD" * 10,
    "api_key = ", "  ", "=",
])
#: Issue #325: a later layer's opener (a private key's, a data URI's) inside a reminder whose closer a
#: quoted value holds, with a later reminder closer or none, or inside one whose opener a value holds.
ERASED_PARTS = st.builds(
    lambda opener, held, later: (
        ('password = "<system-reminder>"\n' + opener + "</system-reminder>\n" if held
         else "<system-reminder>\n" + opener + 'password = "</system-reminder>"\n')
        + "Zq7x100002\n" + ("</system-reminder>\n" if later else "")),
    st.sampled_from(["-----BEGIN PRIVATE KEY-----\n", "data:image/png;base64," + "QUJD" * 10 + "\n"]),
    st.booleans(), st.booleans())

_R, _C = "<" + "system-reminder>", "</" + "system-reminder>"
_BEGIN, _END = "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"
#: Review r1 of #331: the shapes its findings need, for the differential and the property below:
#: several reminders whose openers and closers values hold, a value that opens inside an earlier
#: reminder, an unterminated quote that ends at a closer's line end, a key that opens before a reminder
#: holding its closer, and a data URI right before a reminder.
REVIEW_R1_PARTS = st.sampled_from([
    'password = "' + _R + '"\n', 'token = "' + _C + '"\n', 'password = "' + _C + '"\n',
    'password = "' + _C + "\n", 'password = "' + _R + _C + _R + '"\n', 'password = "' + _END + "\n",
    'password = "' + _END + '"\n', _BEGIN + "\n", _END + "\n", _R + "\n", _C + "\n", _R, _C, "x = 1\n",
    "data:image/png;base64," + "QUJD" * 10, "data:image/png;base64," + "QUJD" * 10 + _R,
    "Zq7x100003\n", "Zq7x100004\n", "-",
])


@hypothesis.settings(max_examples=300, deadline=None, derandomize=True, database=None)
@hypothesis.given(parts=st.lists(st.one_of(BLOCK_PARTS, ERASED_PARTS, REVIEW_R1_PARTS), max_size=40),
                  strip=st.booleans())
def test_the_head_resolves_drawn_blocks_as_release_does(parts, strip):
    """D-SCRUB-BOUNDARY1 fix round 1 (differential, invariant 6): over drawn blocks of every layer,
    the head's guarded block step resolves exactly the text and count release's `_resolve_blocks`
    does, and its masks lie in that text, sorted and apart; it only adds masks. Issue #325 adds
    `ERASED_PARTS`, whose later-layer openers a reminder's removal erases."""
    text = "".join(parts)
    tally, mine = scrub_release._Tally(), handoff._Tally()
    released = scrub_release._resolve_blocks(text, strip, tally)
    resolved, masks = handoff._split_masks(text, strip, mine)
    assert resolved == released and mine.total == tally.total
    assert all(0 <= a < b <= len(resolved) for a, b in masks)
    assert all(b < c for (_, b), (c, _) in zip(masks, masks[1:]))


@pytest.mark.parametrize("name", sorted(CASCADES))
@pytest.mark.parametrize("strip", [False, True])
def test_the_head_resolves_each_cascade_as_release_does(name, strip):
    """D-SCRUB-BOUNDARY1 fix round 1 (differential, invariant 6): review r1's cascade rows resolve
    as release resolves them; the run-ons only add masks."""
    text = cascade_text(name, "short")
    tally, mine = scrub_release._Tally(), handoff._Tally()
    released = scrub_release._resolve_blocks(text, strip, tally)
    resolved, masks = handoff._split_masks(text, strip, mine)
    assert resolved == released and mine.total == tally.total
    assert all(0 <= a < b <= len(resolved) for a, b in masks)


# --- Issue #325: a key whose opener a reminder's removal erased ----------------------------------
#
# #300's round-2 review: the whole-text scrub masks quoted values first, so it keeps a reminder whose
# last closer a value holds (no closer follows) and one whose opener a value holds, and resolves a
# private key that opens inside it. Release's removal of the reminder erases the key's opener, so the
# excerpt rules found no key, and its value showed. Row A is the review's; row B is rebuilt from its
# description ("the reminder opener inside a quoted password value", 115 characters); row C adds a
# later reminder that takes the key's first closer in the whole-text scrub.

ERASED = {
    "a-closer-in-a-value": '<system-reminder>\n-----BEGIN PRIVATE KEY-----\npassword = "</system-reminder>"\n'
                           "Zq9x100001\n-----END PRIVATE KEY-----\n",
    "b-opener-in-a-value": 'password = "<system-reminder>"\n-----BEGIN PRIVATE KEY-----\n</system-reminder>\n'
                           "Zq9x100002\n-----END PRIVATE KEY-----\n",
    "c-a-later-reminder-takes-a-closer": 'password = "<system-reminder>"\n-----BEGIN PRIVATE KEY-----\n'
                                         "</system-reminder>\nZq9x100003\n<system-reminder>\n"
                                         "-----END PRIVATE KEY-----\n</system-reminder>\nZq9x100004\n"
                                         "-----END PRIVATE KEY-----\nZq9x100005\n",
}
#: A data URI in the same places needs no mask: its body stops at the reminder's closer, or at the quote
#: of the value that holds it, inside the text release removes.
ERASED_DATA_URIS = {
    "a-closer-in-a-value": "<system-reminder>\ndata:image/png;base64," + "QUJD" * 10 + "\nZq9x100006\n"
                           'password = "</system-reminder>"\nZq9x100007\n',
    "b-opener-in-a-value": 'password = "<system-reminder>"\ndata:image/png;base64,' + "QUJD" * 10
                           + "\nZq9x100008\n</system-reminder>\nZq9x100009\n",
}


def erased_text(shape: str, place: str) -> str:
    """A row alone, or at budget + 4,096 ending at the head excerpt's edge or starting the tail's
    first line (the placements of `cascade_text`)."""
    if place == "alone":
        return shape
    total = BUDGET + 4_096
    return around(HEAD - 1 - len(shape) if place == "head-edge" else total - TAIL, shape, total)


@pytest.mark.parametrize("place", ["alone", "head-edge", "tail-first-line"])
@pytest.mark.parametrize("name", sorted(ERASED))
def test_a_key_a_reminder_s_removal_erased_keeps_only_what_the_whole_scrub_keeps(name, place):
    """C-23.14, C-25.5 (issue #325): with reminders stripped, the whole-text scrub hides the key's
    value, and so does every excerpt mode now; a4aded885 showed row A's `Zq9x100001` at output
    offset 11 alone (limits None and 2,048), 130,964 at the head's edge and 131,122 on the tail's
    first line (limit None). Every limit, both reminder modes."""
    text = erased_text(ERASED[name], place)
    assert (len(text) <= BUDGET) == (place == "alone")
    whole = handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]
    assert re.search(r"Zq9x10000[1-3]", text).group() not in whole
    assert_keeps_only_what_the_whole_scrub_keeps(text)


def test_row_a_is_the_review_s():
    """Review r2's row A, as the issue gives it: 115 characters, the value at offset 78."""
    text = ERASED["a-closer-in-a-value"]
    assert len(text) == 115 and text.index("Zq9x100001") == 78
    assert len(ERASED["b-opener-in-a-value"]) == 115


@pytest.mark.parametrize("name", sorted(ERASED_DATA_URIS))
def test_a_data_uri_a_reminder_s_removal_erased_keeps_only_what_the_whole_scrub_keeps(name):
    """Issue #325, data URIs: the whole-text scrub's data URI takes the value in its body inside the
    reminder (release removes it with the reminder) and stops before the value holding a closer."""
    text = ERASED_DATA_URIS[name]
    first, last = re.findall(r"Zq9x\d+", text)
    whole = handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]
    assert first not in whole and last in whole
    assert_keeps_only_what_the_whole_scrub_keeps(text)


# --- Review r1 of #331: every reminder outcome the erased-key step reads ------------------------
#
# Each row hid its value in the whole-text scrub (and in a within-line one) and showed it on 289f15a5c,
# with reminders stripped (G in both modes). The offsets are 289f15a5c's, limit None and 2,048:
# - D: an unchecked reminder's run-on raised the step's reach over a later reminder whose opener a value
#   holds (P0-1): `Zq9x100011` at 44, and 130,936 / 131,225 at the two edges (limit None).
# - D-longline: the same through a closer taken as held unread, on a line longer than a window: 34 / 33.
# - E: a value that opens inside an earlier reminder holds the opener (P0-2): 22, and 130,943 / 131,201.
# - A-unterminated: row A without its closing quote; a value masked to its line's end holds the closer
#   that ends the line (P0-3): 1 (limit None), 0 (40 and 2,048), and 130,958 / 131,113.
# - G: the same for a private key's closer, with no reminder at all: 23, in both modes.
# - F-held, F-never: a key that opens before a reminder the whole-text scrub keeps, which holds its
#   closer (P0-4): 28, and F-held at 130,984 / 131,140.
# - DU-before: a data URI just before a reminder whose closer a value holds (P0-5): `Zq9x300002` at 46,
#   and 130,964 / 131,158.
# The P2 rows pin the step: m5, a second opener inside a reminder whose opener a value holds (the
# review's mutant m5 showed it at 22); m6, a closer inside a quoted value in an erased key (m6: 44); and
# m7, a placeholder (a private key, a data URI) before row A, which only carrying the masks through the
# later layers keeps hidden.

REVIEW_R1 = {
    "d-an-unchecked-run-on": ('password = "' + _R + '"\nx = 1\ntoken = "' + _C + '"\npassword = "' + _R + '"\n'
                              + _BEGIN + "\n" + _C + "\nZq9x100011\n" + _END + "\n"),
    "d-longline-a-closer-held-unread": (_R + "a" * 17000 + ' x = "y" ' + _C + '\npassword = "' + _R + '"\n'
                                        + _BEGIN + "\n" + _C + "\nZq9x100111\n" + _END + "\n"),
    "e-a-value-opens-in-an-earlier-reminder": ('password = "' + _R + _C + _R + '"\n' + _BEGIN + "\n" + _C
                                               + "\nZq9x100021\n" + _END + "\n"),
    "a-unterminated": _R + "\n" + _BEGIN + '\npassword = "' + _C + "\nZq9x400001\n" + _END + "\n",
    "g-a-key-closer-ends-an-unterminated-value": (_BEGIN + '\npassword = "' + _END + "\nZq9x300002\n" + _END
                                                  + "\n"),
    "f-held": _BEGIN + '\nZq9x200002\npassword = "' + _R + '"\n' + _END + "\n" + _C + "\n",
    "f-never": _BEGIN + "\nZq9x200001\n" + _R + "\n" + _END + '\npassword = "' + _C + '"\n',
    "du-before": ("data:image/png;base64," + "QUJD" * 10 + _R + 'password = "' + _C + '"\nZq9x300001\n' + _C
                  + "\nZq9x300002\n-"),
    "m5-a-second-opener-inside": ('password = "' + _R + '"\n' + _BEGIN + "\n" + _R + "\n" + _END + "\n" + _C
                                  + "\nZq9x100031\n" + _END + "\n"),
    "m6-a-closer-in-a-value-in-the-key": (_R + "\n" + _BEGIN + '\npassword = "' + _C + '"\ntoken = "' + _END
                                          + '"\nZq9x100041\n' + _END + "\n"),
    "m7-a-key-before-row-a": (_BEGIN + "\nk1\n" + _END + "\n" + _R + "\n" + _BEGIN + '\npassword = "' + _C
                              + '"\nZq9x100051\n' + _END + "\n"),
    "m7-a-data-uri-before-row-a": ("data:image/png;base64," + "QUJD" * 10 + "\n.\n" + _R + "\n" + _BEGIN
                                   + '\npassword = "' + _C + '"\nZq9x100061\n' + _END + "\n"),
}


# --- Review r2 of #331: data URI run-ons past reminders --------------------------------------------
#
# Each row hid its value in the whole-text scrub and a within-line one, and showed it on 4890f0d60 with
# reminders stripped (output offsets alone, limits None and 2,048; review r2's figures for a4aded885 and
# 289f15a5c in brackets):
# - long prefix: a data URI prefix of 622 characters, past `_body_reaches`' 512-character look-back, before
#   DU-before's reminder: `Zq9x300002` at 46 [46], and 130,364 / 131,761 at the two edges (limit None).
#   The 513-character prefix (the first length the look-back missed) and one longer than a window
#   (16,822) show it too; the inner-opener row reaches an opener inside a reminder whose opener a value
#   holds (`Zq9x300079` at 22).
# - min2: a data URI just before a reminder the whole-text scrub keeps (a value holds its closer and none
#   follows); release's removal of it lets the body take the next data URI's `data`, so the next one's body
#   shows: `Zq8x001572` at 33 [80], and 130,919 / 131,144.
# - famB: the shift by one data URI goes on down a chain: the whole-text scrub's first body takes the
#   second's `data` and the third is whole, while in release's text the second takes the third's: 98 [118],
#   and 130,910 / 131,276 (run here). With four data URIs after the reminder, the same at 177 (run here).
#   (With an odd number after it, the whole-text scrub shows the value too.)
# - A data URI in a block's run-on text (which the whole-text scrub removes and release keeps) whose body
#   runs on past the block's end in release's text, through a reminder release removes, and takes the next
#   data URI's `data`: `Zq9x300031` at 44, and 130,888 / 131,222 (this round's fuzz, its seed 5011, cut down).

_U = "data:image/png;base64," + "QUJD" * 10
#: Data URI prefixes of 622, 513 and 16,822 characters (`;a=b` steps by 4, so 513 needs the `;ab`).
_LONG_PREFIX = "data:image/png" + ";a=b" * 150 + ";base64,"
_PREFIX_513 = "data:image/png" + ";a=b" * 122 + ";ab" + ";base64,"
_PREFIX_OVER_A_WINDOW = "data:image/png" + ";a=b" * 4200 + ";base64,"

REVIEW_R2 = {
    "r2-long-prefix": (_LONG_PREFIX + "QUJD" * 10 + _R + 'password = "' + _C + '"\nZq9x300001\n' + _C
                       + "\nZq9x300002\n-"),
    "r2-prefix-of-513": (_PREFIX_513 + "QUJD" * 10 + _R + 'password = "' + _C + '"\nZq9x300011\n' + _C
                         + "\nZq9x300012\n-"),
    "r2-prefix-over-a-window": (_PREFIX_OVER_A_WINDOW + "QUJD" * 10 + _R + 'password = "' + _C
                                + '"\nZq9x300021\n' + _C + "\nZq9x300022\n-"),
    "r2-long-prefix-inner-opener": ('password = "' + _R + '"\n' + _LONG_PREFIX + "QUJD" * 10 + _R + "\nx\n" + _C
                                    + "\nZq9x300079\n-"),
    "r2-min2-a-kept-reminder": _U + _R + 'password = "' + _C + "\n" + _U + "\nZq8x001572\n",
    "r2-famb-a-chain-of-three": _U + _R + 'passwd="' + _C + "\n" + _C + _U * 2 + "Zq8x005881",
    "r2-famb-a-chain-of-five": _U + _R + 'passwd="' + _C + "\n" + _C + _U * 4 + "Zq8x005882",
    "r2-release-s-data-uri-in-a-run-on": (_R + 'password = "' + _C + '"\n' + _U + _R + "Q\n" + _C + _U
                                          + "\nZq9x300031\n"),
}
#: Placed alone only: its prefix is longer than a window.
_ALONE_ONLY = {"r2-prefix-over-a-window"}


@pytest.mark.parametrize("name,place", [(name, place) for name in sorted(REVIEW_R2)
                                        for place in ("alone", "head-edge", "tail-first-line")
                                        if place == "alone" or name not in _ALONE_ONLY])
def test_every_data_uri_run_on_past_a_reminder_keeps_only_what_the_whole_scrub_keeps(name, place):
    """C-23.14, C-25.5 (review r2 of #331, the three data URI P0s): with reminders stripped the
    whole-text scrub and a within-line one hide the row's value, and so does every excerpt mode, at
    every limit, alone, at the head excerpt's edge and on the tail's first line."""
    prefixes = (_LONG_PREFIX, _PREFIX_513, _PREFIX_OVER_A_WINDOW)
    assert [len(p) for p in prefixes[:2]] == [622, 513] and len(prefixes[2]) > handoff._SPLIT_WINDOW_MAX
    assert all(handoff._DATA_URI_PREFIX_RE.fullmatch(p) for p in prefixes)
    text = erased_text(REVIEW_R2[name], place)
    assert (len(text) <= BUDGET) == (place == "alone")
    value = re.findall(r"Zq\d+x\d+", REVIEW_R2[name])[-1]
    assert value not in handoff.scrub_secrets(text, strip_reminders=True, whole=True)[0]
    assert value not in within_line_scrub(text, True)
    assert_keeps_only_what_the_whole_scrub_keeps(text)


def test_a_body_can_reach_a_reminder_without_a_data_uri():
    """C-23.14: an empty run after a removal or a full look-back window suffices."""
    text = _C + "A" * handoff._SPLIT_WINDOW_MAX
    prefixes = handoff._PrefixEnds(text)
    assert handoff._body_reaches(text, len(_C), len(_C), {len(_C)}, prefixes)
    assert not handoff._body_reaches(text, len(_C), len(_C), set(), prefixes)
    assert handoff._body_reaches(text, len(text), 0, set(), prefixes)
    assert not handoff._body_reaches(text, len(text) - 1, 0, set(), prefixes)


def test_the_data_uri_step_s_body_matches_are_linear_in_the_blocks():
    """Review r2 of #331, P1 (invariant 4): the data URI step's body matches (`_DATA_BODY_RE.match`)
    grow linearly with the blocks. On review r2's shape, k reminders each running on past release's
    and chained by a body character, 4890f0d60 followed every later block's chain again from each
    block: k(k+1)/2 matches. A chain of k data URIs after one such reminder is walked once."""
    counted = []
    body = handoff._DATA_BODY_RE

    class Counted:
        def match(self, *args):
            counted.append(1)
            return body.match(*args)

        def __getattr__(self, name):
            return getattr(body, name)

    shapes = {
        "chained-blocks": lambda k: _U + (_R + 'token="' + _C + '"\n' + _C + "Q\n") * k,
        "a-chain-of-data-uris": lambda k: _U + _R + 'passwd="' + _C + "\n" + _C + _U * k + "Zq8x005883",
    }
    for name, build in shapes.items():
        for k in (250, 1_000):
            counted.clear()
            with mock.patch.object(handoff, "_DATA_BODY_RE", Counted()):
                handoff._split_masks(build(k), True, handoff._Tally())
            assert len(counted) <= 4 * k + 16, (name, k, len(counted))


def test_the_data_uri_step_s_reads_are_linear_in_the_text():
    """C-23.14 (#331): one budget for all reads of the input in `_data_uri_run_ons`.

    Count character tests for regexes, the slices copied by `_run_back` and the split step
    (including each window passed to the quoted-value scrub), indexing and line searches.
    Only meter this step, since earlier layers also use the split and line readers."""
    expected = {("prefix", "finditer", "__contains__"), ("prefix", "match", "shift"),
                ("body", "match", "chain"), ("start", "match", "data_at"),
                ("line", "search", "end"), ("identifier", "match", "_data_uri_splits"),
                ("suffix", "search", "_data_uri_splits")}
    reads: dict[str, int] = {}

    def charge(part, n):
        reads[part] = reads.get(part, 0) + n
        if sum(reads.values()) > budget:
            raise regex_reads.OverBudget

    class Text(str):
        def __getitem__(self, key):
            part = super().__getitem__(key)
            caller = sys._getframe(1).f_code.co_name
            charge(caller, len(part))
            return part

        def rfind(self, sub, start, end):
            found = super().rfind(sub, start, end)
            charge("line-start", end - max(start, found))
            return found

    class Metered:
        """Check the emulated scans against the real pattern under the shared budget."""

        def __init__(self, name, pattern):
            self.name, self.pattern, self.emulated = name, pattern, regex_reads.emulated(pattern)

        def count(self, kind, text, pos, endpos):
            caller = sys._getframe(2).f_code.co_name
            # The quoted-value scrub works on a copy already charged to _SplitReader.values.
            if self.name in ("identifier", "suffix", "line") and caller == "_scrub_named_values":
                return
            assert (self.name, kind, caller) in expected
            if isinstance(text, Text):
                text = source  # the emulator's indexing is already counted by scan
            read, spans = self.emulated.scan(kind, text, pos, endpos, budget=budget - sum(reads.values()))
            assert spans == regex_reads.real_spans(kind, self.pattern, text, pos, endpos), (self.name, kind)
            charge(self.name, read)

        def match(self, string, pos=0, endpos=sys.maxsize):
            self.count("match", string, pos, endpos)
            return self.pattern.match(string, pos, endpos)

        def finditer(self, string, pos=0, endpos=sys.maxsize):
            self.count("finditer", string, pos, endpos)
            return self.pattern.finditer(string, pos, endpos)

        def search(self, string, pos=0, endpos=sys.maxsize):
            self.count("search", string, pos, endpos)
            return self.pattern.search(string, pos, endpos)

        def __getattr__(self, name):
            if name in ("fullmatch", "findall", "sub", "subn", "split", "scanner"):
                raise AttributeError(f"{name} is not counted: count it before the step uses it")
            return getattr(self.pattern, name)

    contains = handoff._PrefixEnds.__contains__

    def asked(self, at):
        nonlocal queries
        queries += 1
        return contains(self, at)

    step = handoff._data_uri_run_ons

    def metered_step(text, *args):
        assert text is source
        with mock.patch.multiple(
            handoff, _DATA_URI_PREFIX_RE=Metered("prefix", handoff._DATA_URI_PREFIX_RE),
            _DATA_BODY_RE=Metered("body", handoff._DATA_BODY_RE),
            _DATA_START_RE=Metered("start", handoff._DATA_START_RE),
            _LINE_END_RE=Metered("line", handoff._LINE_END_RE),
            _IDENTIFIER_RE=Metered("identifier", handoff._IDENTIFIER_RE),
            _SENSITIVE_SUFFIX_RE=Metered("suffix", handoff._SENSITIVE_SUFFIX_RE),
        ):
            return step(Text(text), *args)

    shapes = {
        "chained-blocks": lambda k: _U + (_R + 'token="' + _C + '"\n' + _C + "Q\n") * k,
        "a-chain-of-data-uris": lambda k: _U + _R + 'passwd="' + _C + "\n" + _C + _U * k + "Zq8x005884",
        "a-data-uri-per-block": lambda k: (_U + _R + 'token="' + _C + '"\n' + _C + "Q\n") * k,
        # Every failed prefix has 64 parameters and no ;base64, terminator.
        "failed-prefixes": lambda k: (_U + _R + 'token="' + _C + '"\ndata:x' + ";a" * 64
                                      + _C + 'password="nonexistent"\n') * k,
        # Release removes the reminder and consumes the next URI's `data`. The whole-text
        # scrub may keep it. Each shifted body ends in a key on the same unbroken line.
        "kept-on-one-line": lambda k: ('password="' + _U + _R + _C + _U + 'password="-') * k,
    }
    for name, build in shapes.items():
        counts: dict[int, dict[str, int]] = {}
        for k in (250, 1_000, 4_000):
            source = build(k)
            reads.clear()
            budget, queries = 16 * len(source), 0
            try:
                with (mock.patch.object(handoff, "_data_uri_run_ons", metered_step),
                      mock.patch.object(handoff._PrefixEnds, "__contains__", asked)):
                    handoff._split_masks(source, True, handoff._Tally())
            except regex_reads.OverBudget:
                pytest.fail(f"over the budget: {(name, k, len(source), budget, reads)}")
            if name in ("a-data-uri-per-block", "failed-prefixes"):
                assert queries >= k and reads["prefix"] >= len(source), (name, k, queries, reads)
            if name == "kept-on-one-line":
                assert all(reads[part] >= k for part in ("start", "suffix", "line", "_run_back")), reads
            counts[k] = {**reads, "total": sum(reads.values())}
            if k // 4 in counts:
                for part, count in counts[k].items():
                    assert count <= COUNT_GROWTH_MAX * counts[k // 4].get(part, 0), (name, k, part, counts)


@pytest.mark.parametrize("place", ["alone", "head-edge", "tail-first-line"])
@pytest.mark.parametrize("name", sorted(REVIEW_R1))
def test_every_reminder_outcome_the_step_reads_keeps_only_what_the_whole_scrub_keeps(name, place):
    """C-23.14, C-25.5 (review r1 of #331, P0-1 to P0-5 and P2): with reminders stripped (and kept,
    for G) the whole-text scrub and a within-line one hide the row's value, and so does every excerpt
    mode, at every limit, alone, at the head excerpt's edge and on the tail's first line."""
    text = erased_text(REVIEW_R1[name], place)
    assert (len(text) <= BUDGET) == (place == "alone")
    value = re.findall(r"Zq9x\d+", REVIEW_R1[name])[-1]
    for strip in (True, False) if name.startswith("g-") else (True,):
        assert value not in handoff.scrub_secrets(text, strip_reminders=strip, whole=True)[0]
        assert value not in within_line_scrub(text, strip)
    assert_keeps_only_what_the_whole_scrub_keeps(text)


def test_a_value_masked_to_its_line_s_end_holds_the_closer_that_ends_the_line():
    """Review r1 of #331, P0-3: `_closer_value_end` counts a value that ends exactly at a closer's end
    (an unterminated quote, masked to its line's end) as holding it; one that ends before the closer
    doesn't, and an opener's question is unchanged (opens before it, ends after its start)."""
    lines, reader = handoff._Lines, handoff._SplitReader
    held = 'k\npassword = "' + _END + "\nZq9x300003\n"
    closer = handoff._PEM_END_RE.search(held)
    assert handoff._closer_value_end(held, closer, 0, lines(held), reader()) == closer.end()
    shut = 'k\npassword = "x" ' + _END + "\n"
    assert handoff._closer_value_end(shut, handoff._PEM_END_RE.search(shut), 0, lines(shut), reader()) is None
    opener_held = 'password = "' + _R + '"\n'
    opener = handoff._REMINDER_START_RE.search(opener_held)
    assert handoff._closer_value_end(opener_held, opener, 0, lines(opener_held), reader(),
                                     point=opener.start(), scan=False) == opener_held.index("\n")


def test_the_reminder_walk_s_outcome_says_where_it_rests_on_a_closer_held_unread():
    """Review r1 of #331, P0-1: `_closer_splits` reports `(closes, low, reach)`; a block whose closer
    a value holds runs on and is known (`low == closes`); a closer on a line longer than a window is
    held unread, so the block may end there (`low`) or at the end of its run-on (`closes`)."""
    text = REVIEW_R1["d-longline-a-closer-held-unread"]
    spans = handoff._block_layer(handoff._SYSTEM_REMINDER_RE, "", text, None)[1]
    ends: list = []
    handoff._closer_splits(text, spans, handoff._REMINDER_START_RE, handoff._REMINDER_END_RE,
                           handoff._SplitReader(), ends=ends)
    first_closer = text.index(_C) + len(_C)
    second_closer = text.index(_C, first_closer) + len(_C)
    assert ends[0] == (second_closer, first_closer, second_closer)
    text = REVIEW_R1["a-unterminated"]
    spans = handoff._block_layer(handoff._SYSTEM_REMINDER_RE, "", text, None)[1]
    ends = []
    handoff._closer_splits(text, spans, handoff._REMINDER_START_RE, handoff._REMINDER_END_RE,
                           handoff._SplitReader(), ends=ends)
    assert ends[0][:2] == (None, None)                 # it surely never closes


def test_the_erased_key_walk_reads_each_closer_once():
    """Review r1 of #331, P1-1: on the quadratic shape (`SCALED_GROWTH_SHAPES`), the searches for a
    private key closer read the text past the reminder once, whatever the number of keys: 289f15a5c's
    read 1.25 M characters at 100 keys and 80.0 M at 800. Every `_PEM_END_RE` search `_split_masks`
    makes is counted, through `_Ahead` or made directly (review r2 of #331, P2: mutant p1-1b's direct
    searches passed a count of `_Ahead`'s alone)."""
    reads = []
    closer = handoff._PEM_END_RE

    class Counted:
        def search(self, text, pos=0, endpos=sys.maxsize):
            match = closer.search(text, pos, endpos)
            reads.append((match.end() if match is not None else min(len(text), endpos)) - pos)
            return match

        def __getattr__(self, name):
            return getattr(closer, name)

    for m in (100, 800):
        text = ('password = "' + _R + '"\n' + _R + "\n" + (_BEGIN + "\nZq9x5\n" + _END + "\n") * m + _C
                + "\n" + "-----END PUBLIC KEY-----\n" * (5 * m))
        reads.clear()
        with mock.patch.object(handoff, "_PEM_END_RE", Counted()):
            handoff._split_masks(text, True, handoff._Tally())
        assert reads and sum(reads) <= 2 * len(text), (m, sum(reads))


@hypothesis.settings(max_examples=300, deadline=None, derandomize=True, database=None)
@hypothesis.given(parts=st.lists(REVIEW_R1_PARTS, min_size=1, max_size=24))
def test_drawn_reminder_outcomes_keep_only_what_the_whole_scrub_keeps(parts):
    """Review r1 of #331 (invariant 1, property): over drawn texts of the review's shapes, no value
    that the whole-text scrub and a within-line one both hide shows in any excerpt mode, at any limit,
    in either reminder mode; within the budget each mode is the excerpt scrub, cut. 289f15a5c's step
    showed such values in the E, F and G classes (review r1's 60 of 6,018 drawn texts)."""
    text = "".join(parts) + "Zq7x100005\n"
    assert_keeps_only_what_the_whole_scrub_keeps(text, within=True)


@pytest.mark.parametrize("name", sorted(ERASED) + sorted(CASCADES) + sorted(SPLITS) + sorted(REVIEW_R1)
                         + sorted(REVIEW_R2))
def test_the_erased_key_step_only_adds_masks(name, monkeypatch):
    """Issue #325 (invariant 3, superset): `_split_masks` with the step resolves the same text and
    masks every character it masks without the step (`_erased_keys` and `_data_uri_run_ons` adding
    nothing), which is a4aded885's code path but for review r1 of #331's P0-3 (a value masked to its
    line's end holds the closer that ends it, so more blocks run on): the step reads its windows
    last, out of what the other layers left of the read budget."""
    text = (ERASED.get(name) or SPLITS.get(name) or REVIEW_R1.get(name) or REVIEW_R2.get(name)
            or cascade_text(name, "short"))
    for strip in (False, True):
        resolved, masks = handoff._split_masks(text, strip, handoff._Tally())
        with monkeypatch.context() as patched:
            patched.setattr(handoff, "_erased_keys", lambda *_args: ([], [], {}, []))
            patched.setattr(handoff, "_data_uri_run_ons", lambda *_args: [])
            before, base = handoff._split_masks(text, strip, handoff._Tally())
        covered = {i for a, b in masks for i in range(a, b)}
        assert resolved == before and all(i in covered for a, b in base for i in range(a, b)), (name, strip)


GAINED = "Zq5x123456"


@pytest.mark.parametrize("shape", ["token:--x_token {s}\n", "sent Cookie: --password\n{s} x\n"],
                         ids=["flag-after-a-key", "flag-after-a-cookie"])
@pytest.mark.parametrize("at", [1_000, 299_000], ids=["head", "tail"])
def test_an_excerpt_hides_what_only_the_head_s_scrub_hides(shape, at):
    """C-23.14 (#239 round 9): an excerpt may hide more than the whole-text scrub, never
    less. Here release's excerpt shows the value and the head's hides it, as the whole
    text's scrub does, so the excerpt hides it too, in the head excerpt and in the tail."""
    shape = shape.replace("{s}", GAINED)
    text = around(at - len(shape), shape, 300_000)
    assert GAINED in scrub_release.scrub_bounded(text, None)[0]
    assert GAINED not in handoff.scrub_secrets(text, whole=True)[0]
    out, count = handoff.scrub_bounded(text, None)
    assert GAINED not in out and count >= scrub_release.scrub_bounded(text, None)[1]


# --- the assembled brief is scrubbed whole (C-23.36) -----------------------------------

def test_a_brief_over_the_budget_is_scrubbed_whole_not_replaced(tmp_path):
    """C-23.14, C-23.36: the final pass over an assembled brief is not the excerpting
    scrub: a brief over the budget had become the omission marker alone. A value
    between where a head and a tail excerpt would end is still found."""
    middle = "handoff note: token = Zq1middlesecret99\n"
    recent = prose(200_000) + middle + prose(100_000)
    text, redactions = handoff.assemble(
        provider="Claude Code", source_label="session", session_id="s", transcript="/t.jsonl",
        source_cwd=None, cwd=tmp_path, original="the task", recent_title="Recent", recent=recent,
        progress="Not present.", repository="Not collected.", redactions=0)
    assert text.startswith("# Cross-agent handoff") and "## Repository state" in text
    assert "characters omitted" not in text
    assert "Zq1middlesecret99" not in text and "handoff note: token = [REDACTED]" in text
    assert redactions == 1 and "Credential/binary redactions in this brief: 1" in text


def write_policy(tmp_path, **caps) -> Path:
    policy = json.loads(DEFAULT_POLICY_PATH.read_text())
    policy["sessions"]["handoff_caps"].update(caps)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(policy))
    return path


def test_policy_refuses_brief_caps_the_final_scrub_could_not_hold(tmp_path):
    """C-23.36: the brief's sections (and room for its header) must fit the
    scrubber's bound, which the final whole-brief pass relies on."""
    defaults = load_policy(DEFAULT_POLICY_PATH)["sessions"]["handoff_caps"]
    others = defaults["recent"] + defaults["progress"] + defaults["repository"]
    fits = load_policy(write_policy(tmp_path, original_task=HANDOFF_BRIEF_MAX_CHARS - others))
    assert sum(fits["sessions"]["handoff_caps"][k] for k in
               ("original_task", "recent", "progress", "repository")) == HANDOFF_BRIEF_MAX_CHARS
    with pytest.raises(PolicyError, match=r"sessions\.handoff_caps.*at most 245,760"):
        load_policy(write_policy(tmp_path, original_task=HANDOFF_BRIEF_MAX_CHARS - others + 1))


# --- credential-read suppression for inputs of any size (C-23.14) -----------------------

BIG = "".join(f"def f{i}(x):\n    return x + {i}\n" for i in range(12_000))


@pytest.mark.parametrize("name,value,sensitive", [
    ("Write", {"file_path": "/work/app.py", "content": BIG}, False),
    ("Edit", {"file_path": "/work/app.py", "old_string": BIG, "new_string": BIG + "\n"}, False),
    ("Write", {"file_path": "/work/.env", "content": BIG}, True),
    ("Bash", {"command": "cat > gen.py <<'EOF'\n" + BIG + "EOF\nprintenv\n" + BIG}, True),
    ("Bash", {"command": BIG + "\nsudo -E -H env | sort\n"}, True),
], ids=["write", "edit", "write-dotenv", "printenv-in-the-middle", "wrapper-env-at-the-end"])
def test_a_tool_input_of_any_size_is_classified_by_what_it_holds(name, value, sensitive):
    """C-23.14, C-25.5 (review of 7da13417, finding 2): an input over the budget was
    called a credential read, so a large `Write` showed as hidden and its result was
    left out of handoffs. It is matched in full, in linear time, like any other."""
    assert len(handoff._tool_corpus(value)) > BUDGET
    assert handoff.sensitive_tool_call(name, value) is sensitive
    started = redact.tool_started(name, value, tool_id="t1")
    assert started["hidden"] is sensitive
    if not sensitive:
        assert started["summary"] == "file_path: /work/app.py"


def _probe(script: str) -> dict:
    """A regressed, GIL-holding matcher runs in a bounded child of its own."""
    source = (f"import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})\n"
              "from subfleet.sessions.handoff import sensitive_tool_call\n" + script)
    result = subprocess.run([sys.executable, "-c", source], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("run", ["-time ", "-exec ", "-a,time ", "-x -nice "])
def test_wrapper_flag_runs_are_matched_in_linear_time(run):
    """C-23.14: every wrapper word inside a run of flags (`-time -time …`) had
    searched the rest of the run again, quadratic in its length: 0.46 s of CPU for
    16 KiB on 7da13417, about two minutes for 256 KiB, while the scrubber's bound
    let such an input through."""
    measured = _probe(f"run = {run!r}\n" + '''
import json
from tests.cpu_scaling import best_cpu_samples

def make_call(size):
    text = run * (size // len(run))
    def call():
        assert not sensitive_tool_call("Bash", {"command": text})
    return call

print(json.dumps(best_cpu_samples(make_call, (65536, 262144))))
''')
    assert measured["ratio"] < GROWTH_RATIO_MAX, measured
    # Retain the original absolute CPU bound at its original input size.
    assert measured["65536"] < 0.5, measured


#: The single pattern `_env_after_wrapper` replaces, as it stood in 7da13417: the
#: reference its walk is checked against.
ORIGINAL_ENV = re.compile(
    r"(?:^[ \t]*|[;&|(`]\s*|\b(?:sudo|doas|nice|nohup|time|command|exec|xargs)\s+(?:-\S+\s+)*"
    r"|[\"'`](?:command|cmd)[\"'`]?\s*:\s*[\"'`]|\bcmd\s*:\s*[\"'`]|\s-l?c\s+[\"'])"
    r"(?:[\w.~-]*/)*env(?=[\s;&|)\"'`]|$)", re.IGNORECASE | re.DOTALL | re.MULTILINE)
ENV_PATTERN = next(p for p in handoff._SENSITIVE_TOOL_PATTERNS if p.pattern.endswith(handoff._ENV_COMMAND))
TOKENS = st.sampled_from([
    "sudo", "SUDO", "time", "-time", "nice", "xargs", "command", "exec", "doas", "nohup", "env", "ENV",
    "/usr/bin/env", "./env", "-x/env", "-E", "-n", "5", "--", "-", "-a,time", "x", "environ", "envy",
    ";", "&", "|", "(", ")", "`", "'", '"', ":", "cmd", "-c", "-lc", "sh", "\\",
])
SPACES = st.sampled_from([" ", "  ", "\t", "\n", ""])


@hypothesis.settings(max_examples=2_000, deadline=None)
@hypothesis.given(st.lists(st.tuples(TOKENS, SPACES), max_size=14))
def test_the_wrapper_walk_matches_the_single_pattern(parts):
    """C-23.14 (differential): the linear walk plus the remaining pattern find `env`
    exactly where the single 7da13417 pattern did."""
    text = "".join(token + space for token, space in parts)
    split = ENV_PATTERN.search(text) is not None or handoff._env_after_wrapper(text)
    assert split is (ORIGINAL_ENV.search(text) is not None), text
