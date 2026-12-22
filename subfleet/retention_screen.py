"""Read-only, fail-closed screening of the bytes selected for archive offload.

Only fixed rule identifiers cross the reporting boundary. No extraction, Git
checkout, live job lookup or execution of archived commands is involved.
"""
from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import re
import select
import stat
import struct
import subprocess
import tarfile
import time
import zipfile
import zlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import retention_archive as rarch
from . import retention_fs as rfs
from .adapters.base import FROZEN_STREAM_NAME, RAW_STREAM_NAME, STDOUT_NAME

if TYPE_CHECKING:
    from .retention_offload import Plan


REASONS = {
    "policy": "a valid --cleared FILE is required",
    "changed": "the cleared list changed after planning",
    "repository": "missing or uncleared repository",
    "name": "excluded archive or manifest name",
    "history": "excluded Git name or message",
    "git": "Git history could not be fully checked",
    "records": "excluded job record",
    "container": "excluded container member",
    "opaque": "container could not be fully checked",
    "unreadable": "archive could not be fully checked",
    "integrity": "payload missing or inconsistent with its recorded size or checksum",
    "checksum": "offload.json records no checksum for the bundle",
    "limit": "screening limit reached",
}
MANIFEST_LIMIT = 32 << 20
_FILE_LIMIT = 64 << 20
_RECORD_LIMIT = 4 << 20
_SECONDS = 30
_NAMES = (
    "frs", "spi", "lcfs", "lcf", "was", "etb", "hbai", "ukds", "ukda", "uk data",
    "efs", "fes", "ukhls", "bhps", "usoc", "ashe", "lfs", "slc", "eu silc", "silc", "facs", "dwp", "hmrc", "ons",
    "family resources survey", "survey of personal incomes", "living costs and food",
    "wealth and assets survey", "effects of taxes and benefits", "households below average income",
    "family expenditure survey", "expenditure and food survey", "understanding society",
    "household longitudinal study", "british household panel survey", "labour force survey",
    "annual survey of hours and earnings", "uk data service", "secure lab",
    "family resource survey", "annual population survey", "health survey for england",
    "english longitudinal study of ageing", "families and children study", "qlfs", "uklfs", "apsp",
)
_PARTS = re.compile(r"[^\W_]+")
_SEPARATORS = re.compile(r"[\W_]+")
# Survey names that are also everyday words. Prose is judged by its context.
_EVERYDAY = ("was", "ons", "lfs")
_AMBIGUOUS = re.compile(r"(?<![^\W_])(?:%s)(?![^\W_])" % "|".join(_EVERYDAY), re.I)
_SURVEY = re.compile(r"(?:rounds?|waves?|microdata|weights?|surveys?|releases?|datasets?|(?:19|20)\d\d)\d*", re.I)
_GIT = re.compile(r"(?:git(?:[ \t]+|-)|(?:filter|diff|merge)=)\Z", re.I | re.ASCII)
_ENV = re.compile(r"_[a-zA-Z0-9_]+")
_SUFFIX = r"(?:\d{1,8}(?:v\d{1,2}|q[1-4])?|\d{1,2}[a-z]|w\d{1,2}[a-z]?|v\d{1,2}|q[1-4])"
_YEAR = r"(?:19|20)\d{2}(?:(?:19|20)?\d{2})?(?:v\d{1,2}|q[1-4])?"
_YEARS = re.compile(_YEAR + r"(?!\d)", re.I)
# Suffixes that no change of case or digit sets off, as in `abcw7` and `abcv2`.
_ATTACHED = re.compile(r"(?:w\d{1,2}[a-z]?|v\d{1,2}|q[1-4])(?![^\W_])", re.I)
_CHUNK = 32 << 10
_FREE_TEXT = frozenset({"prompt", "message", "text", "note", "notes"})
_PROMPT = re.compile(r"(?:^|[^a-z0-9])prompts?(?![a-z0-9])", re.I)
_COMMAND = re.compile(r"(?:^|[^a-z0-9])(?:command|cmd|argv|cwd|workdir|worktree|working.?directory)s?(?![a-z0-9])", re.I)
_OPERAND = re.compile(r"(?:^|[^a-z0-9])(?:arg|argument|ref|branch|path|file|folder)s?(?![a-z0-9])", re.I)
_LAUNCH = re.compile(r"(?:^|[^a-z0-9])launch(?:es|s)?(?![a-z0-9])", re.I)
_MESSAGES = frozenset({
    "COMMIT_EDITMSG", "MERGE_MSG", "SQUASH_MSG", "TAG_EDITMSG", "EDIT_DESCRIPTION",
    "rebase-merge/message", "rebase-apply/message",
})
_COMMIT = re.compile(
    r"(?:(?:[0-9a-f]{40,64} ){2}[^<>\t\n]+ <[^<>\t\n]*> \d+ [+-]\d{4}\t)?"
    r"commit(?: \((?:initial|amend|merge)\))?:[ \t]+"
)
_GENERATED = re.compile(
    r"#|(?:modified|new file|renamed|deleted|copied|typechange|both modified|both added|both deleted):"
    r"|Merge (?:branch|branches|remote-tracking branch|tag|pull request)\b", re.I,
)
# A log can hold text still carrying JSON escapes or terminal sequences, and
# their letters then run into the next word. Each level of nested JSON is one
# more decoding, so a newline eight levels down has 128 backslashes. Colours at
# every one of those levels give about 50 distinct readings.
_LEVELS = 8
_READINGS = 64
_ESC = r"e|x1[bB]|033|u001[bB]"  # What follows the backslash in a written ESC.
_BEL = r"a|007|x07|u0007"  # The same for the BEL that ends a title.
_CSI = r"\[[0-?]*+[ -/]*+[@-\[\]-~]"
# JSON escapes. The first two alternatives keep a backslash that is no escape:
# the end of a title or link, and `refs\heads`, a Git folder in a Windows path.
_ESCAPE = re.compile(
    r"\x1b(?P<title>[\]PX^_][^\x07\x1b]*+)\x1b\\|\\refs\\(?:heads|notes|remotes|stash|tags)(?![^\W_])"
    r"|\\(?:(?P<one>[\"\\/bfnrt])"
    r"|u(?P<high>[dD][89abAB][0-9a-fA-F]{2})\\u(?P<low>[dD][c-fC-F][0-9a-fA-F]{2})"
    r"|u(?P<unit>[0-9a-fA-F]{4}))"
)
_SHORT = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
# Terminal sequences, raw or written. Those that move the cursor or clear what
# came before separate words. The rest, such as colours and links, leave the
# text on both sides joined. A doubled backslash is no ESC until it is decoded.
_TERMINAL = re.compile(
    r"(?:\x1b|\\(?:(?P<pair>\\)|" + _ESC + r"))(?(pair)|(?:"
    r"(?P<apart>\[(?:[0-9;:]*+[@-IL-MPSTZ`adefrsu]|\??[1-3][JK]|\?(?:47|104[79])[hl])|[8cDEM])"
    r"|" + _CSI +
    # A title or link ends at BEL or at ESC backslash. Looking for the end stops
    # at the next sequence of this kind, so many open titles take linear time.
    r"|[\]PX^_](?:[^\x07\x1b\\]++|\\\\|\\(?!" + _BEL + r"|(?:" + _ESC + r")[\[\\\]PX^_]))*+"
    r"(?:\x07|\\(?:" + _BEL + r")|\x1b\\|\\(?:" + _ESC + r")\\{1,2})"
    r"|[ -/]+[0-~]|[0-OQ-WYZ\\`-~]))"
)
_HAS_TERMINAL = re.compile(r"\x1b|\\(?:" + _ESC + ")")
# Half of a surrogate pair stands for text that could not be decoded.
_BROKEN = re.compile(r"[\ud800-\udfff]")
# The second check decodes nothing. It takes the words and parameters straight
# after each backslash or ESC. A complete title or link is passed over, so the
# backslash that ends it is not a mark, and neither is one before `refs/heads`.
_MARKS = re.compile(
    r"\x1b\][^\x07\x1b\\]*\x1b\\"
    r"|[\\\x1b](?![nrt]?refs[\\/]+(?:heads|notes|remotes|stash|tags)(?![^\W_]))"
    r"([0-9A-Za-z\x80-\U0010ffff\[\](){}:;<=>?]+)"
)
_DOTS = {0x130: "i", 0x131: "i"}  # The capital I with a dot and the small one without.
_LONG = 5  # A name this long is matched without looking at its boundaries.
_DROP = 5  # The longest escape that can run into a name, as in `u000a`.
_RANDOM_LENGTH = 16  # Shorter words are never taken for random ones.


def _isolated(text: str, start: int, end: int) -> bool:
    """Only relax a complete prose token. Quotes, variables, links, path
    separators, drive letters, extensions and filename affixes stay strict."""
    return ((not start or text[start - 1].isspace()) and
            (end == len(text) or text[end].isspace() or
             text[end] in ".,!?;:" and (end + 1 == len(text) or text[end + 1].isspace())))


def _ordinary(text: str, match: re.Match[str]) -> bool:
    start, end = match.span()
    token = match[0]
    before = text[max(0, start - 256):start]
    if token.lower() == "lfs":
        if before[-4:].upper() == "GIT_":
            env = _ENV.match(text, end, end + 256)
            return bool(env and (_isolated(text, start - 4, env.end()) or
                                 (start == 4 or text[start - 5].isspace()) and text.startswith("=", env.end())))
        git = _GIT.search(before)
        return bool(git and _isolated(text, start - len(git[0]), end))

    if token == "ons" and before[-4:].lower() == "add-":
        start -= 4
        before = before[:-4]
    elif token not in ("was", "Was"):
        return False
    if not _isolated(text, start, end):
        return False
    left = _PARTS.findall(before)[-4:]
    right = _PARTS.findall(text[end:end + 256])[:4]
    if (start > len(before) and len(left) < 4) or (end + 256 < len(text) and len(right) < 4):
        return False  # We could not see enough context in the bounded window.
    if left and left[-1].lower() == "cd":
        return False
    return not any(_SURVEY.fullmatch(word) for word in left + right)


def _deadline(deadline: float | None) -> None:
    if deadline is not None:
        _require(time.monotonic() < deadline, "limit")


def _pieces(text: str, deadline: float | None) -> Iterator[str]:
    """Bound the work between two looks at the clock."""
    for start in range(0, len(text), _CHUNK):
        _deadline(deadline)
        yield text[start:start + _CHUNK]


def _show(text: str, deadline: float | None) -> str:
    """What a terminal leaves of its control sequences, raw or written."""
    def out(match: re.Match[str]) -> str:
        _deadline(deadline)
        return match[0] if match["pair"] else " " if match["apart"] else ""

    return _TERMINAL.sub(out, text) if _HAS_TERMINAL.search(text) else text


def _decode(text: str, deadline: float | None) -> str:
    """What a JSON reader makes of one level of escapes."""
    def out(match: re.Match[str]) -> str:
        _deadline(deadline)
        title, one, high, low, unit = match.groups()
        if title:
            return "\x1b" + _ESCAPE.sub(out, title) + "\x1b\\"
        if one:
            return _SHORT[one]
        if high:
            return chr(0x10000 + ((int(high, 16) & 0x3FF) << 10) + (int(low, 16) & 0x3FF))
        return chr(int(unit, 16)) if unit else match[0]

    return _ESCAPE.sub(out, text) if "\\" in text else text


def _readings(text: str, deadline: float | None) -> Iterator[str]:
    """Yield the text, then each distinct text that showing and decoding it
    give, in any order. Each is complete, so offsets need no mapping."""
    seen = {text}
    level = [text]
    for depth in range(_LEVELS + 1):
        decoded: list[str] = []
        for reading in level:  # This list grows while it is read.
            yield reading
            if "\\" not in reading and "\x1b" not in reading:
                continue
            for step, found in ((_show, level), (_decode, decoded)):
                new = step(reading, deadline)
                if new not in seen:
                    _require(len(seen) < _READINGS and (found is level or depth < _LEVELS), "limit")
                    seen.add(new)
                    found.append(new)
        level = decoded


def _fold(text: str) -> str:
    """Ignore case, for texts and names alike. Each character gives exactly one,
    whatever stands around it, so offsets hold and a text can be cut anywhere."""
    if text.isascii():
        return text.lower()
    text = text.translate(_DOTS)
    folded = text.casefold()
    if len(folded) == len(text):
        return folded
    return "".join(c.casefold() if len(c.casefold()) == 1 else c.lower() for c in text)


def _words(text: str, deadline: float | None) -> tuple[str, str]:
    """Keep one space between words, and return them as written and folded."""
    words = "".join(_SEPARATORS.sub(" ", piece) for piece in _pieces(text, deadline))
    while "  " in words:  # A run of separators that was cut leaves several.
        words = words.replace("  ", " ")
    return words, "".join(map(_fold, _pieces(words, deadline)))


def _places(text: str, name: str, deadline: float | None) -> Iterator[int]:
    """Each search covers the names that start in one block, wherever they end."""
    for block in range(0, len(text), _CHUNK):
        _deadline(deadline)
        at = block - 1
        while (at := text.find(name, at + 1, block + _CHUNK + len(name) - 1)) >= 0:
            yield at


def _break(words: str, at: int) -> bool:
    """Whether a word ends here: at a space, between a letter and a digit, or
    at a change of case, as in load|Abc|File, ABC|File and ABC|file."""
    if at in (0, len(words)) or " " in words[at - 1:at + 1]:
        return True
    left, right = words[at - 1], words[at]
    if left.isdecimal() != right.isdecimal():
        return True
    if right.isupper():
        return left.islower() or words[at + 1:at + 2].islower()
    return right.islower() and left.isupper() and words[at - 2:at - 1].isupper()


def _apart(words: str, start: int, end: int, years: bool) -> bool:
    """Whether a name is a word, or is set off on both sides within one. It may
    have a number, version, quarter or wave attached, or just a year."""
    if not _break(words, start):
        return False
    if years and words[end:end + 1].isdecimal():
        return bool(_YEARS.match(words, end))
    return (_break(words, end) or words[end - 1].isdecimal() and words[end].isdecimal()
            or not years and bool(_ATTACHED.match(words, end)))


def _random(word: str, deadline: float | None) -> bool:
    """Whether a word is an identifier, key or signature made of random
    characters. Those change case or turn to a digit at half of their positions
    or more, so a short name turns up in them by chance. People's own compound
    words, such as loadAbcDataFrom2019File, do so at two in five at most."""
    if len(word) < _RANDOM_LENGTH:
        return False
    breaks = 0
    for start in range(0, len(word), _CHUNK):
        _deadline(deadline)
        breaks += sum(_break(word, at) for at in range(max(1, start), min(start + _CHUNK, len(word))))
    return breaks * 5 > (len(word) - 1) * 2


def _inside(words: str, lower: str, names: tuple[tuple[str, bool], ...], deadline: float | None,
            *, bare: bool = True, spared: Callable[[], None] | None = None) -> bool:
    """The one place where a short name is decided. All it needs is the word or
    words that hold the name, up to the space on each side. It has the complete
    text, so they are always there, and the end of a block changes nothing.
    `spared` is called for a name that only the exception for random words lets
    through."""
    random: dict[int, bool] = {}
    for name, strict in names:
        left = right = 0  # The last word looked at. Each word is judged once.
        for start in _places(lower, name, deadline):
            end = start + len(name)
            if not _apart(words, start, end, name == "spi" and not strict):
                continue
            if not bare and words[start - 1:start] in ("", " ") and words[end:end + 1] in ("", " "):
                continue
            if strict or _YEARS.match(words, end):
                return True
            if start >= right:
                left = words.rfind(" ", 0, start) + 1
                right = words.find(" ", end)
                right = len(words) if right < 0 else right
                if left not in random:
                    random[left] = _random(words[left:right], deadline)
            if not random[left]:
                return True
            if spared:
                spared()
    return False


@dataclass(frozen=True)
class _Matcher:
    """Two checks, where a hit in either is a match. The first looks for every
    name in every reading. The second looks for short names in the text as
    written, straight after an escape."""
    # Names under five letters or digits, and whether an operator gave them.
    names: tuple[tuple[str, bool], ...] = ()
    long: tuple[str, ...] = ()
    prose: bool = False
    # In prose, the listed names that are also everyday words, and an escape
    # written straight before one.
    everyday: tuple[tuple[str, bool], ...] = ()
    written: re.Pattern[str] | None = None
    short: re.Pattern[str] | None = None

    def search(self, text: str, *, deadline: float | None = None, structured: bool = False,
               spared: Callable[[], None] | None = None) -> bool:
        """Text that cannot be settled is a match for a caller with no
        deadline, which wants an answer and not a hold."""
        if not (self.names or self.long or self.everyday):
            return False
        try:
            if self._plain(text, deadline):
                return True
            for reading in _readings(text, deadline):
                _require(reading.isascii() or not _BROKEN.search(reading), "unreadable")
                words, lower = _words(reading, deadline)
                # Offsets do not matter among the letters, so spell out `ss` too.
                letters = lower.replace(" ", "").casefold()
                if (any(True for name in self.long for _ in _places(letters, name, deadline))
                        or self._found(reading, words, lower, deadline, structured, spared)):
                    return True
            return False
        except Hold:
            if deadline is None:
                return True
            raise

    def _found(self, text: str, words: str, lower: str, deadline: float | None, structured: bool,
               spared: Callable[[], None] | None = None) -> bool:
        if _inside(words, lower, self.names, deadline, spared=spared):
            return True
        if not self.everyday:
            return False
        # Written `\nWas` is an everyday word on a new line. Only an escape that
        # really stands there is taken out, and only for these names.
        if self.written and ("\\" in text or "\x1b" in text):
            words, lower = _words(self.written.sub(" ", text), deadline)
        if _inside(words, lower, self.everyday, deadline, bare=False, spared=spared):
            return True
        # Decoded fields decide the meaning of bare tokens in JSON. Elsewhere the
        # text around one decides, and it is read from the whole text too.
        for start in range(0, 0 if structured else len(text), _CHUNK):
            _deadline(deadline)
            for match in _AMBIGUOUS.finditer(text, start, start + _CHUNK + 3):
                if match.start() < start + _CHUNK and not _ordinary(text, match):
                    return True
        return False

    def _plain(self, text: str, deadline: float | None) -> bool:
        """The second check. It uses no decoding, so a fault in the readings
        cannot hide a short name from both checks. A long name needs no
        boundary, so the text as written, the first reading, does that for it."""
        if self.short and ("\\" in text or "\x1b" in text):
            for mark in _MARKS.finditer(text):
                _deadline(deadline)
                if mark[1] and self.short.search(_fold(mark[1])):
                    return True
        return False


def _matcher(extra: list[str], *, prose: bool = False, operators_only: bool = False) -> _Matcher:
    names: dict[str, bool] = {}
    everyday: dict[str, bool] = {}
    short: list[str] = []
    long: dict[str, None] = {}

    def add(name: str, *, strict: bool = False) -> None:
        parts = [_fold(part) for part in _PARTS.findall(name)]
        _require(parts)
        joined = "".join(parts)
        if len(joined) >= _LONG:
            long[joined.casefold()] = None
            return
        bare = prose and not strict and name in _EVERYDAY
        for spelling in (joined, " ".join(parts)):
            (everyday if bare else names).setdefault(spelling, strict)  # An operator's own name comes first.
        suffix = _YEAR if name == "spi" and not strict else _SUFFIX
        short.append(re.escape(joined) + (suffix if bare else f"(?:{suffix})?"))

    for name in extra:
        _require(isinstance(name, str) and 0 < len(name) <= 128)
        add(name, strict=True)
    if not operators_only:
        for name in _NAMES:
            add(name)
            if " and " in name:  # An ampersand is itself a separator, including without spaces.
                add(name.replace(" and ", " & "))
    after = r"(?<![^\W_])[^\W_]{0,%d}(?:%s)(?![^\W_])" % (_DROP, "|".join(short))
    written = (r"(?:\\(?:[bfnrt]|u[0-9a-fA-F]{4})|(?:\x1b|\\(?:" + _ESC + r"))" + _CSI + r")"
               r"(?=(?i:" + "|".join(everyday) + r")(?![^\W_]))")
    return _Matcher(tuple(names.items()), tuple(long), prose, tuple(everyday.items()),
                    re.compile(written) if everyday else None, re.compile(after) if short else None)


class Hold(Exception):
    def __init__(self, rule: str):
        self.rule = rule
        super().__init__(REASONS[rule])


def _require(ok: object, rule: str = "unreadable") -> None:
    if not ok:
        raise Hold(rule)


def decode(raw: bytes) -> Any:
    """Do not let a repeated key erase evidence, including in the policy."""
    def unique(pairs):
        result = dict(pairs)
        _require(len(result) == len(pairs))
        return result

    def invalid(_):
        raise Hold("unreadable")

    # A small byte string can otherwise allocate millions of empty objects.
    _require(sum(raw.count(c) for c in (b",", b"{", b"[")) <= 2_000_000, "limit")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid)


def _read(parent: int | None, name: str | Path, limit: int, size: int | None = None) -> bytes:
    fd = os.open(name, rfs.O_FILE, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and (size is None or size == info.st_size))
        _require(0 <= info.st_size <= limit, "limit")
        data = stream.read(info.st_size + 1)
        _require(len(data) == info.st_size)
        return data


def _payload(parent: int, name: str, size: int, expected: str | None) -> bytes:
    try:
        data = _read(parent, name, _FILE_LIMIT, size)
    except (Hold, OSError):
        raise Hold("integrity") from None
    _require(expected is None or hashlib.sha256(data).hexdigest() == expected, "integrity")
    return data


def _absolute(value: Any) -> bool:
    return (isinstance(value, str) and value.startswith("/") and "\0" not in value
            and all(p not in ("", ".", "..") for p in value[1:].split("/")))


@dataclass(frozen=True)
class Policy:
    path: Path
    sha256: str
    repositories: frozenset[str]
    names: _Matcher
    prose: _Matcher
    operators: _Matcher

    def confirm(self) -> None:
        try:
            if hashlib.sha256(_read(None, self.path, 65536)).hexdigest() == self.sha256:
                return
        except Exception:
            pass
        raise Hold("changed")

    def check(self, text: str, rule: str, *, prose: bool = False,
              deadline: float | None = None, structured: bool = False,
              spared: Callable[[], None] | None = None) -> None:
        if (self.prose if prose or structured else self.names).search(
                text, deadline=deadline, structured=structured, spared=spared):
            raise Hold(rule)


def load(path: Path | None) -> Policy:
    try:
        _require(path is not None)
        raw = _read(None, path, 65536)
        obj = decode(raw)
        _require(isinstance(obj, dict) and obj.keys() <= {"repositories", "patterns"})
        repos, extra = obj["repositories"], obj.get("patterns", [])
        _require(isinstance(repos, list) and all(map(_absolute, repos)))
        _require(isinstance(extra, list) and len(extra) <= 128)
        return Policy(path, hashlib.sha256(raw).hexdigest(), frozenset(repos),
                      _matcher(extra), _matcher(extra, prose=True), _matcher(extra, operators_only=True))
    except Exception:
        raise Hold("policy") from None


class _Scan:
    """A shared budget for all files, objects and nested members of one archive."""

    def __init__(self, policy: Policy):
        self.policy = policy
        self.deadline = time.monotonic() + _SECONDS
        self.remaining = 256 << 20
        self.entries = 200_000
        self.members = 10_000
        self.spared = False  # Whether the exception for random words let a name through.

    def spare(self) -> None:
        self.spared = True

    def tick(self, size: int = 0) -> None:
        self.remaining -= size
        self.entries -= 1
        _require(0 <= size <= _FILE_LIMIT and self.remaining >= 0 and self.entries >= 0
                 and time.monotonic() < self.deadline, "limit")

    def check(self, text: str, rule: str, *, prose: bool = False, structured: bool = False) -> None:
        self.policy.check(text, rule, prose=prose, structured=structured, deadline=self.deadline, spared=self.spare)

    def strings(self, obj: Any, rule: str, *, fields: bool = True) -> None:
        if isinstance(obj, str):
            self.check(obj, rule)
        elif isinstance(obj, dict):
            self.tick()
            for key, value in obj.items():
                self.check(key, rule)
                if fields and rule == "records" and key in _FREE_TEXT and isinstance(value, str):
                    self.check(value, rule, prose=True)
                else:
                    nested = fields and rule == "records" and not (_COMMAND.search(key) or _OPERAND.search(key))
                    self.strings(value, rule, fields=nested)
        elif isinstance(obj, list):
            for value in obj:
                self.strings(value, rule, fields=fields)

    def message(self, text: str, *, reflog: bool = False) -> None:
        # Preserve phrases spanning lines. Re-check structural lines strictly,
        # including the identity and action before a reflog commit subject.
        # A written `\n` also starts a line, so look at every reading.
        self.check(text, "history", prose=True)
        for level, reading in enumerate(_readings(text, self.deadline)):
            for line in io.StringIO(reading, newline=None):
                self.tick()
                if reflog:
                    commit = _COMMIT.match(line, 0, 4096)
                    if commit:
                        self.check(commit[0], "history")
                        line = line[commit.end():]
                    elif not level:
                        self.check(line, "history")
                        continue
                if line.startswith("\t") or _GENERATED.match(line.lstrip()):
                    self.check(line, "history")

    def admin(self, path: str, text: str) -> None:
        if path.startswith("logs/"):
            self.message(text, reflog=True)
        elif path in _MESSAGES:
            self.message(text)
        else:
            self.check(text, "history")

    def manifest(self, plan: Plan) -> None:
        git = plan.manifest.get("git") or {}
        common = git.get("common")
        _require(isinstance(common, str) and common in self.policy.repositories, "repository")
        _require(plan.manifest.get("schema") == rarch.SCHEMA and plan.manifest.get("job_id") == plan.job_id)
        _require(plan.summary.get("manifest_sha256") == plan.manifest_sha256)
        self.check(plan.name, "name")
        self.strings(plan.summary, "name")
        self.strings(plan.manifest, "name")
        _require(not git.get("bundle_heads") or plan.bundle, "git")
        _require(not git.get("bundle_bytes") or plan.bundle, "git")

    def stored(self, plan: Plan, folder: int, job: dict) -> None:
        job_tree = plan.manifest["trees"].get("job", {})
        original = job_tree.get("original")
        prompt = job.get("prompt_path")
        required = None
        if prompt is not None:
            _require(_absolute(original) and _absolute(prompt) and prompt.startswith(original + "/"))
            required = prompt[len(original) + 1:]
        resolved = False
        for label, tree in plan.manifest["trees"].items():
            for entry in tree["entries"]:
                self.tick()
                path = entry["p"]
                _require(isinstance(path, str) and (not path or all(
                    p not in ("", ".", "..") for p in path.split("/"))))
                store = entry.get("store")
                kind = entry.get("sig", {}).get("t")
                if kind == "l":
                    _require(isinstance(entry.get("link"), str))
                if kind == "f":
                    _require(store or entry.get("regen") or entry.get("blob"))
                leaf = path.rsplit("/", 1)[-1].lower()
                stream = label == "job" and (leaf in (STDOUT_NAME, RAW_STREAM_NAME)
                                             or fnmatchcase(leaf, FROZEN_STREAM_NAME.format("*")))
                command = _COMMAND.search(leaf)
                launch = _LAUNCH.search(leaf)
                record = stream or label == "job" and (command or launch or _PROMPT.search(leaf))
                if label == "job" and path == required:
                    _require(not resolved and store and kind in (None, "f"))
                    record = resolved = True
                if stream or record and kind != "d":
                    _require(store and "link" not in entry)
                # The worktree's root gitfile is a pointer to the recorded
                # registration. Any other .git may be a separate repository.
                pointer = label == "worktree" and path.lower() == ".git" and kind == "f"
                if pointer:
                    _require(store, "git")
                else:
                    self.git_path(path, tree.get("original"))
                if not store:
                    continue
                size, expected = plan.stores[store]
                self.tick(size)
                data = _payload(folder, store, size, expected)
                if pointer:
                    target = data.decode().strip()
                    admin = plan.manifest["git"].get("admin")
                    _require(_absolute(admin) and target == f"gitdir: {admin}" and
                             admin.startswith(plan.manifest["git"]["common"] + "/worktrees/"), "git")
                if label == "admin":
                    # A linked worktree registration also stores ref names,
                    # reflogs and staged paths that need not be in its HEAD.
                    _require(path.split("/")[0].lower() not in ("objects", "modules"), "git")
                    if path == "index":
                        self.index(data, plan.manifest["git"].get("object_format") or "sha1")
                    else:
                        self.admin(path, data.decode("utf-8", "surrogateescape"))
                elif data.startswith(b"DIRC"):
                    raise Hold("git")
                if record:
                    _require(size <= _RECORD_LIMIT, "limit")
                    if stream or leaf.endswith((".json", ".jsonl")):
                        self.check(data.decode(), "records", structured=not command)
                        if stream or leaf.endswith(".jsonl"):
                            for line in data.splitlines():
                                self.tick()
                                self.strings(decode(line), "records", fields=not command)
                        else:
                            self.strings(decode(data), "records", fields=not command)
                    else:
                        self.check(data.decode(), "records", prose=not (command or launch))
                self.container(path, data)
        _require(required is None or resolved)

    def payload(self, plan: Plan, payload: int, job: dict, bundle_sha256: str | None,
                fallback: Callable[[], int] | None = None) -> str | None:
        if plan.stores:
            try:
                folder = rfs.open_dir("files", dir_fd=payload)
            except FileNotFoundError:
                raise Hold("integrity") from None
            try:
                self.stored(plan, folder, job)
            finally:
                os.close(folder)
        else:
            self.stored(plan, payload, job)
        digest = None
        if plan.bundle:
            try:
                self.tick(plan.bundle_bytes)
                try:
                    data = _payload(payload, plan.bundle, plan.bundle_bytes, bundle_sha256)
                except Hold as error:
                    # A copying stub may already have an intact external bundle.
                    if error.rule != "integrity" or not fallback:
                        raise
                    self.tick(plan.bundle_bytes)
                    try:
                        data = _payload(fallback(), plan.bundle, plan.bundle_bytes, bundle_sha256)
                    except Exception:
                        raise error from None
                digest = hashlib.sha256(data).hexdigest()
                _Bundle(self, plan.manifest["git"]).check(data)
            except Hold:
                raise
            except Exception:
                raise Hold("git") from None
        self.tick()
        return digest

    def index(self, data: bytes, fmt: str) -> None:
        """Read ordinary, unsplit Git indexes. Compressed paths stay here."""
        _require(fmt in ("sha1", "sha256"), "git")
        width = hashlib.new(fmt).digest_size
        magic, version, count = struct.unpack(">4sII", data[:12])
        _require(magic == b"DIRC" and version in (2, 3), "git")
        end = len(data) - width
        _require(hashlib.new(fmt, memoryview(data)[:end]).digest() == data[end:], "git")
        pos = 12
        for _ in range(count):
            self.tick()
            mode = struct.unpack_from(">I", data, pos + 24)[0]
            _require(mode != 0o160000, "repository")
            flags = struct.unpack_from(">H", data, pos + 40 + width)[0]
            start = pos + 42 + width + (2 if flags & 0x4000 else 0)
            stop = data.index(b"\0", start, end)
            _require(stop > start and min(stop - start, 4095) == flags & 4095, "git")
            path = data[start:stop].decode("utf-8", "surrogateescape")
            self.check(path, "history")
            self.git_path(path)
            pos += ((stop - pos + 8) // 8) * 8
        while pos < end:
            self.tick()
            extension, size = struct.unpack_from(">4sI", data, pos)
            _require(extension in (b"TREE", b"EOIE", b"IEOT", b"FSMN"), "git")
            pos += 8 + size
        _require(pos == end, "git")

    def git_path(self, path: str, original: str | None = None) -> None:
        path = path.replace("\\", "/")
        parts = path.split("/")
        for i, part in enumerate(parts):
            if part.lower() == ".git" or part.lower().endswith(".git"):
                nested = "/".join([original or "", *parts[:i + 1]])
                _require(original and nested in self.policy.repositories, "repository")
                # Stored object databases can include alternates, reflogs,
                # dangling objects and more packs. We cannot enumerate them.
                raise Hold("git")
        if (path.lower().endswith((".pack", ".bundle", ".idx", ".gitmodules"))
                or re.search(r"(?i)(?:^|/)[\da-f]{2}/[\da-f]{38,62}$", path)
                or re.search(r"(?i)(?:^|/)objects/(?:pack|info)(?:/|$)", path)):
            raise Hold("git")

    def member(self, name: str, size: int) -> None:
        self.members -= 1
        _require(self.members >= 0 and len(name) <= 65536, "limit")
        self.tick(size)
        self.check(name, "container")
        self.git_path(name)

    def container(self, path: str, data: bytes, depth: int = 0) -> None:
        """Recognise containers by signature as well as the recorded name."""
        _require(depth <= 6, "limit")
        name = path.lower()
        if data.startswith((b"PACK", b"# v2 git bundle", b"# v3 git bundle")):
            raise Hold("git")
        zlib_hold = self._zlib_kind(data)
        if zlib_hold:
            # A loose Git object may have been moved away from objects/xx/,
            # and any other valid zlib stream is an opaque container.
            raise Hold(zlib_hold)
        if name.endswith(_OPAQUE_SUFFIXES) or data.startswith(_OPAQUE_MAGIC):
            raise Hold("opaque")
        try:
            # A tar containing a ZIP can also end with a ZIP end marker.
            tar = name.endswith((".tar", ".tar.gz", ".tgz")) or data[257:262] == b"ustar" or _tar_header(data)
            if not tar and (name.endswith(_ZIP_SUFFIXES) or data.startswith(b"PK\x03\x04")
                            or b"PK\x05\x06" in data[-65557:]):
                _require(data.count(b"PK\x01\x02") <= self.members, "limit")
                # ZipFile can silently accept a second, concatenated ZIP or
                # ignore local entries absent from the central directory.
                _require(data.startswith((b"PK\x03\x04", b"PK\x05\x06"))
                         and data.count(b"PK\x05\x06") == 1, "opaque")
                end = data.index(b"PK\x05\x06")
                disk, first, here, count, size, directory, comment = struct.unpack_from("<4H2IH", data, end + 4)
                _require(disk == first == 0 and here == count and directory + size == end
                         and end + 22 + comment == len(data), "opaque")
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    _require(data.count(b"PK\x03\x04") == len(archive.infolist()) == count
                             and archive.start_dir == directory, "opaque")
                    # Require contiguous local records. Hold data descriptors
                    # and ZIP64 sizes whose boundaries we cannot prove here.
                    pos = 0
                    for item in sorted(archive.infolist(), key=lambda i: i.header_offset):
                        _require(item.header_offset == pos and not item.flag_bits & 8, "opaque")
                        crc, compressed, raw, name_len, extra = struct.unpack_from("<IIIHH", data, pos + 14)
                        _require((crc, compressed, raw) == (item.CRC, item.compress_size, item.file_size), "opaque")
                        pos += 30 + name_len + extra + compressed
                        self.member(item.orig_filename, item.file_size)
                        _require(item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                                 and not item.flag_bits & 1 and item.filename == item.orig_filename
                                 and not stat.S_ISLNK(item.external_attr >> 16), "opaque")
                        with archive.open(item) as stream:
                            payload = stream.read(item.file_size + 1)
                        _require(len(payload) == item.file_size, "opaque")
                        self.container(item.filename, payload, depth + 1)
                    _require(pos == directory, "opaque")
            elif tar:
                if data.startswith(b"\x1f\x8b"):
                    # Gzip headers may also carry names. Refuse optional fields.
                    _require(data[3] == 0, "opaque")
                    inflater = zlib.decompressobj(31)
                    data = inflater.decompress(data, min(_FILE_LIMIT, self.remaining) + 1)
                    self.tick(len(data))
                    _require(inflater.eof and not inflater.unused_data, "opaque")
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                    for item in archive:
                        self.member(item.name, item.size)
                        self.check(item.linkname, "container")
                        self.strings(item.pax_headers, "container")
                        _require(item.isdir() or item.isreg() and item.sparse is None, "opaque")
                        if item.isreg():
                            with archive.extractfile(item) as stream:
                                payload = stream.read(item.size + 1)
                            _require(len(payload) == item.size, "opaque")
                            self.container(item.name, payload, depth + 1)
                    _require(len(data) >= archive.offset + 1024 and not any(data[archive.offset:]), "opaque")
            elif data.startswith((b"\x1f\x8b", b"PK\x05\x06", b"PK\x07\x08")) or name.endswith((".gz", ".gzip")):
                raise Hold("opaque")
        except Hold:
            raise
        except Exception:
            raise Hold("opaque") from None


    def _is_plain_text(self, data: bytes) -> bool:
        decoder = codecs.getincrementaldecoder("utf-8")()
        view = memoryview(data)
        for pos in range(0, len(view), 65536):
            self.tick()
            chunk = view[pos:pos + 65536]
            try:
                text = decoder.decode(chunk, final=pos + 65536 >= len(view))
            except UnicodeDecodeError:
                return False
            if _NON_TEXT_CHARS.search(text):
                return False
        return True

    def _zlib_kind(self, data: bytes) -> str | None:
        if not (len(data) >= 8 and data[0] & 15 == 8 and data[0] >> 4 <= 7
                and int.from_bytes(data[:2], "big") % 31 == 0):
            return None
        if data[1] & 32:
            # Preset-dictionary (FDICT=1) zlib streams cannot be inflated
            # without their dictionary, so hold as opaque unless the entire
            # file is plain UTF-8 text without control bytes (e.g. hex SHAs
            # starting with "80...").
            return None if self._is_plain_text(data) else "opaque"
        # Raw-inflate past the 2-byte zlib header so a flipped or missing
        # trailing Adler-32 checksum cannot hide a loose Git object or payload.
        inflater = zlib.decompressobj(-15)
        head = bytearray()
        produced = 0
        view = memoryview(data)[2:]
        for pos in range(0, len(view), 65536):
            self.tick()
            chunk: bytes | memoryview = view[pos:pos + 65536]
            while chunk and not inflater.eof:
                snap = inflater.copy()
                try:
                    out = inflater.decompress(chunk, 65536 - produced)
                except zlib.error:
                    produced, eof = _recover_before_error(snap, chunk, head, produced)
                    if _is_git_prefix(head):
                        return "git"
                    return "opaque" if eof or produced >= 8 else None
                if out:
                    if len(head) < 64:
                        head.extend(out[:64 - len(head)])
                    produced += len(out)
                    if _is_git_prefix(head):
                        return "git"
                    if produced >= 65536:
                        return "opaque"
                chunk = inflater.unconsumed_tail
            if inflater.eof:
                return "git" if _is_git_prefix(head) else "opaque"
        if _is_git_prefix(head):
            return "git"
        return "opaque" if produced >= 8 else None


_ZIP_SUFFIXES = (".zip", ".jar", ".whl", ".egg", ".apk", ".war", ".xlsx", ".docx", ".pptx", ".npz", ".epub")
_OPAQUE_SUFFIXES = (".7z", ".rar", ".xz", ".bz", ".bz2", ".zst", ".zstd", ".lz", ".lzma", ".lz4", ".z",
                    ".txz", ".tbz", ".tbz2", ".tzst", ".cpio", ".ar", ".a", ".deb", ".rpm", ".iso", ".dmg",
                    ".cab", ".xar", ".pax", ".wim", ".vhd", ".vhdx", ".squashfs")
_OPAQUE_MAGIC = (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07", b"BZh", b"\xfd7zXZ\0", b"\x28\xb5\x2f\xfd",
                 b"\x04\x22\x4d\x18", b"\x1f\x9d", b"!<arch>\n", b"070701", b"070702", b"070707",
                 b"MSCF", b"xar!", b"\xed\xab\xee\xdb", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")


_LOOSE_GIT_HEADER = re.compile(rb"(?:blob|tree|commit|tag) [0-9]+\0")
_NON_TEXT_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _is_git_prefix(head: bytes | bytearray) -> bool:
    return bool(
        _LOOSE_GIT_HEADER.match(head)
        or head.startswith((b"PACK", b"# v2 git bundle", b"# v3 git bundle"))
    )


def _recover_before_error(
    snap: Any, chunk: bytes | memoryview, head: bytearray, produced: int,
) -> tuple[int, bool]:
    # Replay a failing chunk with shrinking slices so we recover every byte
    # decoded before the exact failing byte without O(len(chunk)) Python calls.
    pos = 0
    for step in (1024, 64, 1):
        while pos < len(chunk) and not snap.eof and produced < 65536:
            piece = chunk[pos:pos + step]
            saved = snap.copy()
            saved_head = len(head)
            saved_prod = produced
            try:
                cur: bytes | memoryview = piece
                while cur and not snap.eof and produced < 65536:
                    out = snap.decompress(cur, 65536 - produced)
                    if out:
                        if len(head) < 64:
                            head.extend(out[:64 - len(head)])
                        produced += len(out)
                        if _is_git_prefix(head):
                            return produced, True
                    cur = snap.unconsumed_tail
                pos += len(piece)
            except zlib.error:
                snap = saved
                del head[saved_head:]
                produced = saved_prod
                break
    return produced, snap.eof


def _tar_header(data: bytes) -> bool:
    # Old tar headers have no magic.
    if len(data) < 512:
        return False
    # A corrupt checksum can itself be nonnumeric. Look for the padded
    # mode, uid, gid, size and mtime fields independently of the checksum.
    plausible = all(data[start:end].strip(b"\0 ").isdigit() and data[end - 1] in (0, 32)
                    for start, end in ((100, 108), (108, 116), (116, 124), (124, 136), (136, 148)))
    if not plausible and not data[148:156].strip(b"\0 ").isdigit():
        return False
    try:
        tarfile.TarInfo.frombuf(data[:512], "utf-8", "surrogateescape")
    except tarfile.HeaderError:
        _require(not plausible, "opaque")
        return False
    return True


# Git's index-pack and unpack-objects both write to disk. Read the pack in
# place instead, including unreferenced objects. Only missing bases and trees
# come from Git, via a read-only local cat-file with bounded binary replies.
_Object = tuple[bytes, bytes]
_TYPES = {1: b"commit", 2: b"tree", 3: b"blob", 4: b"tag"}


def _number(stream: io.BytesIO, *, offset: bool = False) -> int:
    value = 0
    for shift in range(0, 63, 7):
        byte = stream.read(1)[0]
        if offset:
            value = (value << 7) | (byte & 127)
        else:
            value |= (byte & 127) << shift
        if byte < 128:
            return value
        if offset:
            value += 1
    raise Hold("git")


def _delta(scan: _Scan, base: bytes, delta: bytes) -> bytes:
    stream = io.BytesIO(delta)
    _require(_number(stream) == len(base), "git")
    size = _number(stream)
    scan.tick(size)
    result = bytearray()
    while stream.tell() < len(delta):
        scan.tick()
        op = stream.read(1)[0]
        if op & 128:
            start = sum(stream.read(1)[0] << (8 * i) for i in range(4) if op & (1 << i))
            count = sum(stream.read(1)[0] << (8 * i) for i in range(3) if op & (16 << i)) or 65536
            _require(start + count <= len(base) and len(result) + count <= size, "git")
            result.extend(base[start:start + count])
        else:
            _require(op and stream.tell() + op <= len(delta) and len(result) + op <= size, "git")
            result.extend(stream.read(op))
    _require(len(result) == size, "git")
    return bytes(result)


class _Bundle:
    def __init__(self, scan: _Scan, git: dict):
        self.scan = scan
        self.git = git
        self.fmt = git.get("object_format") or "sha1"
        _require(self.fmt in ("sha1", "sha256"), "git")
        self.width = hashlib.new(self.fmt).digest_size
        self.objects: dict[bytes, _Object] = {}
        self.bases: set[bytes] = set()
        self.process: subprocess.Popen | None = None

    def oid(self, text: bytes) -> bytes:
        _require(len(text) == self.width * 2 and re.fullmatch(rb"[0-9a-f]+", text), "git")
        return bytes.fromhex(text.decode("ascii"))

    def digest(self, kind: bytes, data: bytes) -> bytes:
        digest = hashlib.new(self.fmt, kind + b" " + str(len(data)).encode() + b"\0")
        digest.update(data)
        return digest.digest()

    def lookup(self, oid: bytes) -> _Object:
        if oid in self.objects:
            return self.objects[oid]
        # One request at a time, no asynchronous output or unbounded capture.
        proc = self.process
        assert proc is not None and proc.stdin is not None and proc.stdout is not None
        self.scan.tick()
        proc.stdin.write(oid.hex().encode() + b"\n")
        proc.stdin.flush()

        def read(count: int) -> bytes:
            timeout = self.scan.deadline - time.monotonic()
            _require(timeout > 0 and select.select([proc.stdout], [], [], timeout)[0], "limit")
            chunk = os.read(proc.stdout.fileno(), count)
            _require(chunk, "git")
            return chunk

        header = bytearray()
        while not header.endswith(b"\n"):
            _require(len(header) < 100, "git")
            header.extend(read(1))
        found, kind, length = bytes(header).split()
        _require(found == oid.hex().encode() and kind in _TYPES.values(), "git")
        size = int(length)
        self.scan.tick(size)
        body = bytearray()
        while len(body) <= size:
            body.extend(read(min(65536, size + 1 - len(body))))
        _require(body.pop() == 10 and self.digest(kind, body) == oid, "git")
        self.objects[oid] = kind, bytes(body)
        return self.objects[oid]

    def pack(self, data: bytes) -> set[bytes]:
        _require(hashlib.new(self.fmt, memoryview(data)[:-self.width]).digest() == data[-self.width:], "git")
        stream = io.BytesIO(data)
        signature, version, count = struct.unpack(">4sII", stream.read(12))
        _require(signature == b"PACK" and version in (2, 3) and 0 < count <= 100_000, "git")
        offsets: dict[int, bytes] = {}
        carried: set[bytes] = set()
        for _ in range(count):
            start = stream.tell()
            first = stream.read(1)[0]
            code = (first >> 4) & 7
            size = (first & 15) + ((_number(stream) << 4) if first & 128 else 0)
            self.scan.tick(size)
            if code == 6:
                base = offsets[start - _number(stream, offset=True)]
            elif code == 7:
                base = stream.read(self.width)
                _require(len(base) == self.width, "git")
            inflater = zlib.decompressobj()
            body = bytearray()
            while not inflater.eof:
                self.scan.tick()
                block = stream.read(65536)
                _require(block, "git")
                body.extend(inflater.decompress(block, size + 1 - len(body)))
                _require(len(body) <= size, "git")
            stream.seek(-len(inflater.unused_data), os.SEEK_CUR)
            _require(len(body) == size, "git")
            if code in (6, 7):
                kind, original = self.lookup(base)
                content = _delta(self.scan, original, bytes(body))
            else:
                kind, content = _TYPES[code], bytes(body)
            oid = self.digest(kind, content)
            self.objects[oid] = kind, content
            carried.add(oid)
            offsets[start] = oid
        _require(stream.tell() == len(data) - self.width, "git")
        return carried

    def tree(self, data: bytes, prefix: str = "", depth: int = 0) -> None:
        _require(depth <= 100, "limit")
        pos = 0
        while pos < len(data):
            self.scan.tick()
            end = data.index(b"\0", pos)
            mode, name = data[pos:end].split(b" ", 1)
            pos = end + 1 + self.width
            _require(pos <= len(data) and name and b"/" not in name and len(name) <= 4096, "git")
            path = prefix + name.decode("utf-8", "surrogateescape")
            self.scan.check(path, "history")
            self.scan.git_path(path)
            _require(mode != b"160000", "repository")  # gitlink without a proven repository
            kind, body = self.lookup(data[pos - self.width:pos])
            if mode in (b"40000", b"040000"):
                _require(kind == b"tree", "git")
                self.tree(body, path + "/", depth + 1)
            else:
                _require(kind == b"blob" and mode in (b"100644", b"100755", b"120000"), "git")
                if mode == b"120000":
                    self.scan.check(body.decode("utf-8", "surrogateescape"), "history")
                self.scan.container(path, body)

    def inspect(self, carried: set[bytes]) -> None:
        # Walking just the advertised tips misses direct tree refs, annotated
        # tags, old versions, and unrelated objects shipped in the same pack.
        for oid in carried:
            self.scan.tick()
            kind, data = self.objects[oid]
            if kind == b"tree":
                self.tree(data)
            elif kind == b"blob":
                self.scan.container("", data)
            else:
                headers, sep, message = data.partition(b"\n\n")
                _require(sep and len(headers) <= 1 << 20 and b"\0" not in data, "git")
                self.scan.check(data.decode("utf-8"), "history", structured=True)
                self.scan.check(headers.decode("utf-8"), "history")
                self.scan.message(message.decode("utf-8"))
                lines = headers.split(b"\n")
                field, text = lines[0].split(b" ", 1)
                target = self.oid(text)
                actual, body = self.lookup(target)
                if kind == b"commit":
                    _require(field == b"tree" and actual == b"tree", "git")
                    for line in lines[1:]:
                        if line.startswith(b"parent "):
                            parent = self.oid(line[7:])
                            _require(parent in carried or parent in self.bases, "git")
                            _require(self.lookup(parent)[0] == b"commit", "git")
                else:
                    _require(field == b"object" and lines[1] == b"type " + actual, "git")
                    _require(target in carried or actual == b"tree", "git")
                if actual == b"tree" and target not in carried:
                    self.tree(body)

    def check(self, data: bytes) -> None:
        header, sep, pack = data.partition(b"\n\n")
        _require(sep and len(header) <= 1 << 20, "git")
        if self.scan.policy.operators.search(header.decode("utf-8", "surrogateescape"), deadline=self.scan.deadline):
            raise Hold("history")
        signature, *lines = header.split(b"\n")
        for line in lines:
            text = line.decode("utf-8", "surrogateescape")
            if text.startswith("-"):
                oid, _, subject = text.partition(" ")
                self.scan.check(oid, "history")
                self.scan.message(subject)
            else:
                self.scan.check(text, "history")
        _require(signature in (b"# v2 git bundle", b"# v3 git bundle"), "git")
        heads = {}
        for line in lines:
            if line.startswith(b"@"):
                _require(signature == b"# v3 git bundle" and line == b"@object-format=" + self.fmt.encode(), "git")
            elif line.startswith(b"-"):
                self.bases.add(self.oid(line[1:].split(b" ", 1)[0]))
            else:
                text, ref = line.split(b" ", 1)
                name = ref.decode("utf-8", "surrogateescape")
                _require(name and name not in heads, "git")
                heads[name] = self.oid(text)
        _require(heads and all(heads[k].hex() == v for k, v in self.git["bundle_heads"].items()), "git")
        common = self.git["common"]
        _require(stat.S_ISDIR(os.lstat(common).st_mode), "git")
        env = dict(PATH=os.defpath, LC_ALL="C", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1",
                   GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
        with subprocess.Popen(["git", "--git-dir=" + common, "cat-file", "--batch"], env=env, cwd=common,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            self.process = proc
            try:
                for base in self.bases:
                    _require(self.lookup(base)[0] == b"commit", "git")
                carried = self.pack(pack)
                _require(all(oid in carried for oid in heads.values()), "git")
                self.inspect(carried)
                proc.stdin.close()
                _require(proc.wait(timeout=max(0, self.scan.deadline - time.monotonic())) == 0, "git")
            finally:
                if proc.poll() is None:
                    proc.kill()


def check(policy: Policy, plan: Plan, archive: int, payload: int,
          bundle_sha256: str | None, fallback: Callable[[], int] | None = None) -> tuple[str | None, str, bool]:
    """Return the digests of the inspected bundle and job rows, and whether only
    the exception for random words cleared the archive. Or hold."""
    try:
        scan = _Scan(policy)
        scan.manifest(plan)
        raw = _read(archive, "rows.json", _RECORD_LIMIT)
        rows = decode(raw)
        _require(rows["schema"] == rarch.SCHEMA and rows["job_id"] == plan.job_id)
        jobs = rows["rows"]["jobs"]
        _require(isinstance(jobs, list) and len(jobs) == 1 and jobs[0]["job_id"] == plan.job_id)
        scan.strings(rows, "records")
        try:
            digest = scan.payload(plan, payload, jobs[0], bundle_sha256, fallback)
        except Hold as error:
            if payload == archive or error.rule != "integrity":
                raise
            # Removal may have been marked before the first unlink. Repair a
            # damaged external copy only from a complete, independently screened
            # internal copy, within the same budget and without a bundle fallback.
            digest = scan.payload(plan, archive, jobs[0], bundle_sha256)
        return digest, hashlib.sha256(raw).hexdigest(), scan.spared
    except Hold:
        raise
    except Exception:
        raise Hold("unreadable") from None
