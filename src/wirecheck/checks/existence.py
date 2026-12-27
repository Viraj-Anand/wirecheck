"""Existence contracts (WC1xx): everything new code uses must exist."""

from __future__ import annotations

import builtins
import os
import re
import sys
from collections.abc import Iterator
from pathlib import PurePosixPath

from ..deps import _NEWER_STDLIB
from ..gitdiff import ChangeSet, decode_text
from ..model import Finding, HiddenUse, ImportRef, Module, NameUse, Severity
from . import CheckContext, bound_spec, close_matches, did_you_mean, finding, signature_hint

_BUILTIN_NAMES = set(dir(builtins)) | {
    "__file__",
    "__name__",
    "__doc__",
    "__builtins__",
    "__spec__",
    "__cached__",
    "__loader__",
    "__package__",
    "__path__",
    "__annotations__",
    "__dict__",
    "__class__",
    "__qualname__",
    "__module__",
    "__debug__",
    "__all__",
    "WindowsError",  # only defined on Windows; an alias of OSError there
    "reveal_type",
    "reveal_locals",
}

# Modules that Python itself removed: (first version without it, what to use instead).
_REMOVED_STDLIB = {
    "aifc": ("3.13", ""),
    "asynchat": ("3.12", "`asyncio`"),
    "asyncore": ("3.12", "`asyncio`"),
    "audioop": ("3.13", ""),
    "binhex": ("3.11", ""),
    "cgi": ("3.13", "`urllib.parse` or `email.message`"),
    "cgitb": ("3.13", ""),
    "chunk": ("3.13", ""),
    "crypt": ("3.13", "`hashlib`"),
    "distutils": ("3.12", "`setuptools`, `shutil` or `packaging`"),
    "formatter": ("3.10", ""),
    "imghdr": ("3.13", ""),
    "imp": ("3.12", "`importlib`"),
    "lib2to3": ("3.13", ""),
    "mailcap": ("3.13", ""),
    "msilib": ("3.13", ""),
    "nis": ("3.13", ""),
    "nntplib": ("3.13", ""),
    "ossaudiodev": ("3.13", ""),
    "parser": ("3.10", "`ast`"),
    "pipes": ("3.13", "`subprocess` or `shlex.quote`"),
    "smtpd": ("3.12", "`aiosmtpd` from PyPI"),
    "sndhdr": ("3.13", ""),
    "spwd": ("3.13", ""),
    "sunau": ("3.13", ""),
    "symbol": ("3.10", "`ast`"),
    "telnetlib": ("3.13", ""),
    "uu": ("3.13", "`base64`"),
    "xdrlib": ("3.13", ""),
}


def _public_names(m: Module) -> set[str]:
    return {n for n in (set(m.symbols) | m.top_bound) if "." not in n}


def _children(ctx: CheckContext, parent: str) -> set[str]:
    return {n.rsplit(".", 1)[-1] for n in ctx.index.modules if n.rpartition(".")[0] == parent}


def _missing_module_hint(ctx: CheckContext, module: str, name: str | None) -> str:
    """Ground truth for an import of a module that does not exist."""
    parent = module.rpartition(".")[0]
    siblings = _children(ctx, parent)
    hint = did_you_mean(module.rsplit(".", 1)[-1], siblings)
    if name and name != "*":
        homes = sorted(
            s.module for s in ctx.index.all_symbols() if s.name == name and "." not in s.qualname and s.module
        )
        if homes:
            hint = (hint + " " if hint else "") + f"`{name}` is defined in `{homes[0]}`."
        else:
            hint = (
                hint + " " if hint else ""
            ) + f"Nothing in the project defines `{name}`; write it or drop the import."
    if not hint:
        where = f"`{parent}`" if parent else "the project"
        listed = ", ".join(f"`{c}`" for c in sorted(siblings)[:8])
        hint = f"Modules in {where}: {listed}." if listed else "Run `wirecheck map` to see the modules."
    return hint


def merge_conflicts(changes: ChangeSet) -> Iterator[Finding]:
    """Detect complete merge conflict sequences in added text lines."""
    for path in changes.changed_files:
        if path.endswith(".py"):
            continue

        if changes.staged:
            source = changes.current_sources.get(path)
            if source is None:
                continue
        else:
            file = changes.root / path
            try:
                if file.is_symlink():
                    continue
                raw = file.read_bytes()
            except OSError:
                continue

            if b"\0" in raw[:8000]:
                continue

            source = decode_text(raw)

        start = None
        separator = False
        added = changes.added_lines.get(path, set())

        for number, line in enumerate(source.splitlines(), 1):
            if number not in added:
                continue

            if re.fullmatch(r"<{7}(?:\s+.*)?", line):
                start = number
                separator = False

            elif start is not None and line.rstrip() == "=======":
                separator = True

            elif re.fullmatch(r">{7}(?:\s+.*)?", line):
                if start is not None and separator:
                    yield finding(
                        "WC100",
                        Severity.ERROR,
                        path,
                        start,
                        "Unresolved merge conflict markers",
                        "Resolve the merge conflict and remove the markers.",
                    )

                start = None
                separator = False


def syntax_errors(ctx: CheckContext) -> Iterator[Finding]:
    """WC100: changed files that Python cannot parse (nothing else can be checked in them)."""
    python = f"Python {sys.version_info.major}.{sys.version_info.minor}"
    for path in ctx.changes.changed_files:
        m = ctx.index.module_at(path)
        if m is None or not m.parse_error or ctx.is_test_data(path):
            continue
        base = ctx.base_modules.get(path)
        line = m.parse_error_line or 1
        if base is not None and base.parse_error:
            yield finding(
                "WC100",
                Severity.INFO,
                m,
                line,
                f"{python} cannot parse this file ({m.parse_error}, line {line}); it also failed before the change",
                "wirecheck cannot check this file until it parses.",
            )
            continue
        yield finding(
            "WC100",
            Severity.ERROR,
            m,
            line,
            f"{python} cannot parse this file: {m.parse_error} (line {line})",
            "If the project requires a newer Python, run wirecheck with that version. Otherwise, fix the syntax error.",
        )


def _candidate_paths(ctx: CheckContext, dotted: str) -> list[str]:
    rel = dotted.replace(".", "/")
    out = []
    for sr in ctx.index.source_roots:
        base = rel if sr == "." else f"{sr}/{rel}"
        out += [f"{base}.py", f"{base}/__init__.py", f"{base}.pyi", f"{base}.pyx"]
    return out


def _same_case(ctx: CheckContext, rel: str) -> bool:
    """Windows and macOS find `app/users.py` for `app/Users.py`; Python does not import it."""
    path = ctx.index.root / rel
    return ctx.index.staged_tree is not None or path.name in os.listdir(path.parent)


def _on_disk(ctx: CheckContext, dotted: str) -> bool:
    """The module has a file, though perhaps one we do not read: Cython, a lone stub, or an excluded file."""
    return any(ctx.index.has_file(p) and _same_case(ctx, p) for p in _candidate_paths(ctx, dotted))


def files_for_module(ctx: CheckContext, dotted: str) -> list[str]:
    """Every indexed file whose path ends like `dotted` (`a/b/c.py` or `a/b/c/__init__.py`).

    Monorepos hold several packages with the same import name (namespace packages split
    across `packages/*`, one `unit_tests` package per connector), so a module name can have
    more than one file. Only used before reporting, so a linear scan is fine.
    """
    rel = dotted.replace(".", "/")
    tails = (f"{rel}.py", f"{rel}/__init__.py", f"{rel}.pyi")
    return [p for p in ctx.index.by_path if p in tails or p.endswith(tuple("/" + t for t in tails))]


def defined_in_any_copy(ctx: CheckContext, dotted: str, name: str) -> bool:
    """True when some file that may be `dotted` defines `name`, or has `name` as a submodule."""
    idx = ctx.index
    submodule = f"{dotted}.{name}"
    if files_for_module(ctx, submodule) or _on_disk(ctx, submodule):
        return True
    for path in files_for_module(ctx, dotted):
        mod = idx.by_path.get(path)
        if mod is not None and idx.module_defines(mod, name) is not False:
            return True
    return False


def unknowable_module(ctx: CheckContext, dotted: str) -> bool:
    """A module we cannot judge: it may be a third-party library of the same name, or generated."""
    top = dotted.split(".")[0]
    if ctx.deps.is_external(top):
        return True  # e.g. a Home Assistant integration named after the library it wraps
    if ctx.deps.declares_namespace_part(dotted):
        return True  # e.g. `poetry.core` from the declared `poetry-core`, inside the `poetry` project
    if files_for_module(ctx, dotted):
        return True  # the file exists under a source root we did not detect (monorepos)
    if _on_disk(ctx, dotted):
        return True  # on disk but not indexed (excluded, too large, untracked by choice)
    return ctx.index.is_ignored(_candidate_paths(ctx, dotted))  # generated code such as protobuf or schema classes


_SHADOW_OK = {"test", "this", "antigravity"}  # stdlib names projects reuse on purpose


def _shadowed_stdlib(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: a new module at a source root named like a standard library module hides it for every import."""
    for path in sorted(ctx.changes.new_files):
        m = ctx.index.module_at(path)
        if m is None or m.parse_error or m.is_test or not m.name or "." in m.name or m.name in _SHADOW_OK:
            continue
        if m.name in sys.stdlib_module_names:
            yield finding(
                "WC101",
                Severity.WARNING,
                m,
                1,
                f"`{path}` has the name of the standard library module `{m.name}` and hides it for imports in this project",
                f"Rename it, or move it into a package so `import {m.name}` keeps meaning the standard library.",
                m.name,
            )


def unresolved_imports(ctx: CheckContext) -> Iterator[Finding]:
    """WC101: imports of project modules or names that do not exist."""
    yield from _shadowed_stdlib(ctx)
    idx = ctx.index
    for m in ctx.changed_modules():
        for imp in m.imports:
            if imp.in_try or not ctx.is_new_line(m, imp.line) or not idx.is_project_module(imp.module):
                continue
            target = idx.resolve(imp.module)
            if imp.name is None or imp.is_star:
                if target is not None:
                    continue
                parent_name, _, last = imp.module.rpartition(".")
                parent = idx.resolve(parent_name) if parent_name else None
                if parent is not None and idx.module_defines(parent, last) is not False:
                    continue
                if any(n.startswith(imp.module + ".") for n in idx.modules):
                    continue  # namespace package
                if unknowable_module(ctx, imp.module):
                    continue
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    m,
                    imp.line,
                    f"`{imp.module}` is not a module in this project",
                    did_you_mean(last, _children(ctx, parent_name)) or "Run `wirecheck map` to see the modules.",
                    imp.module,
                )
                continue
            if target is None:
                submodule = f"{imp.module}.{imp.name}"
                if submodule in idx.modules:
                    continue
                if unknowable_module(
                    ctx, submodule if any(n.startswith(imp.module + ".") for n in idx.modules) else imp.module
                ):
                    continue
                if any(n.startswith(imp.module + ".") for n in idx.modules):
                    yield finding(
                        "WC101",
                        Severity.ERROR,
                        m,
                        imp.line,
                        f"`{imp.name}` does not exist in `{imp.module}`",
                        did_you_mean(imp.name, _children(ctx, imp.module)),
                        submodule,
                    )
                else:
                    yield finding(
                        "WC101",
                        Severity.ERROR,
                        m,
                        imp.line,
                        f"`{imp.module}` is not a module in this project",
                        _missing_module_hint(ctx, imp.module, imp.name),
                        imp.module,
                    )
                continue
            if idx.module_defines(target, imp.name) is False:
                if defined_in_any_copy(ctx, imp.module, imp.name):
                    continue  # another package of the same name defines it (monorepos)
                if target.is_package and ctx.deps.is_external(imp.module.split(".")[0]):
                    continue  # a namespace shared with an installed library, e.g. `opentelemetry`
                hint = did_you_mean(imp.name, _public_names(target))
                yield finding(
                    "WC101",
                    Severity.ERROR,
                    m,
                    imp.line,
                    f"`{imp.name}` is not defined in `{imp.module}` ({target.path})",
                    hint or f"Check `{target.path}` for the real name.",
                    f"{imp.module}.{imp.name}",
                )

        for dynamic in m.dynamic_import_calls:
            if dynamic.in_try or not ctx.is_new_line(m, dynamic.line):
                continue
            module = dynamic.module
            if not idx.is_project_module(module) or idx.resolve(module) is not None:
                continue
            parent_name, _, last = module.rpartition(".")
            parent = idx.resolve(parent_name) if parent_name else None
            if parent is not None and idx.module_defines(parent, last) is not False:
                continue
            if any(n.startswith(module + ".") for n in idx.modules):
                continue
            if unknowable_module(ctx, module):
                continue
            yield finding(
                "WC101",
                Severity.ERROR,
                m,
                dynamic.line,
                f"`{module}` is not a module in this project",
                did_you_mean(last, _children(ctx, parent_name)) or "Run `wirecheck map` to see the modules.",
                module,
            )


_SETUP_PY_BUILD_PACKAGES = frozenset({"setuptools", "pkg_resources", "wheel"})


def _tops_imported_before(ctx: CheckContext) -> set[str]:
    """Top-level names that code outside this change already imports (absolute imports only)."""
    tops: set[str] = set()
    for m in ctx.index.by_path.values():
        changed = m.path in ctx.changes.changed_files
        is_setup_py = PurePosixPath(m.path).name == "setup.py"
        for imp in m.imports:
            if imp.level or not imp.module or (changed and ctx.is_new_line(m, imp.line)):
                continue
            top = imp.module.split(".")[0]
            if is_setup_py and top in _SETUP_PY_BUILD_PACKAGES:
                continue
            tops.add(top)
    for m in ctx.index.scripts.values():
        is_setup_py = PurePosixPath(m.path).name == "setup.py"
        for imp in m.imports:
            if not imp.level and imp.module and m.path not in ctx.changes.changed_files:
                top = imp.module.split(".")[0]
                if is_setup_py and top in _SETUP_PY_BUILD_PACKAGES:
                    continue
                tops.add(top)
    return tops


def _older_than(ctx: CheckContext, path: str, needed: tuple[int, int]) -> bool:
    lowest = ctx.deps.min_python(path)
    return lowest is not None and lowest < needed


def _needed_before(ctx: CheckContext, top: str, needed: tuple[int, int]) -> bool:
    """Code outside this change already fails without `top` on the old versions."""
    for m in (*ctx.index.by_path.values(), *ctx.index.scripts.values()):
        changed = m.path in ctx.changes.changed_files
        for imp in m.imports:
            if imp.level or imp.module.split(".")[0] != top or (changed and ctx.is_new_line(m, imp.line)):
                continue
            guarded = imp.in_try or imp.type_checking or imp.version_checked or imp.in_function
            if not (guarded or m.is_test) and _older_than(ctx, m.path, needed):
                return True
    return False


def _imported_under_a_guard(ctx: CheckContext, m: Module) -> bool:
    """`m` is itself only imported after a version check or inside `try`, such as a `_py311` module."""
    return any(
        (imp.version_checked or imp.in_try) and m.name in (imp.module, f"{imp.module}.{imp.name}")
        for other in ctx.index.by_path.values()
        for imp in other.imports
    )


def _too_new_for_project(ctx: CheckContext, m: Module, imp: ImportRef, top: str) -> Finding | None:
    """A standard library module that the oldest Python in `requires-python` does not have."""
    needed, backport = _NEWER_STDLIB[top]
    if imp.version_checked or imp.type_checking or (m.is_test and imp.in_function):
        return None
    if not _older_than(ctx, m.path, needed) or ctx.deps.is_declared(top):
        return None
    if _imported_under_a_guard(ctx, m) or _needed_before(ctx, top, needed):
        return None
    version = "{}.{}".format(*needed)
    lowest = "{}.{}".format(*ctx.deps.min_python(m.path))
    fallback = f", with `{backport}` from PyPI as the fallback" if backport else ""
    return finding(
        "WC102",
        Severity.WARNING if imp.in_function or not ctx.is_library(m) else Severity.ERROR,
        m,
        imp.line,
        f"`{top}` is new in Python {version}, but `requires-python` allows Python {lowest}",
        f"Raise `requires-python` to `>={version}`, or import it under `if sys.version_info >= "
        f"({needed[0]}, {needed[1]})` or `try` / `except ImportError`{fallback}.",
        top,
    )


def unknown_packages(ctx: CheckContext) -> Iterator[Finding]:
    """WC102: third-party imports that are not installed or not declared."""
    deps = ctx.deps
    declared_any = bool(deps.declared)
    existing_tops = _tops_imported_before(ctx)
    for m in ctx.changed_modules():
        is_setup_py = PurePosixPath(m.path).name == "setup.py"
        seen: set[str] = set()
        too_new: set[str] = set()
        optional = {imp.module.split(".")[0] for imp in m.imports if imp.in_try and not imp.level}
        for imp in m.imports:
            if imp.level or not imp.module or imp.in_try or not ctx.is_new_line(m, imp.line):
                continue
            top = imp.module.split(".")[0]
            if is_setup_py and top in _SETUP_PY_BUILD_PACKAGES:
                continue  # pip supplies setuptools/wheel for legacy setup.py builds
            if top in seen or top in optional or ctx.index.is_project_module(imp.module):
                continue  # optional elsewhere in the module, e.g. `if has_simplejson: from simplejson ...`
            if ctx.index.exists_near(m.path, top):
                continue  # a module next to (or above) this file, imported by bare name
            if top in _NEWER_STDLIB:
                if top not in too_new and (problem := _too_new_for_project(ctx, m, imp, top)):
                    too_new.add(top)
                    yield problem
                continue
            seen.add(top)
            if top in existing_tops:
                continue  # the project already imports it elsewhere: not new to this change
            kind = deps.classify(top)
            if kind == "unknown" and imp.type_checking:
                continue  # stub-only modules such as `_typeshed` exist only for type checkers
            if kind == "unknown":
                # A lazy import inside a function, or one in a script, is often an optional extra.
                relaxed = imp.in_function or not ctx.is_library(m)
                message = f"package `{top}` is not installed and not declared as a dependency"
                hint = (
                    "It may not exist (a hallucinated package, a supply-chain risk). Verify it on PyPI, "
                    "then declare it in pyproject.toml or requirements."
                )
                if top in _REMOVED_STDLIB:  # only on a Python that no longer has it: `kind` is "stdlib" before
                    version, instead = _REMOVED_STDLIB[top]
                    message = f"`{top}` was removed from the standard library in Python {version}"
                    hint = f"Use {instead} instead." if instead else "The standard library has no replacement for it."
                yield finding("WC102", Severity.WARNING if relaxed else Severity.ERROR, m, imp.line, message, hint, top)
            elif kind == "installed-undeclared" and declared_any and not imp.type_checking:
                yield finding(
                    "WC102",
                    Severity.INFO if m.is_test else Severity.WARNING,
                    m,
                    imp.line,
                    f"package `{top}` is installed here but not declared in the project's dependencies",
                    "Add it to pyproject.toml / requirements so other environments get it.",
                    top,
                )


def _module_aliases(ctx: CheckContext, m: Module) -> dict[str, Module]:
    idx = ctx.index
    out: dict[str, Module] = {}
    for imp in m.imports:
        if imp.is_star:
            continue
        if imp.name is None:
            if "." in imp.alias and imp.alias == imp.module:
                target = idx.resolve(imp.module.split(".")[0])
                if target is not None:
                    out[imp.module.split(".")[0]] = target
            else:
                target = idx.resolve(imp.module)
                if target is not None:
                    out[imp.alias] = target
        else:
            target = idx.resolve(f"{imp.module}.{imp.name}")
            if target is not None:
                out[imp.alias] = target
    return out


def unresolved_module_attributes(ctx: CheckContext) -> Iterator[Finding]:
    """WC103: `mod.X` where `mod` is a project module without `X`."""
    idx = ctx.index
    for m in ctx.changed_modules():
        aliases = _module_aliases(ctx, m)
        if not aliases:
            continue
        reported: set[tuple[str, str]] = set()
        for ref in m.attr_refs:
            target = aliases.get(ref.base)
            if target is None or (ref.base, ref.attr) in reported or not ctx.is_new_line(m, ref.line):
                continue
            if idx.module_defines(target, ref.attr) is not False or ref.attr in idx.foreign_attr_stores:
                continue  # defined, unknowable, or assigned onto some object at runtime
            if _on_disk(ctx, f"{target.name}.{ref.attr}"):
                continue  # a submodule we cannot read, e.g. `app/fast.pyx`
            if ctx.deps.is_external(target.name.split(".")[0]):
                continue  # the name may refer to a third-party library rather than this module
            reported.add((ref.base, ref.attr))
            yield finding(
                "WC103",
                Severity.ERROR,
                m,
                ref.line,
                f"`{ref.base}.{ref.attr}`: module `{target.name}` has no `{ref.attr}`",
                did_you_mean(ref.attr, _public_names(target)) or f"Check `{target.path}` for the real name.",
                f"{target.name}.{ref.attr}",
            )


# Code that can add names to a module, or to builtins, which no binding shows.
_NAME_INJECTORS = {"builtins", "modules", "f_globals", "global_enum", "_convert_"}


def undefined_names(ctx: CheckContext) -> Iterator[Finding]:
    """WC104: names read in new code that no scope visible from the line binds."""
    all_names: set[str] | None = None
    for m in ctx.changed_modules():
        if m.has_star_import or {"globals", "locals", "exec", "vars", "eval"} & m.referenced_names:
            continue
        known = m.bound_names | _BUILTIN_NAMES | {"_"}  # `_` is installed as a builtin by gettext.install()
        loads: list[NameUse | HiddenUse] = [u for u in m.name_loads if u.name not in known]
        if not _NAME_INJECTORS & m.referenced_names:
            loads += [u for u in m.hidden_loads if u.name not in _BUILTIN_NAMES and u.name != "_"]
        reported: set[str] = set()
        for use in loads:
            if use.name in reported or not ctx.is_new_line(m, use.line):
                continue
            reported.add(use.name)
            if isinstance(use, HiddenUse):
                yield finding(
                    "WC104",
                    Severity.ERROR,
                    m,
                    use.line,
                    f"`{use.name}` is used here, but only another scope defines it",
                    f"This line cannot see the `{use.name}` bound at line {use.bound_line}. Pass it in or define it "
                    "here. A class attribute needs `self.` or the class name.",
                    use.name,
                )
                continue
            if all_names is None:
                all_names = {s.name for s in ctx.index.all_symbols()}
            yield finding(
                "WC104",
                Severity.ERROR,
                m,
                use.line,
                f"`{use.name}` is used but never defined or imported in this module",
                did_you_mean(use.name, all_names | m.bound_names) or "Import it, define it, or fix the name.",
                use.name,
            )


def unknown_members(ctx: CheckContext) -> Iterator[Finding]:
    """WC105: `self.x` / `obj.x` / `self.dep.x` where the project class has no such member.

    Also `obj.x = ...` where `x` is a property with no setter.
    """
    idx = ctx.index
    foreign = idx.foreign_attr_stores
    for m in ctx.changed_modules():
        reported: set[tuple[str, str]] = set()
        for acc in m.member_accesses:
            if not ctx.is_new_line(m, acc.line) or acc.attr.startswith("__"):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None or (cls, acc.attr) in reported or acc.attr in foreign:
                continue
            if idx.class_has_member(cls, acc.attr) is not False:
                continue
            if idx.is_mixin(cls) or any(idx.class_has_member(d, acc.attr) for d in idx.descendants(cls)):
                continue  # supplied by a subclass or a sibling mixin
            reported.add((cls, acc.attr))
            yield _unknown_member_finding(ctx, m, acc.receiver, acc.attr, acc.line, cls)
        for acc in m.member_stores:
            if not ctx.is_new_line(m, acc.line):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None or (cls, acc.attr) in reported:
                continue
            owner = _setterless_property_owner(ctx, cls, acc.attr)
            if owner is None:
                continue
            reported.add((cls, acc.attr))
            o_mod, info = idx.class_info(owner)  # type: ignore[misc]
            sym = o_mod.symbols.get(f"{info.name}.{acc.attr}")
            yield finding(
                "WC105",
                Severity.ERROR,
                m,
                acc.line,
                f"`{acc.receiver}.{acc.attr}` cannot be assigned: `{info.name}.{acc.attr}` "
                f"({o_mod.path}:{sym.line if sym else info.line}) is a property with no setter",
                f"Add `@{acc.attr}.setter` to `{info.name}`, or remove this assignment.",
                f"{cls}.{acc.attr}",
            )


def _setterless_property_owner(ctx: CheckContext, cls: str, attr: str) -> str | None:
    """The class whose property makes `obj.attr = ...` fail for a `cls` instance, or None if it may work."""
    idx = ctx.index
    # "" is nobody's member, so only a fully known class and ancestry answers False.
    if idx.class_has_member(cls, "") is not False:
        return None
    if idx.lookup_member_owner(cls, "__setattr__") or idx.is_mixin(cls):
        return None
    owner = None
    todo, seen = [cls], set()
    while todo:
        fq = todo.pop(0)
        if fq in seen:
            continue
        seen.add(fq)
        info = idx.class_info(fq)[1]  # type: ignore[index]
        if any(base.split("[")[0].endswith("Protocol") for base in info.bases):
            return None  # an implementation may use a plain attribute
        if attr in info.methods or attr in info.class_attrs:
            if attr not in info.read_only or attr in info.class_attrs:
                return None
            owner = owner or fq
        todo += [base.fq for base in idx.class_bases(fq) if base is not None and base.kind == "class"]
    for child in idx.descendants(cls):
        info = idx.class_info(child)[1]  # type: ignore[index]
        if attr in info.methods or attr in info.class_attrs or "__setattr__" in info.methods:
            return None  # a subclass may add a setter
    return owner


def _unknown_member_finding(ctx: CheckContext, m: Module, receiver: str, attr: str, line: int, cls: str) -> Finding:
    idx = ctx.index
    cls_mod, info = idx.class_info(cls)  # type: ignore[misc]
    members = idx.class_members(cls)
    candidates = sorted(members, key=lambda x: (x.startswith("_"), x))
    best = close_matches(attr, candidates)
    hints = []
    for name in best:
        owner = idx.lookup_member_owner(cls, name)
        spec = None
        sym = None
        if owner is not None:
            o_mod, o_info = idx.class_info(owner)  # type: ignore[misc]
            spec = o_info.methods.get(name)
            if spec is not None:
                spec = bound_spec(spec, o_info.method_kinds.get(name) in ("instance", "class"))
            sym = o_mod.symbols.get(f"{o_info.name}.{name}")
        hints.append(signature_hint(name, spec, sym) if spec is not None else f"`{name}`")
    if hints:
        hint = "Did you mean " + ", ".join(hints) + "?"
    else:
        public = [c for c in candidates if not c.startswith("_")][:8]
        hint = f"`{info.name}` has: " + ", ".join(f"`{c}`" for c in public) if public else ""
    return finding(
        "WC105",
        Severity.ERROR,
        m,
        line,
        f"`{receiver}.{attr}`: `{info.name}` ({cls_mod.path}:{info.line}) has no member `{attr}`",
        hint,
        f"{cls}.{attr}",
    )


RULES = {
    "WC100": syntax_errors,
    "WC101": unresolved_imports,
    "WC102": unknown_packages,
    "WC103": unresolved_module_attributes,
    "WC104": undefined_names,
    "WC105": unknown_members,
}
