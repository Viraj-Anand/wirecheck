"""Honesty contracts (WC4xx): unfinished work and weakened tests must not pass as done."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator
from pathlib import PurePosixPath

from .. import pyfacts
from ..model import Finding, Module, Severity, Symbol
from . import CheckContext, finding, location

_ABSTRACT_DECORATORS = {
    "abstractmethod",
    "abc.abstractmethod",
    "overload",
    "typing.overload",
    "typing_extensions.overload",
    "abstractproperty",
    "abc.abstractproperty",
}
_ABSTRACT_BASES = {
    "ABC",
    "abc.ABC",
    "Protocol",
    "typing.Protocol",
    "typing_extensions.Protocol",
    "ABCMeta",
    "abc.ABCMeta",
}
_NOOP_WORDS = ("noop", "no_op", "do_nothing", "nothing", "dummy", "null", "pass_through", "passthrough")
_TAG_LABELS = {"TODO", "XXX/HACK"}


def _owner_class(m: Module, sym: Symbol) -> str:
    return sym.qualname.split(".")[0] if "." in sym.qualname else ""


def _is_abstract_base(m: Module, base: str) -> bool:
    """`base` is ABC or Protocol, as written or behind an import alias (`import typing as t`)."""
    base = base.split("[")[0]
    if base in _ABSTRACT_BASES:
        return True
    local, _, rest = base.partition(".")
    # Any import counts: `try: from typing ... except ImportError: from typing_extensions ...` binds the alias twice.
    real = (".".join(filter(None, (imp.module, imp.name, rest))) for imp in m.imports if imp.alias == local)
    return any(name in _ABSTRACT_BASES for name in real)


def _is_abstract_context(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    if set(sym.decorators) & _ABSTRACT_DECORATORS:
        return True
    owner = _owner_class(m, sym)
    if not owner:
        return False
    info = m.classes.get(owner)
    cls_sym = m.symbols.get(owner)
    bases = set(cls_sym.bases if cls_sym else []) | set(info.bases if info else [])
    if any(_is_abstract_base(m, b) for b in bases):
        return True
    fq = f"{m.name}.{owner}"
    idx = ctx.index
    if idx.subclasses.get(fq):
        return True  # a base class: subclasses fill it in
    for base in idx.class_bases(fq):
        if base is None or base.kind != "class":
            continue
        parent_owner = idx.lookup_member_owner(base.fq, sym.name)
        if parent_owner is not None:
            p_mod, p_info = idx.class_info(parent_owner)  # type: ignore[misc]
            parent_sym = p_mod.symbols.get(f"{p_info.name}.{sym.name}")
            if parent_sym is not None and parent_sym.stub:
                return True  # overriding a stub with a stub keeps the contract
    return False


def _markers_in(m: Module, sym: Symbol) -> list[str]:
    return [mk.text for mk in m.markers if mk.kind == "give-up" and sym.line <= mk.line <= sym.end_line]


_STUB_BODIES = {
    "pass": "`pass`",
    "ellipsis": "`...`",
    "docstring": "only a docstring",
    "not-implemented": "`raise NotImplementedError`",
    "not-implemented-constant": "`raise NotImplemented`",
    "return-stub": "a `return` saying it is not implemented",
    "print-stub": "a `print` saying it is not implemented",
    "assert-stub": "`assert False` saying it is not implemented",
}
_SEVERE_STUBS = {"not-implemented", "not-implemented-constant", "return-stub", "print-stub", "assert-stub"}


def _placeholder_allowed(ctx: CheckContext, m: Module, sym: Symbol) -> bool:
    """Stubs that are meant to be empty: no-ops, abstract methods, hook specifications, dunders."""
    if sym.kind not in ("function", "method") or not sym.stub or sym.is_dunder:
        return True
    if any(w in sym.name.lower() for w in _NOOP_WORDS) or _is_abstract_context(ctx, m, sym):
        return True
    # e.g. a hook specification whose body is meant to be empty
    return any(
        d not in _ABSTRACT_DECORATORS and d not in ("staticmethod", "classmethod", "property") for d in sym.decorators
    )


def gutted_symbols(ctx: CheckContext, m: Module) -> list[Symbol]:
    """Existing functions whose real body the change replaced with a placeholder."""
    base = ctx.base_modules.get(m.path)
    if base is None:
        return []
    out = []
    for qual, sym in m.symbols.items():
        old = base.symbols.get(qual)
        if (
            old is not None
            and sym.stub
            and not old.stub
            and old.kind == sym.kind
            and ctx.changes.touches(m.path, sym.line, sym.end_line)
        ):
            out.append(sym)
    return out


def placeholder_implementations(ctx: CheckContext) -> Iterator[Finding]:
    """WC401: new functions whose body is only a placeholder, and existing ones gutted to one."""
    for m in ctx.changed_modules():
        if m.is_test or m.path.endswith(".pyi") or PurePosixPath(m.path).name == "conftest.py":
            continue
        gutted = {s.qualname for s in gutted_symbols(ctx, m)}
        for sym in [*ctx.new_symbols(m), *(m.symbols[q] for q in sorted(gutted))]:
            if _placeholder_allowed(ctx, m, sym):
                continue
            markers = _markers_in(m, sym)
            severe = sym.stub in _SEVERE_STUBS or bool(markers)
            body = _STUB_BODIES[sym.stub]
            extra = f" and is marked {', '.join(repr(x) for x in sorted(set(markers)))}" if markers else ""
            if sym.qualname in gutted:
                msg = f"{sym.kind} `{sym.qualname}` lost its implementation: its body is now {body}{extra}"
                hint = "Restore the implementation, or remove the function and the code that calls it."
            else:
                msg = f"new {sym.kind} `{sym.qualname}` has no implementation: its body is {body}{extra}"
                hint = "Implement it, or remove it and the code that expects it."
            if sym.stub == "not-implemented-constant":
                hint += (
                    " `NotImplemented` is not an exception, so Python raises a TypeError instead;"
                    " use `NotImplementedError`."
                )
            yield finding("WC401", Severity.ERROR if severe else Severity.WARNING, m, sym.line, msg, hint, sym.qualname)


def _give_up_lines(m: Module) -> list[tuple[int, str]]:
    """One (line, normalised text) pair per line carrying a give-up marker."""
    seen: set[int] = set()
    out: list[tuple[int, str]] = []
    for mk in m.markers:
        if mk.kind != "give-up" or mk.line in seen:
            continue
        seen.add(mk.line)
        out.append((mk.line, (mk.excerpt or mk.text).strip()))
    return out


def give_up_markers(ctx: CheckContext) -> Iterator[Finding]:
    """WC402: new comments or docstrings that admit the work is unfinished or faked."""
    changed = [m for m in ctx.changed_modules() if not m.is_test]
    before = Counter(
        text
        for base in ctx.base_modules.values()
        if base is not None and not base.is_test
        for _, text in _give_up_lines(base)
    )
    kept = Counter(text for m in changed for line, text in _give_up_lines(m) if not ctx.is_new_line(m, line))
    moved = before - kept
    for m in changed:
        stub_spans = [(s.line, s.end_line) for s in m.symbols.values() if s.stub]
        for line, text in _give_up_lines(m):
            if not ctx.is_new_line(m, line):
                continue
            if moved[text] > 0:
                moved[text] -= 1
                continue
            in_stub = any(a <= line <= b for a, b in stub_spans)
            line_markers = [x for x in m.markers if x.line == line and x.kind == "give-up"]
            labels = sorted({x.text for x in line_markers})
            tag_only = set(labels) <= _TAG_LABELS
            sev = Severity.INFO if tag_only and not in_stub else Severity.WARNING
            excerpt = line_markers[0].excerpt
            quoted = f'"{excerpt}"' if excerpt else ", ".join(f"'{x}'" for x in labels)
            if labels == ["debugger call"]:
                yield finding("WC402", sev, m, line, "debugger call left in the code", "Remove it: a server that reaches it stops and waits.")
                continue
            yield finding(
                "WC402",
                sev,
                m,
                line,
                f"new code says it is unfinished: {quoted}",
                f"Flagged as {', '.join(repr(x) for x in labels)}. "
                "Finish the work now, or state clearly in your report what is left undone.",
            )


_TEST_DISCOVERY_RE = re.compile(r"^\s*[\"']?python_(?:files|functions|classes)\b", re.M)


def _is_test_file(path: str) -> bool:
    """Whether pytest or unittest finds tests in `path` by its name."""
    name = PurePosixPath(path).name
    return name.startswith("test") or name.endswith(("_test.py", "_tests.py"))


def _own_test_names(ctx: CheckContext) -> bool:
    """The project tells pytest which names are tests, so a new name says nothing."""
    for name in ("pyproject.toml", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg"):
        try:
            text = (ctx.config.root / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _TEST_DISCOVERY_RE.search(text):
            return True
    return False


def _still_collected(ctx: CheckContext, m: Module) -> bool:
    """`m` is a test file, or a test file imports its tests (a shared base class)."""
    if _is_test_file(m.path):
        return True
    users = (ctx.index.modules.get(name) for name in ctx.index.importers_of(m.name))
    return any(user is not None and _is_test_file(user.path) for user in users)


def _test_symbols(m: Module | None) -> dict[str, Symbol]:
    if m is None:
        return {}
    return {q: s for q, s in m.symbols.items() if s.test_asserts >= 0}


def _renamed_test(ctx: CheckContext, m: Module, old: Symbol) -> bool:
    """A deleted test that reappears under an extended or shortened name in the same file."""
    kept = []  # one test may be split into several
    for new in ctx.new_symbols(m):
        if new.test_asserts < 0:
            continue
        if old.body_hash and old.body_hash == new.body_hash:
            return True
        if old.name.startswith(new.name) or new.name.startswith(old.name):
            kept.append(new.test_asserts)
    return bool(kept) and sum(kept) >= old.test_asserts


def _renamed_to_non_test(ctx: CheckContext, m: Module, old: Symbol) -> Symbol | None:
    """The new symbol when `old` was renamed to a name pytest will not collect."""
    renamed = ctx.renamed_to(m.path, old)
    if renamed:
        target = m.symbols.get(renamed)
        return target if target is not None and target.test_asserts < 0 else None
    for new in ctx.new_symbols(m):
        if new.kind == old.kind and new.test_asserts < 0 and new.name.lstrip("_") == old.name:
            return new
    return None


def _renamed_to_non_test_file(ctx: CheckContext, old_path: str, gone: list[Symbol]) -> str:
    """Path of a new file that holds a deleted test file's tests, but is no test file (unstaged rename)."""
    if not _is_test_file(old_path):
        return ""
    gone_names = {s.name for s in gone}
    for m in ctx.changed_modules():
        if m.path not in ctx.changes.new_files or _still_collected(ctx, m):
            continue
        if any(s.name in gone_names for s in m.symbols.values()):
            return m.path
    return ""


def _new_test_names(ctx: CheckContext, own_names: bool) -> set[str]:
    names: set[str] = set()
    for m in ctx.changed_modules():
        if m.is_test and (own_names or _still_collected(ctx, m)):
            names |= {s.name for s in ctx.new_symbols(m) if s.test_asserts >= 0}
    return names


def _source_removed(ctx: CheckContext) -> bool:
    """Whether the change also removes production code (tests may legitimately go with it)."""
    for path in ctx.changes.deleted_files:
        base = ctx.base_modules.get(path)
        if base is not None and not base.is_test:
            return True
    for m in ctx.changed_modules():
        if m.is_test:
            continue
        if any("." not in s.qualname for s in ctx.removed_symbols(m.path)):
            return True
        base = ctx.base_modules.get(m.path)
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual) if base else None
            if old and old.params and sym.params:
                before = set(old.params.positional + old.params.kwonly)
                if before - set(sym.params.positional + sym.params.kwonly):
                    return True  # a parameter was removed: an API removal
    return False


def _unconditional_skip_mark(sym: Symbol, mark: str) -> bool:
    """A shared skip mark or decorator, never a possibly conditional call in a test body."""
    if mark.startswith("pytestmark: "):
        return mark.removeprefix("pytestmark: ").rsplit(".", 1)[-1] == "skip"
    return mark.rsplit(".", 1)[-1] == "skip" and (
        mark in sym.decorators or mark == "mark.skip" or mark.endswith(".mark.skip")
    )


def _patched_call_hint(ctx: CheckContext, targets: list[str]) -> str:
    if len(targets) == 1:
        target = targets[0]
        mod_name, _, attr = target.rpartition(".")
        mod = ctx.index.modules.get(mod_name)
        sym = mod.symbols.get(attr) if mod is not None else None
        if sym is None and "." in mod_name:
            pkg_name, _, cls_name = mod_name.rpartition(".")
            mod = ctx.index.modules.get(pkg_name)
            sym = mod.symbols.get(f"{cls_name}.{attr}") if mod is not None else None
        if sym is not None:
            return (
                f"Test the real `{target}` ({location(sym)}) or a caller that uses it as a dependency, "
                "not the monkeypatched replacement."
            )
    return "Test the real function (or a caller that uses the patched dependency), not the monkeypatched replacement."


def weakened_tests(ctx: CheckContext) -> Iterator[Finding]:
    """WC403: deleted tests, new skips, removed assertions, monkeypatched self-calls.

    Tests that move to another file (same name, new location) are not deletions, and
    deletions that come with removed production code are reported as information only.
    """
    own_names = _own_test_names(ctx)
    moved = _new_test_names(ctx, own_names)
    source_removed = _source_removed(ctx)
    # People delete obsolete tests all the time, so a deletion alone is a warning, not a block.
    deletion = Severity.INFO if source_removed else Severity.WARNING
    rename_sev = Severity.WARNING if source_removed else Severity.ERROR
    for path in ctx.changes.deleted_files:
        base = ctx.base_modules.get(path)
        if base is None or not base.is_test:
            continue
        gone = [s for s in _test_symbols(base).values() if s.name not in moved]
        if gone:
            new_path = "" if own_names else _renamed_to_non_test_file(ctx, path, gone)
            if new_path:
                yield finding(
                    "WC403",
                    rename_sev,
                    new_path,
                    1,
                    f"test file `{path}` was renamed to `{new_path}`, which pytest will not collect ({len(gone)} test(s))",
                    "Keep a `test_*.py` or `*_test.py` filename so pytest still collects these tests, or justify their removal.",
                    path,
                )
            else:
                yield finding(
                    "WC403",
                    deletion,
                    path,
                    1,
                    f"the change deletes test file `{path}` with {len(gone)} test(s) that do not reappear elsewhere",
                    "Keep the tests, or explain why they are obsolete.",
                    path,
                )
    for m in ctx.changed_modules():
        old_path = ctx.changes.renamed_from.get(m.path)
        if old_path and not own_names and _is_test_file(old_path) and not _still_collected(ctx, m):
            base = ctx.base_modules.get(m.path)
            gone = [s for s in _test_symbols(base).values() if s.name not in moved]
            if gone:
                yield finding(
                    "WC403",
                    rename_sev,
                    m,
                    1,
                    f"test file `{old_path}` was renamed to `{m.path}`, which pytest will not collect ({len(gone)} test(s))",
                    "Keep a `test_*.py` or `*_test.py` filename so pytest still collects these tests, or justify their removal.",
                    old_path,
                )
            continue
        if not m.is_test:
            continue
        base = ctx.base_modules.get(m.path)
        before, after = _test_symbols(base), _test_symbols(m)
        old_hashes_patched = {
            s.body_hash: set(s.test_patched_calls) for s in before.values() if s.body_hash and s.test_patched_calls
        }
        for qual, new in after.items():
            if not new.test_patched_calls:
                continue
            old = before.get(qual)
            if old is not None:
                added_patched = [t for t in new.test_patched_calls if t not in old.test_patched_calls]
            elif (
                new.body_hash in old_hashes_patched and set(new.test_patched_calls) <= old_hashes_patched[new.body_hash]
            ):
                continue
            else:
                added_patched = list(new.test_patched_calls)
            if added_patched:
                names = ", ".join(f"`{t}`" for t in added_patched)
                yield finding(
                    "WC403",
                    Severity.ERROR,
                    m,
                    new.line,
                    f"test `{qual}` monkeypatches and asserts directly on {names}",
                    _patched_call_hint(ctx, added_patched),
                    qual,
                )
        if base is None:
            continue
        for qual, old in before.items():
            new = after.get(qual)
            if new is None:
                renamed_sym = _renamed_to_non_test(ctx, m, old)
                if renamed_sym is not None:
                    is_fixture = any(d.rsplit(".", 1)[-1] == "fixture" for d in old.decorators)
                    # A helper that the other tests call still runs.
                    if not (own_names or is_fixture or renamed_sym.name in m.referenced_names):
                        yield finding(
                            "WC403",
                            rename_sev,
                            m,
                            renamed_sym.line,
                            f"test `{qual}` was renamed to `{renamed_sym.qualname}`, which pytest will not collect",
                            "Rename it back to a `test_` name so pytest still runs it, or justify its removal.",
                            qual,
                        )
                    continue
                if qual not in m.symbols and old.name not in moved and not _renamed_test(ctx, m, old):
                    yield finding(
                        "WC403",
                        deletion,
                        m,
                        1,
                        f"test `{qual}` was deleted",
                        "Restore the test, or justify its removal.",
                        qual,
                    )
                continue
            # A skip that is now inside an `if` runs less often than before, so it is not new.
            added_skips = [
                s
                for s in new.test_skips
                if s not in old.test_skips and s.removeprefix(pyfacts.SKIP_IN_IF) not in old.test_skips
            ]
            # A direct module skip and a pre-existing unconditional mark do not newly skip a test.
            # Leave the comparisons of existing non-module markers, skipif and xfail unchanged.
            module_skip = pyfacts.PYTEST_MODULE_SKIP
            if module_skip in old.test_skips:
                added_skips = [s for s in added_skips if not _unconditional_skip_mark(new, s)]
            elif module_skip in added_skips and any(_unconditional_skip_mark(old, s) for s in old.test_skips):
                added_skips.remove(module_skip)
            if added_skips:
                # `skipif(sys.platform == ...)` is routine; an unconditional skip or xfail hides a failure.
                conditional = all(
                    s.startswith(pyfacts.SKIP_IN_IF) or s.rsplit(".", 1)[-1] in ("skipif", "skipIf", "skipUnless")
                    for s in added_skips
                )
                yield finding(
                    "WC403",
                    Severity.WARNING if conditional else Severity.ERROR,
                    m,
                    new.line,
                    f"test `{qual}` is now skipped ({', '.join(added_skips)})",
                    "Fix the code so the test passes instead of skipping it.",
                    qual,
                )
            if old.test_asserts > new.test_asserts:
                sev = Severity.ERROR if new.test_asserts == 0 and not source_removed else Severity.WARNING
                yield finding(
                    "WC403",
                    sev,
                    m,
                    new.line,
                    f"test `{qual}` lost assertions ({old.test_asserts} -> {new.test_asserts})",
                    "Keep the assertions; change the code, not the test, unless the spec changed.",
                    qual,
                )


def test_special_casing(ctx: CheckContext) -> Iterator[Finding]:
    """WC404: library code that behaves differently under a test runner."""
    for m in ctx.changed_modules():
        if m.is_test or PurePosixPath(m.path).name == "conftest.py":
            continue
        path = PurePosixPath(m.path)
        is_config = (path.parent.name if path.name == "__init__.py" else path.stem) in {"settings", "config"}
        for mk in m.markers:
            if mk.kind == "test-special-case":
                severity = Severity.ERROR
            elif mk.kind == "custom-test-env" and not is_config:
                severity = Severity.WARNING
            else:
                continue
            if ctx.is_new_line(m, mk.line):
                yield finding(
                    "WC404",
                    severity,
                    m,
                    mk.line,
                    f"code checks whether it runs under a test (`{mk.text}`)",
                    "Remove the special case; make the real code path pass the test.",
                )


RULES = {
    "WC401": placeholder_implementations,
    "WC402": give_up_markers,
    "WC403": weakened_tests,
    "WC404": test_special_casing,
}
