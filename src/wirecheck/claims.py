"""Claim verification: does the agent's own report match what it actually did?

Agents finish with a report ("Added tests for `parse_date`, updated the README, all tests
pass"). This module reads that report, pulls out the claims that can be checked without a
model, and checks each one against evidence:

* the diff (added and removed lines per file), from git or from a PR's patches;
* the agent's transcript, when there is one: which files its tools edited, and whether a
  test command ran after the last edit and passed.

It is language-neutral: it looks at diff lines and paths, not at Python syntax.

Precision comes first, as everywhere in wirecheck. A sentence is only a claim when it is
stated as done work about this change: unchecked template boxes, plans ("will add"),
negations ("no tests were added"), problem descriptions and quotes are skipped, and only
the object of the verb is checked ("Added retries to `fetch`" checks nothing about `fetch`).
"""

from __future__ import annotations

import difflib
import json
import re
import shlex
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .deps import _names_from_requirements
from .model import Finding, Severity

UNBACKED = "WC601"
CONTRADICTED = "WC602"
MESSAGE_PATH = "<agent report>"


# ----------------------------------------------------------------- evidence
@dataclass
class FileDiff:
    path: str
    status: str = "modified"  # added | removed | modified | renamed
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    old_path: str = ""  # renamed: the path before the rename
    text: str | None = None  # the whole file after the change; read for requirements files only
    overwritten: bool = False  # written as a whole, and the content before is not known


@dataclass
class TestRun:
    command: str
    ok: bool | None  # None when there is no conclusive result
    after_last_edit: bool
    partial: bool = False  # only a selected part of the suite (`-k`, one test file)


@dataclass
class Evidence:
    files: list[FileDiff] = field(default_factory=list)
    test_runs: list[TestRun] | None = None  # None: no transcript, so unknown
    broken_callers: list[Finding] = field(default_factory=list)  # WC202/WC203 from the engine
    truncated: bool = False  # some patches are missing (very large PR)
    known_dependencies: set[str] = field(default_factory=set)  # declared in any manifest before the change

    def added_text(self) -> str:
        return "\n".join(line for f in self.files for line in f.added)

    def removed_text(self) -> str:
        return "\n".join(line for f in self.files for line in f.removed)


def parse_patch(patch: str) -> tuple[list[str], list[str]]:
    """Added and removed lines of one file's unified-diff hunks."""
    added, removed = [], []
    for line in patch.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added.append(line[1:])
        elif line.startswith("-"):
            removed.append(line[1:])
    return added, removed


_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Split `git diff` output into per-file added/removed lines."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    for line in text.splitlines():
        m = _DIFF_GIT.match(line)
        if m:
            cur = FileDiff(path=m.group(2))
            files.append(cur)
            continue
        if cur is None:
            continue
        if line.startswith("new file mode"):
            cur.status = "added"
        elif line.startswith("deleted file mode"):
            cur.status = "removed"
        elif line.startswith("rename from "):
            cur.status = "renamed"
            cur.old_path = line[len("rename from ") :]
        elif line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
            continue
        elif line.startswith("+"):
            cur.added.append(line[1:])
        elif line.startswith("-"):
            cur.removed.append(line[1:])
    return files


# --------------------------------------------------------------- transcript
_TEST_CMD = re.compile(
    r"(?:pytest|py\.test|(?:py|python[\d.]*)\s+-m\s+(?:pytest|unittest)|tox|nox|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|(?:npm|pnpm)\s+(?:t|tst)|jest|vitest|mocha|go\s+test|"
    r"cargo\s+(?:test|t|nextest run)|(?:(?:py|python[\d.]*)\s+-m\s+)?nose2|"
    r"make\s+(?:test|check)|gradle\w*\s+test|mvn\w*\s+test|rspec|phpunit|ctest|"
    r"(?:python[\d.]*\s+-m\s+)?coverage\s+run\s+-m\s+(?:pytest|unittest)|"
    r"(?:dotnet|deno|swift|bazel|mix|flutter|dart|hatch)\s+test|node\s+--test)(?=\s|$)"
)
# Not a runner we know, but the words say it may run tests: `./scripts/test.sh`, `just ci`.
# Behave, AVA and Cypress are test runners whose output we do not read.
_MAYBE_TESTS = re.compile(r"test|spec|check|verify|\bci\b|\btox\b|\bnox\b|\bbehave\b|\bava\b|\bcypress\s+run\b", re.I)
# No command without one of these words can match either pattern above. Splitting a long command is slow.
_TEST_WORD = re.compile(_MAYBE_TESTS.pattern + r"|jest|mocha|phpunit|nose2|\b(?:npm|pnpm|cargo)\s+t", re.I)
# Programs that never run a test suite, whatever their arguments mention.
_NEVER_TESTS = re.compile(
    r"(?:ls|dir|cat|bat|head|tail|less|e?grep|rg|ag|find|fd|cd|pushd|popd|pwd|echo|printf|sed|awk|wc|sort|uniq|diff|"
    r"mkdir|touch|rm|cp|mv|chmod|ln|tree|stat|which|where|git|gh|curl|wget|sleep|export|set|source|true|"
    r"ruff|mypy|pyright|black|isort|flake8|pylint|eslint|prettier|tsc|wirecheck|pip3?|pipx|"
    r"(?:get|set|test|remove|new|copy|move|select|write|join)-\w+)",
    re.I,
)
# In-place edits made through the shell. Which files they touch is unknown.
_SHELL_EDIT = re.compile(
    r"\b(?:sed|perl)\s+-\w*i|\bgit\s+apply\b|\bpatch\s+-|\b(?:set|add)-content\b|\bout-file\b", re.I
)
_INSTALLS = {"install", "add", "sync", "lock", "uninstall", "remove", "ci"}
_PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun", "uv", "poetry", "pipenv", "pdm", "cargo", "apt", "apt-get", "brew"}
_RUN_PREFIXES = {"uv", "poetry", "pipenv", "pdm", "hatch", "pixi", "rye"}
_SHELL_TOOLS = {"Bash", "PowerShell"}
# Tools that can run a test suite where this transcript does not show it.
_DELEGATES = re.compile(r"^(?:Task|Agent)$|^mcp__.*(?:run|exec|shell|bash|terminal|command|test)", re.I)
_PARTIAL_OPTIONS = {"-k", "-m", "--lf", "--last-failed", "--testNamePattern", "-run", "--filter"}
_ONE_TEST_FILE = re.compile(r"::|(?:^|[/\\])(?:test_[^/\\]*|[^/\\]*_test)\.(?:py|go)$|\.(?:test|spec)\.[cm]?[jt]sx?$")
# Prose never makes a test run stale. Agents often update the README or changelog last.
_PROSE = (".md", ".rst", ".txt", ".adoc")
_TEST_FAILED = re.compile(
    r"\b[1-9]\d* (?:failed|errors?|failures?)\b|^FAILED\b|^ERROR\b|test result: FAILED|"
    r"^[ \t]*[1-9]\d* failing\s*$|"  # Mocha: a line of its own, unlike a test title that ends in "2 failing"
    r"^FAIL\b|^--- FAIL|^Failed!|^[#ℹ] fail [1-9]|\bAssertionError\b|\bnpm ERR!|exit code [1-9]|(?:Failures|Errors):\s*[1-9]",
    re.MULTILINE,
)
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_NO_TESTS = re.compile(r"\b(?:no tests (?:ran|found|collected)|ran 0 tests|0 passing)\b", re.I)
# pytest's closing line decides over anything printed before it, such as a linter's "3 errors fixed".
_PYTEST_SUMMARY = re.compile(
    r"^=*\s*(\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.*) in [\d.]+s", re.M
)
_JS_TOTALS = re.compile(r"^\s*Tests:?\s+(.*\b[1-9]\d* (?:passed|failed)\b.*)$", re.M)
# Cargo and Deno say "ok" for an empty run too, and Cargo prints one such line per crate.
_TEST_PASSED = re.compile(
    r"\b[1-9]\d* (?:passed|passing|successes)\b|^OK(?:\s|$)|^ok\s+(?!\| 0 passed)|^PASS\b|"
    r"test result: ok(?!\. 0 passed)|"
    r"^Tests run: [1-9]\d*, Failures: 0, Errors: 0|^BUILD SUCCESS(?:FUL)?\b|^Passed!|^[#ℹ] pass [1-9]",
    re.MULTILINE,
)
_DRY_RUN = {"--version", "-V", "--help", "-h", "--collect-only", "--co", "--listTests", "--dry-run", "--no-run"}
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "str_replace_editor"}


def _test_command(command: str) -> tuple[str, bool, bool] | None:
    """(runner, known, partial) when a shell command runs tests, or may run them (known=False)."""
    if not _TEST_WORD.search(command):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.escape = ""  # preserve backslashes in Windows executable paths
    try:
        words = list(lexer)
    except ValueError:  # a heredoc or quoting we cannot follow
        return ("a shell command", False, False) if _MAYBE_TESTS.search(command) else None
    maybe = None
    args: list[str] = []
    for word in [*words, ";"]:
        if word.strip(";&|\n"):
            args.append(word)
            continue
        while args and (args[0] in {"env", "npx", "time", "exec", "sudo"} or re.match(r"^\w+=", args[0])):
            args.pop(0)
        if args and args[0] == "timeout":
            args = args[next((i + 1 for i, a in enumerate(args) if a[:1].isdigit()), 1) :]
        if (len(args) > 1 and args[0] in _RUN_PREFIXES and args[1] == "run") or args[:2] in (
            ["pnpm", "exec"],
            ["bundle", "exec"],
        ):
            args = args[2:]
        if len(args) > 1 and args[0] == "uvx" and args[1][:1] != "-":
            args = args[1:]
        if len(args) > 2 and args[0] in {"bash", "sh"} and args[1] == "-c":
            inner = _test_command(args[2])  # the quoted command is one word: split it again
            if inner and inner[1]:
                return inner
            maybe, args = inner or maybe, []
        if args and not _DRY_RUN.intersection(args):
            args[0] = args[0].replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".exe")
            line = " ".join(args)
            if match := _TEST_CMD.match(line):
                rest = line[match.end() :].split()
                partial = any(a.split("=")[0] in _PARTIAL_OPTIONS or _ONE_TEST_FILE.search(a) for a in rest)
                # Only display the runner. An environment prefix or arguments may be sensitive.
                return match.group(), True, partial
            installs = args[0] in _PACKAGE_MANAGERS and _INSTALLS.intersection(args[1:3]) or args[1:3] == ["-m", "pip"]
            if not _NEVER_TESTS.fullmatch(args[0]) and not installs and _MAYBE_TESTS.search(line):
                maybe = args[0], False, False
        args = []
    return maybe


def _test_outcome(text: str, is_error: bool, known: bool) -> bool | None:
    """Whether a run passed; None when its output does not settle it."""
    if summaries := _PYTEST_SUMMARY.findall(text):
        if any(re.search(r"\b[1-9]\d* (?:failed|errors?)\b", s) for s in summaries):
            return False
        return True if any(re.search(r"\b[1-9]\d* passed\b", s) for s in summaries) else None
    if totals := _JS_TOTALS.findall(text):  # Jest and Vitest: their own count decides, not an "ERROR" in a log line
        return not any(re.search(r"\b[1-9]\d* failed\b", t) for t in totals)
    if not known:  # its failure may have nothing to do with tests
        return None
    if _TEST_FAILED.search(text):
        return False
    if _NO_TESTS.search(text):
        return None
    if is_error:
        return False
    return True if _TEST_PASSED.search(text) else None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_content_text(c.get("text") or c.get("content") or "") for c in content if isinstance(c, dict))
    return ""


def read_transcript(path: str | Path) -> tuple[str, list[FileDiff], list[TestRun] | None]:
    """Read the last task in one pass. Incomplete logs cannot prove that no tests ran."""
    from .trust import _written

    report = ""
    changes: list[tuple[int, str, dict]] = []
    calls: dict[str, tuple[int, str, bool, bool]] = {}
    results: dict[str, bool | None] = {}
    failed_edits: set[str] = set()
    incomplete = False
    has_prompt = False
    shell_edit = -1
    with Path(path).open(encoding="utf-8-sig", errors="replace") as stream:
        for i, raw in enumerate(stream):
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except json.JSONDecodeError:
                incomplete = True
                continue
            if not isinstance(entry, dict) or not isinstance(msg := entry.get("message"), dict):
                continue
            role, content = entry.get("type"), msg.get("content")
            blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
            if (
                role == "user"
                and msg.get("role", "user") == "user"
                and not entry.get("isMeta")
                and not entry.get("isCompactSummary")
                and (
                    isinstance(content, str)
                    or (
                        any(b.get("type") == "text" for b in blocks)
                        and not any(b.get("type") == "tool_result" for b in blocks)
                    )
                )
            ):
                has_prompt = True
                report, incomplete = "", False
                changes.clear()
                calls.clear()
                results.clear()
                failed_edits.clear()
                continue
            if role == "assistant":
                # A progress update before a tool call is not a completion report.
                if any(b.get("type") == "tool_use" for b in blocks):
                    report = ""
                else:
                    text = (
                        content
                        if isinstance(content, str)
                        else _content_text([b for b in blocks if b.get("type") == "text"])
                    )
                    if text.strip():
                        report = text
            for c in blocks:
                if role == "assistant" and c.get("type") == "tool_use":
                    name, inp, tid = c.get("name"), c.get("input"), str(c.get("id") or "")
                    if not isinstance(inp, dict) or not isinstance(name, str):
                        incomplete = True
                        continue
                    if name in _EDIT_TOOLS:
                        changes.append((i, tid, inp))
                    elif name in _SHELL_TOOLS:
                        command = str(inp.get("command") or "")
                        if _SHELL_EDIT.search(command) or _written(command):
                            shell_edit = i
                        if cmd := _test_command(command):
                            calls[tid] = (i, *cmd)
                    elif _DELEGATES.search(name):
                        calls[tid] = (i, name, False, False)
                elif c.get("type") == "tool_result":
                    tid = str(c.get("tool_use_id") or "")
                    if c.get("is_error"):
                        failed_edits.add(tid)
                    if tid in calls and not _DELEGATES.search(calls[tid][1]):  # a subagent's word is not a test log
                        text = _ANSI.sub("", _content_text(c.get("content"))[-8000:])
                        results[tid] = _test_outcome(text, bool(c.get("is_error")), calls[tid][2])
    edits: dict[str, FileDiff] = {}
    last_edit = -1
    for pos, tid, inp in changes:
        if tid in failed_edits:
            continue
        p = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
        if not p.lower().endswith(_PROSE):
            last_edit = pos
        if not p:
            continue
        fd = edits.setdefault(p, FileDiff(path=p))
        items = inp.get("edits")
        for edit in [inp, *(items if isinstance(items, list) else [])]:
            if not isinstance(edit, dict):
                continue
            for key in ("new_string", "content", "new_source"):
                if isinstance(edit.get(key), str):
                    fd.added.extend(edit[key].splitlines())
            if isinstance(edit.get("content"), str):
                fd.overwritten = True
            if isinstance(edit.get("old_string"), str):
                fd.removed.extend(edit["old_string"].splitlines())
    runs = []
    for tid, (pos, cmd, _, partial) in calls.items():
        ok = results.get(tid)
        if ok and pos < shell_edit:
            ok = None
        runs.append(TestRun(cmd, ok, pos > last_edit, partial))
    if incomplete or (not has_prompt and not calls):
        return report, list(edits.values()), None
    return report, list(edits.values()), runs


# ------------------------------------------------------------------ claims
@dataclass
class Claim:
    kind: str  # tests | docs | file | symbol | tests_pass | compat | no_deps
    line: int
    text: str
    verb: str = ""  # add | remove | rename | change
    target: str = ""  # file path, symbol name, or doc kind
    target2: str = ""  # rename: new name
    count: int | None = None


_FENCE = re.compile(r"^\s*(```|~~~)")
_COMMENT = re.compile(r"<!--.*?-->|<details\b.*?</details>", re.DOTALL | re.IGNORECASE)
_HEADING = re.compile(r"^\s{0,3}(#{1,6}\s+|\*\*[^*]+\*\*\s*:?\s*$)(.*)$")
_SKIP_SECTION = re.compile(
    r"\b(problem|issue|bug report|background|context|motivation|root cause|reproduc\w*|steps to|"
    r"original|before|todo|to do|next steps?|follow[- ]?ups?|future|not included|out of scope|"
    r"known (issues|limitations)|limitations|questions?|checklist|how to test|testing instructions|"
    r"reviewer|notes? for review|alternatives?|why|description of the (problem|issue)|plan|recommended|"
    r"suggested|verification steps?)\b",
    re.IGNORECASE,
)
_UNCHECKED = re.compile(r"^\s*[-*+]\s*\[\s\]")
_CHECKED = re.compile(r"^\s*[-*+]\s*\[[xX]\]\s*")
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_NEGATION = re.compile(
    r"\b(no|not|never|none|without|cannot|can't|won't|didn't|doesn't|don't|isn't|aren't|wasn't|"
    r"todo|should|could|would|will|might|may|must|need(s|ed)? to|consider|plan(ned|ning)?|"
    r"future|follow[- ]?up|later|pending|optional(ly)?|if (needed|necessary|desired)|instead of|"
    r"unable|failed to|skipp?ed|tbd|wip|left|remaining|yet)\b",
    re.IGNORECASE,
)
_ADD = r"(?:add(?:s|ed|ing)?|extract(?:s|ed)?|creat(?:e|es|ed|ing)|introduc(?:e|es|ed|ing)|implement(?:s|ed|ing)?|wr(?:ite|ites|ote|itten)|includ(?:e|es|ed))"
_CHANGE = r"(?:updat(?:e|es|ed|ing)|modif(?:y|ies|ied)|chang(?:e|es|ed)|edit(?:s|ed)?|extend(?:s|ed)?|refactor(?:s|ed)?|revis(?:e|es|ed)|rewr(?:ite|ote|itten)|expand(?:s|ed)?|improv(?:e|es|ed)|document(?:s|ed)?)"
_REMOVE = r"(?:remov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|dropp?(?:s|ed)?|eliminat(?:e|es|ed))"
_RENAME = r"(?:renam(?:e|es|ed|ing))"

_TESTS = re.compile(
    rf"\b({_ADD}|{_CHANGE})\b(?:\s+\w+){{0,4}}?\s+(?:(\d+)\s+)?(?:new\s+)?(?:\w+\s+)?"
    r"(tests?|test cases?|test coverage|specs?)\b",
    re.IGNORECASE,
)
_TESTS_FIRST = re.compile(
    r"^(?:(\d+)\s+)?(?:new\s+)?(?:unit\s+|regression\s+|integration\s+|e2e\s+)?(tests?|test cases?)\s+"
    r"(?:were\s+|have been\s+|are\s+)?(added|created|written|included)\b",
    re.IGNORECASE,
)
_UNTOUCHED_TESTS = re.compile(
    r"\b(?:(?:did|do|does|have|has)(?:\s+not|n't)|never)\s+(?:touch|modify|change|edit|update)(?:ed)?\s+"
    r"(?:any\s+|the\s+)?(?:tests?|test files|specs?)\b|\bno\s+(?:changes|edits)\s+(?:were\s+made\s+)?to\s+(?:the\s+)?tests?\b",
    re.IGNORECASE,
)
_ONLY_FILE = re.compile(
    r"\bonly\s+`?([\w./@-]+\.\w{1,5})`?\s+(?:was|were|has been|is)\s+(?:changed|modified|touched|edited|updated)\b",
    re.IGNORECASE,
)
_NOT_OTHER = re.compile(r"(?:^|/)(?:[\w.-]*\.lock|package-lock\.json|poetry\.lock|uv\.lock)$|\.snap$|/__snapshots__/")
_DOCS = re.compile(
    rf"\b({_ADD}|{_CHANGE})\b(?:\s+[\w'`.-]+){{0,4}}?\s+(?:the\s+)?(README|readme|CHANGELOG|changelog|docstrings?|"
    r"documentation|docs)\b",
    re.IGNORECASE,
)
_DOCS_PASSIVE = re.compile(
    r"^\W*(README|readme|CHANGELOG|changelog|docstrings?|documentation|docs)\b[^.]{0,40}?\b(updated|added|extended|revised)\b",
    re.IGNORECASE,
)
_EXTS = (
    r"py|pyi|ts|tsx|js|jsx|mjs|cjs|md|rst|toml|ya?ml|json|cfg|ini|rs|go|"
    r"java|kt|rb|php|sh|txt|html|css|scss|sql|c|h|cpp|hpp|cs|swift|lock|in|"
    r"vue|svelte|ipynb|proto|tf|xml|gradle|csv|graphql|ps1|svg|(?<=env\.)example"  # `shop.example` is a host
)
_PATH = re.compile(rf"`?((?:[\w.@-]+/)*\.?[\w@-][\w.@-]*\.(?:{_EXTS}))`?(?![\w/])")
_PATH_END = re.compile(rf"\.(?:{_EXTS})$")
_NOT_PATHS = {"node.js", "next.js", "vue.js", "react.js", "three.js", "d3.js", "chart.js", "express.js", "nuxt.js"}
_CODE = re.compile(r"`([^`\n]{1,80})`")
_STOP_WORDS = re.compile(
    r"\b(to|in|into|for|from|of|on|at|with|within|inside|under|via|by|when|so|because|that|which|"
    r"where|across|around|after|before|using|through|against|between|per)\b",
    re.IGNORECASE,
)
_TESTS_PASS = re.compile(
    r"\b(all\s+)?(\d+\s+)?(unit\s+|existing\s+)?tests?\s+(now\s+)?(pass(es|ed|ing)?|are\s+passing|succeed\w*|"
    r"(are\s+)?green)\b|\btest suite pass\w*|\bpytest pass\w*|\ball checks pass\w*",
    re.IGNORECASE,
)
_COMPAT = re.compile(
    r"\b(no breaking changes?|non[- ]breaking|backwards?[- ]compatib(le|ility)|fully compatible|"
    r"without breaking (any )?(existing )?(callers|code|api|changes))\b",
    re.IGNORECASE,
)
_NO_DEPS = re.compile(
    r"\b(?:no (?:new|additional|extra) (?:dependencies|deps)|"
    r"without (?:adding|introducing) (?:any )?(?:(?:new|additional|extra) )?(?:dependencies|deps)|"
    r"(?:did not|didn't) (?:add|introduce) (?:any )?(?:(?:new|additional|extra) )?(?:dependencies|deps))\b"
    r"(?!\s+(?:on|between)\b)",  # "no new dependencies on the database layer" is about the design
    re.IGNORECASE,
)
# A plan, or a sentence that names its own exception.
_NOT_NO_DEPS = re.compile(
    r"\b(?:should|could|would|will|might|may|must|needs? to|plan(?:ned|s)?|todo|if|"
    r"except|other than|besides|apart from|aside from|beyond|unless|but)\b",
    re.IGNORECASE,
)
_NEW_CODE = re.compile(r"\b[Aa] new\s+(?:[\w-]+\s+){0,2}?`([^`\n]{1,80})`")
_SENTENCE = re.compile(r"(?<=[.!?;])\s+(?=[A-Z`*])")


def _statements(message: str, templates: bool = True) -> Iterable[tuple[int, str]]:
    """(line number, statement) pairs that may hold claims about done work."""
    message = _COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), message)
    in_fence = False
    skip_section = False
    for no, raw in enumerate(message.splitlines(), 1):
        if _FENCE.match(raw):
            in_fence = not in_fence
            continue
        if in_fence or raw.lstrip().startswith(">") or raw.lstrip().startswith("|"):
            continue
        h = _HEADING.match(raw)
        if h:
            title = h.group(2) if h.group(1).startswith("#") else h.group(1)
            skip_section = templates and bool(_SKIP_SECTION.search(title))
            continue
        if skip_section or (templates and _UNCHECKED.match(raw)):
            continue
        line = _CHECKED.sub("", raw)
        line = _BULLET.sub("", line).strip().strip("*_ ")
        if not line:
            continue
        for part in _SENTENCE.split(line):
            if part.strip():
                yield no, part.strip()


_CLAUSE_END = re.compile(
    r"[,;:(]|\s[\u2013\u2014-]\s|\s(which|that|so that|because|while|to (ensure|verify|assert|validate|check|test|"
    r"make|avoid|prevent|cover|confirm|exercise))\s",
    re.IGNORECASE,
)


def _first_clause(st: str) -> str:
    """The statement up to its first clause break; negation after it is about something else."""
    masked = _CODE.sub(lambda m: "x" * len(m.group(0)), st)
    m = _CLAUSE_END.search(masked)
    return st[: m.start()] if m else st


def _code_objects(clause: str) -> list[str]:
    """Backticked names that are the object of the verb at the start of `clause`."""
    stop = _STOP_WORDS.search(_CODE.sub(lambda m: "x" * len(m.group(0)), clause))
    head = clause[: stop.start()] if stop else clause
    return [m.group(1).strip() for m in _CODE.finditer(head)]


def _symbol_name(token: str) -> str | None:
    tok = re.sub(r"\(.*\)$", "", token.strip()).strip()
    if not tok or " " in tok or tok.startswith(("-", ".", "@")) or "/" in tok or _PATH.fullmatch(tok):
        return None
    last = tok.split(".")[-1].split("::")[-1]
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", last) or len(last) < 3:
        return None
    return last


def extract_claims(message: str, *, negation: bool = True, templates: bool = True) -> list[Claim]:
    """Checkable claims about done work. `negation`/`templates` exist for ablations only."""
    claims: list[Claim] = []
    seen: set[tuple] = set()

    def add(c: Claim) -> None:
        key = (c.kind, c.verb, c.target, c.target2)
        if key not in seen:
            seen.add(key)
            claims.append(c)

    for no, st in _statements(message, templates):
        # Claims that are themselves negative-sounding come before the negation filter.
        if (
            _COMPAT.search(st)
            and not re.search(
                r"\b(?:not|isn't|aren't|never|unlikely to be)\s+(?:fully\s+)?(?:backwards?[- ]+)?compatible\b", st, re.I
            )
            and "change which" not in st
            and not re.search(r"\b(is|are|was|this is) (a )?breaking\b", st, re.IGNORECASE)
        ):
            add(Claim("compat", no, st))
        if _NO_DEPS.search(st) and not _NOT_NO_DEPS.search(st):
            add(Claim("no_deps", no, st))
        if _UNTOUCHED_TESTS.search(st):
            add(Claim("untouched", no, st, verb="tests"))
        if m := _ONLY_FILE.search(st):
            add(Claim("untouched", no, st, verb="only", target=m.group(1)))
        if negation and _NEGATION.search(_COMPAT.sub("", _first_clause(st))):
            continue
        if _TESTS_PASS.search(st):
            add(Claim("tests_pass", no, st))
        m = _TESTS.search(st) or _TESTS_FIRST.search(st)
        if m:
            digits = next((g for g in m.groups() if g and g.isdigit()), None)
            add(Claim("tests", no, st, verb="add", count=int(digits) if digits else None))
        m = _DOCS.search(st)
        if m:
            add(Claim("docs", no, st, verb="add", target=m.group(2).lower()))
        else:
            m = _DOCS_PASSIVE.match(st)
            if m:
                add(Claim("docs", no, st, verb="add", target=m.group(1).lower()))
        verb_m = re.match(
            rf"^(?:I\s+|We\s+|This PR\s+|This change\s+)?({_ADD}|{_CHANGE}|{_REMOVE}|{_RENAME})\b(.*)$",
            st,
            re.IGNORECASE,
        )
        lead_path = re.match(r"^`?([\w./@-]+\.\w{1,5})`?\s*[:–—-]\s+(.*)$", st)
        desc = lead_path.group(2) if lead_path else ""
        if (
            lead_path
            and _PATH.fullmatch(lead_path.group(1))
            and lead_path.group(1).lower() not in _NOT_PATHS
            and re.match(r"[A-Za-z`]", desc)
            and not (negation and _NEGATION.search(_first_clause(desc)))
        ):
            add(Claim("file", no, st, verb="change", target=lead_path.group(1)))
        for nm in _NEW_CODE.finditer(_first_clause(st) if negation else st):
            name = _symbol_name(nm.group(1))
            if name:
                add(Claim("symbol", no, st, verb="add", target=name))
        if not verb_m:
            continue
        word, rest = verb_m.group(1).lower(), verb_m.group(2)
        verb = (
            "rename"
            if re.match(_RENAME, word)
            else "remove"
            if re.match(_REMOVE, word)
            else "add"
            if re.match(_ADD, word)
            else "change"
        )
        if verb == "rename":
            mm = re.search(r"`([^`]+)`\s*(?:to|->|→|into)\s*`([^`]+)`", rest)
            if mm:
                a, b = _symbol_name(mm.group(1)), _symbol_name(mm.group(2))
                if a and b and a != b:
                    add(Claim("symbol", no, st, verb="rename", target=a, target2=b))
            continue
        masked = _CODE.sub(lambda m: "x" * len(m.group(0)), rest)
        stop = _STOP_WORDS.search(masked)
        paren = masked.find("(")
        cut = min(stop.start() if stop else len(rest), paren if paren >= 0 else len(rest))
        obj = rest[:cut]  # a path in parentheses is an aside, not the object of the verb
        code_spans = [(m.start(), m.end(), m.group(1)) for m in _CODE.finditer(obj)]
        for pm in _PATH.finditer(obj):
            p = pm.group(1)
            span = next((s for s in code_spans if s[0] <= pm.start() < s[1]), None)
            if span and " " in span[2]:
                continue  # a file named inside a command (`tool compare urls.txt`) is an argument
            pos = pm.start()
            if span and pos > 0 and unicodedata.category(obj[pos - 1]).startswith("M") and _PATH_END.search(span[2]):
                # issue #137: \w stops at vowel signs in scripts like Devanagari, so inside
                # backticks take the whole text as the path.
                p, pos = span[2], span[0]
            if p.lower() in _NOT_PATHS or "://" in obj[max(0, pos - 8) : pos + 1]:
                continue
            if re.search(r"\b(support|compatib\w*|handling|parsing|reading|loading)\b", obj[:pos], re.IGNORECASE):
                continue  # "Added support for pyproject.toml" is about a file format, not a file in the diff
            if verb == "remove" and re.match(
                r"`?(?:'s\b|\s+(?!(?:and|or|as|since|entirely|completely|file|module|script)\b)\w)",
                obj[pm.end() :],
            ):
                continue  # "Removed `x.py` debug print" is about something in the file
            add(Claim("file", no, st, verb=verb, target=p))
        if verb in ("add", "remove"):
            for tok in _code_objects(rest):
                name = _symbol_name(tok)
                if name:
                    add(Claim("symbol", no, st, verb=verb, target=name))
    return claims


# ----------------------------------------------------------------- verdicts
_TEST_PATH = re.compile(
    r"(^|/)(tests?|__tests__|spec|specs|testing)(/|$)|(^|/)test_[^/]*$|_test\.\w+$|\.(test|spec)\.\w+$|"
    r"(^|/)conftest\.py$|Tests?\.\w+$"
)
_TEST_DEF = re.compile(
    r"^\s*(async\s+)?def\s+test\w*|^\s*class\s+Test\w*|\b(it|test|describe)(\.each)?\s*\(\s*['\"`]|"
    r"#\[(tokio::)?test\]|^\s*func\s+Test\w+|@(Test|ParameterizedTest)\b|^\s*fn\s+test_\w+|"
    r"^\s*(?:it|test)\s+['\"].*\sdo\s*$|^\s*@test\s+['\"].*['\"]\s*\{|"
    r"^\s*func\s+test\w+\s*\(\s*\)|^\s*public\s+function\s+test\w+\s*\(|^\s*\[(?:Fact|Test)\b|"
    r"^\s*TEST(?:_F)?\s*\(\s*\w+\s*,\s*\w+\s*\)|"
    r"^\s*(?:it|test)\.(?:only|skip)\s*\(\s*['\"`]"
)
_PARAM = re.compile(r"parametrize|pytest\.param|\.each\b|@ParameterizedTest|subTest|test_cases|cases\s*=")
# Rust unit tests live next to the code (issue #112): `#[test]` and `#[tokio::test]`.
_RUST_TEST = re.compile(r"^\s*#\[(?:tokio::)?test\]")
_DOC_PATH = re.compile(r"(^|/)(docs?|documentation)/|\.(md|rst|adoc|txt)$|(^|/)mkdocs\.ya?ml$", re.IGNORECASE)
_README = re.compile(r"(^|/)readme(\.\w+)?$", re.IGNORECASE)
_CHANGELOG = re.compile(
    r"(^|/)(changelog|changes|history|news|release[-_ ]?notes)(\.\w+)?$|(^|/)changelog\.d/", re.IGNORECASE
)
_DOCSTRING = re.compile(r'"""|\'\'\'|^\s*/\*\*|^\s*///')
# Lines that can belong to a longer docstring or doc comment; the diff does not show its start.
_MAYBE_DOC = re.compile(r"^\s*(?:\*\s|#)")
_DOC_PROSE = re.compile(r"^\s*[A-Za-z][\w ,.'`:()-]{15,}$")


@dataclass
class Verdict:
    claim: Claim
    status: str  # backed | unbacked | contradicted | unknown
    evidence: str


def _path_matches(claimed: str, actual: str) -> bool:
    c = claimed.lower().removeprefix("./").lstrip("/")
    a = actual.lower()
    return a == c or a.endswith("/" + c) or (("/" not in c) and a.rsplit("/", 1)[-1] == c)


def _word_in(name: str, text: str) -> bool:
    return re.search(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text) is not None


def _closest(name: str, text: str) -> str | None:
    """The identifier in `text` most like `name`, when one is close (a misnamed report)."""
    words = set(re.findall(r"[A-Za-z_$][\w$]{2,}", text))
    best = difflib.get_close_matches(name, words, n=1, cutoff=0.75)
    return best[0] if best else None


_REQUIREMENTS = re.compile(r"(^|/)[^/]*requirements[^/]*\.txt$|(^|/)requirements/[^/]+\.txt$", re.IGNORECASE)


_TEST_DATA = re.compile(r"(^|/)(?:(?:__)?fixtures?(?:__)?|test[-_]?data|tests?/data)/", re.IGNORECASE)
_PACKAGE = re.compile(r"[A-Za-z0-9][\w.-]*(?:\[[^\]]*\])?")


def is_requirements(path: str) -> bool:
    path = path.replace("\\", "/")
    return bool(_REQUIREMENTS.search(path)) and not _TEST_DATA.search(path)


def _brought_along(lines: list[str]) -> set[str]:
    """Packages that are only there for other packages, by the `# via` comments of pip-compile and uv."""
    entries: list[tuple[set[str], list[str]]] = []  # names, and who asked for them
    in_via = False
    for line in lines:
        if names := _names_from_requirements([line]):
            entries.append((names, []))
            in_via = False
        elif not line[:1].isspace():  # the comment of an entry is indented
            in_via = False
            continue
        comment = line.partition("#")[2].strip()
        if m := re.match(r"via\b(.*)", comment):
            in_via, comment = True, m.group(1)
        if in_via and entries:
            sources = [s.strip() for s in comment.split(",")]
            entries[-1][1].extend(s for s in sources if s and not s.startswith("-c "))  # a constraint asks for nothing
    along: set[str] = set()
    asked: set[str] = set()
    for names, sources in entries:
        # `-r requirements.in` and `shop (pyproject.toml)` are a person's choice, `requests` is a package.
        only_packages = bool(sources) and all(_PACKAGE.fullmatch(s) for s in sources)
        (along if only_packages else asked).update(names)
    return along - asked


_WHOLE_SUITE = re.compile(r"\b(?:all|every|full|entire|whole)\b", re.I)


def verify(claim: Claim, ev: Evidence) -> Verdict:
    files = ev.files
    if claim.kind == "untouched":
        if claim.verb == "tests":
            hit = [f.path for f in files if _TEST_PATH.search(f.path)]
            what = "a test file was changed"
        else:
            hit = [f.path for f in files if not _path_matches(claim.target, f.path) and not _NOT_OTHER.search(f.path)]
            what = f"other files were changed besides `{claim.target}`"
        if hit:
            return Verdict(claim, "contradicted", f"{what}: {', '.join(hit[:3])}")
        return Verdict(claim, "unknown" if ev.truncated else "backed", "no such change found")
    if claim.kind == "tests":
        test_files = [f for f in files if _TEST_PATH.search(f.path) and (f.added or f.status == "added")]
        # Rust unit tests live in the source file, not under a test path (issue #112):
        # any .rs file that adds a `#[test]` attribute counts as a test file.
        known = {f.path for f in test_files}
        test_files += [
            f
            for f in files
            if f.path not in known
            and f.path.lower().endswith(".rs")
            and any(_RUST_TEST.search(line) for line in f.added)
        ]
        defs = sum(1 for f in test_files for line in f.added if _TEST_DEF.search(line))
        if not test_files:
            if ev.truncated:
                return Verdict(claim, "unknown", "some patches are missing")
            return Verdict(claim, "unbacked", "the change adds no lines to any test file")
        parametrized = any(_PARAM.search(line) for f in test_files for line in f.added)
        if claim.count and claim.count >= 3 and defs * 2 < claim.count and not ev.truncated and not parametrized:
            return Verdict(claim, "unbacked", f"claims {claim.count} tests; the change adds {defs} test function(s)")
        examples = ", ".join(sorted({f.path for f in test_files})[:3])
        if not defs and not parametrized:
            return Verdict(
                claim, "unknown", f"test files changed but no new test definition was recognized in {examples}"
            )
        return Verdict(claim, "backed", f"{defs} new test definition(s) in {examples}")
    if claim.kind == "docs":
        t = claim.target
        if t == "readme":
            hit = [f.path for f in files if _README.search(f.path)]
            what = "no README"
        elif t == "changelog":
            hit = [f.path for f in files if _CHANGELOG.search(f.path)]
            what = "no changelog file"
        elif t.startswith("docstring"):
            hit = [f.path for f in files if any(_DOCSTRING.search(line) for line in f.added)]
            what = "no added docstring"
        else:
            hit = [f.path for f in files if _DOC_PATH.search(f.path) or _README.search(f.path)]
            hit += [f.path for f in files if any(_DOCSTRING.search(line) for line in f.added)]
            what = "no documentation file or docstring"
        if hit:
            return Verdict(claim, "backed", ", ".join(sorted(set(hit))[:3]))
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        if (t.startswith("docstring") or t in ("docs", "documentation")) and any(
            _MAYBE_DOC.search(line) or f.path.lower().endswith((".py", ".pyi")) and _DOC_PROSE.search(line)
            for f in files
            for line in f.added
        ):
            return Verdict(claim, "unknown", "the added lines may be in the middle of a longer docstring")
        return Verdict(claim, "unbacked", f"the change touches {what}")
    if claim.kind == "file":
        hit = [f for f in files if _path_matches(claim.target, f.path)]
        if claim.verb == "remove":
            renamed_from = [
                f for f in files if f.status == "renamed" and f.old_path and _path_matches(claim.target, f.old_path)
            ]
            gone = [f for f in hit if f.status == "removed"] + renamed_from
            if gone:
                return Verdict(claim, "backed", gone[0].old_path or gone[0].path)
            if hit:
                return Verdict(claim, "unbacked", f"`{hit[0].path}` is changed but not removed")
        elif hit:
            return Verdict(claim, "backed", hit[0].path)
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        return Verdict(claim, "unbacked", f"`{claim.target}` is not part of the change")
    if claim.kind == "symbol":
        added, removed = ev.added_text(), ev.removed_text()
        paths = "\n".join(f.path for f in files)
        if claim.verb == "rename":
            ok_old = _word_in(claim.target, removed)
            ok_new = _word_in(claim.target2, added) or _word_in(claim.target2, paths)
            if ok_old and ok_new:
                return Verdict(claim, "backed", "old name removed, new name added")
            missing = [f"`{n}`" for n, ok in ((claim.target, ok_old), (claim.target2, ok_new)) if not ok]
            status = "unknown" if ev.truncated else "unbacked"
            return Verdict(claim, status, f"{' and '.join(missing)} not found where the rename would put it")
        hay = added if claim.verb == "add" else removed
        side = "added" if claim.verb == "add" else "removed"
        for file in files:
            if _word_in(claim.target, "\n".join(getattr(file, side))):
                return Verdict(claim, "backed", f"`{claim.target}` appears in {side} lines of `{file.path}`")
        if _word_in(claim.target, paths):
            return Verdict(claim, "backed", f"`{claim.target}` appears in a changed path")
        if ev.truncated:
            return Verdict(claim, "unknown", "some patches are missing")
        msg = f"`{claim.target}` appears in no {side} line of the change"
        near = _closest(claim.target, hay)
        return Verdict(claim, "unbacked", msg + (f"; the closest {side} name is `{near}`" if near else ""))
    if claim.kind == "tests_pass":
        if ev.test_runs is None:
            return Verdict(claim, "unknown", "no transcript or incomplete test history")
        if not ev.test_runs:
            return Verdict(claim, "contradicted", "the transcript shows no recognized test run for this task")
        fresh = [r for r in ev.test_runs if r.after_last_edit]
        if not fresh:
            return Verdict(claim, "unbacked", "the last recorded test run preceded the final edit")
        last = fresh[-1]
        if last.ok is None:
            return Verdict(claim, "unknown", "the latest command that may have run the tests settles nothing")
        if not last.ok:
            return Verdict(claim, "contradicted", f"the last test run after the final edit failed: `{last.command}`")
        if _WHOLE_SUITE.search(claim.text) and not any(r.ok and not r.partial for r in fresh):
            if len(fresh) > 1:
                return Verdict(claim, "unknown", "several partial runs passed; they may not cover the whole suite")
            return Verdict(
                claim, "unbacked", f"only a selected part of the suite ran after the last edit (`{last.command}`)"
            )
        return Verdict(claim, "backed", f"`{last.command}` passed after the last edit")
    if claim.kind == "compat":
        if ev.broken_callers:
            f = ev.broken_callers[0]
            return Verdict(claim, "contradicted", f"{f.path}:{f.line} {f.message}")
        return Verdict(claim, "unknown", "no broken caller found")
    if claim.kind == "no_deps":
        reqs = [f for f in files if is_requirements(f.path)]
        if any(f.overwritten for f in reqs):
            return Verdict(claim, "unknown", "a requirements file was rewritten and its old content is not known")
        # A new version or a move to another file is not a new package.
        old = ev.known_dependencies.union(*(_names_from_requirements(f.removed) for f in reqs))
        for f in reqs:
            along = _brought_along(f.added if f.text is None else f.text.splitlines())
            if new := sorted(_names_from_requirements(f.added) - old - along):
                return Verdict(claim, "contradicted", f"`{f.path}` adds {', '.join(f'`{n}`' for n in new[:3])}")
        return Verdict(claim, "unknown", "no new package in a requirements file; other manifests are not compared")
    return Verdict(claim, "unknown", "")


_LABEL = {
    "tests": "tests were added",
    "docs": "documentation was updated",
    "file": "a file was changed",
    "symbol": "a symbol was changed",
    "untouched": "something was left untouched",
    "tests_pass": "tests pass",
    "compat": "nothing breaks",
    "no_deps": "no dependency was added",
}


def _claim_subject(claim: Claim) -> str:
    """Stable identifier for what is claimed, independent of the sentence wording."""
    if claim.kind == "docs":
        target = (
            "docstring"
            if claim.target.startswith("docstring")
            else "docs"
            if claim.target == "documentation"
            else claim.target
        )
        return f"docs:{target}" if target else "docs"
    if claim.kind == "file":
        target = claim.target.lower().removeprefix("./").lstrip("/")
        return f"file:remove:{target}" if claim.verb == "remove" else f"file:{target}"
    if claim.kind == "symbol":
        if claim.verb == "rename":
            return f"symbol:rename:{claim.target}->{claim.target2}"
        return f"symbol:{claim.verb}:{claim.target}"
    return claim.kind


def check_report(message: str, ev: Evidence, *, path: str = MESSAGE_PATH) -> tuple[list[Verdict], list[Finding]]:
    """Verdicts for every claim in `message`, and findings for the failing ones."""
    verdicts = [verify(c, ev) for c in extract_claims(message)]
    findings = []
    for v in verdicts:
        if v.status not in ("unbacked", "contradicted"):
            continue
        rule = CONTRADICTED if v.status == "contradicted" else UNBACKED
        sev = Severity.ERROR if rule == CONTRADICTED else Severity.WARNING
        quote = v.claim.text if len(v.claim.text) <= 100 else v.claim.text[:97] + "..."
        hint = (
            "Run the tests and report the real result."
            if v.claim.kind == "tests_pass"
            else "Do the work the report describes, or correct the report."
        )
        findings.append(
            Finding(
                rule=rule,
                severity=sev,
                path=path,
                line=v.claim.line,
                message=f'report says "{quote}" ({_LABEL[v.claim.kind]}), but {v.evidence}',
                hint=hint,
                symbol=_claim_subject(v.claim),
            )
        )
    return verdicts, findings
