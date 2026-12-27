"""Interface contracts (WC2xx): calls must fit signatures, and changes must not strand callers."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain

from ..index import ProjectIndex, Ref, _signature_trusted
from ..model import CallSite, Finding, ImportRef, Module, ParamSpec, Severity, Symbol
from . import CheckContext, bound_spec, did_you_mean, finding, signature_hint


@dataclass
class Target:
    """A resolved callable and how a call site binds to it."""

    label: str  # human name, e.g. "create_user" or "UserRepo.get"
    spec: ParamSpec
    skip_first: bool
    mode: str  # "call" | "fields" | "dict" | "none"
    sym: Symbol | None
    fq: str  # identity used to match changed definitions


def _function_target(idx: ProjectIndex, ref: Ref) -> Target | None:
    mod = idx.resolve(ref.module)
    sym = mod.symbols.get(ref.qual) if mod else None
    if sym is None or sym.params is None or not _signature_trusted(sym):
        return None
    return Target(ref.qual, sym.params, False, "call", sym, ref.fq)


def _class_target(idx: ProjectIndex, ref: Ref) -> Target | None:
    got = idx.constructor_spec(ref.fq)
    if got is None:
        return None
    spec, mode = got
    mod, info = idx.class_info(ref.fq)  # type: ignore[misc]
    owner = idx.lookup_member_owner(ref.fq, "__init__") if mode == "init" else None
    sym = None
    if owner is not None:
        o_mod, o_info = idx.class_info(owner)  # type: ignore[misc]
        sym = o_mod.symbols.get(f"{o_info.name}.__init__")
    if mode == "init":
        return Target(info.name, spec, True, "call", sym, f"{owner}.__init__" if owner else ref.fq)
    return Target(info.name, spec, False, mode, mod.symbols.get(info.name), ref.fq)


def _method_target(idx: ProjectIndex, class_fq: str, name: str, via_instance: bool) -> Target | None:
    got = idx.method_spec(class_fq, name)
    if got is None:
        return None
    owner, spec, kind, sym = got
    if kind == "property":
        return None
    skip = kind == "class" or (kind == "instance" and via_instance)
    owner_name = owner.rsplit(".", 1)[-1]
    return Target(f"{owner_name}.{name}", spec, skip, "call", sym, f"{owner}.{name}")


def resolve_name_call(idx: ProjectIndex, m: Module, callee: str) -> Target | None:
    """What `callee(...)` calls, when it is a project callable with a trustworthy signature."""
    ref = idx.resolve_dotted(m, callee)
    if ref is None:
        return None
    if ref.kind == "function":
        return _function_target(idx, ref)
    if ref.kind == "class":
        return _class_target(idx, ref)
    if ref.kind == "method":
        class_fq = ref.fq.rsplit(".", 1)[0]
        return _method_target(idx, class_fq, ref.fq.rsplit(".", 1)[1], via_instance=False)
    return None


def bind_problem(target: Target, call: CallSite, spec: ParamSpec | None = None) -> str | None:
    """Why `call` cannot bind to `target` (optionally against another spec), or None."""
    spec = spec or target.spec
    if not call.checkable:
        return None
    if target.mode == "none":
        if call.nargs or call.kwnames:
            return "takes no arguments"
        return None
    if target.mode in ("fields", "dict"):
        unknown = [k for k in call.kwnames if k not in spec.positional and k not in spec.kwonly and not spec.varkw]
        if unknown:
            return f"has no field `{unknown[0]}`"
        if target.mode == "fields" and call.nargs > len(spec.positional):
            return f"takes at most {len(spec.positional)} positional argument(s) but {call.nargs} were given"
        return None
    return spec.bind_error(call.nargs, call.kwnames, skip_first=target.skip_first)


def _call_targets(ctx: CheckContext, m: Module) -> Iterator[tuple[CallSite, Target]]:
    idx = ctx.index
    for nc in m.name_calls:
        if not nc.call.checkable:
            continue
        target = resolve_name_call(idx, m, nc.callee)
        if target is not None:
            yield nc.call, target
    for acc in m.member_accesses:
        if acc.call is None or not acc.call.checkable:
            continue
        cls = idx.resolve_type(m, acc.type_expr)
        if cls is None:
            continue
        target = _method_target(idx, cls, acc.attr, via_instance=True)
        if target is not None:
            yield acc.call, target


def bad_calls(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: new calls to project callables with arguments they do not accept."""
    for m in ctx.changed_modules():
        for call, target in _call_targets(ctx, m):
            if not ctx.is_new_line(m, call.line):
                continue
            problem = bind_problem(target, call)
            if problem is None:
                continue
            hint = "Signature: " + signature_hint(target.label, _display_spec(target), target.sym)
            if "has no parameter" in problem or "has no field" in problem:
                bad = problem.split("`")[1]
                names = target.spec.positional[1 if target.skip_first else 0 :] + target.spec.kwonly
                close = did_you_mean(bad, names)
                if close:
                    hint = f"{close} {hint}"
            yield finding("WC201", Severity.ERROR, m, call.line, f"`{target.label}(...)` {problem}", hint, target.fq)


def _is_dataclasses_replace(m: Module, callee: str) -> bool:
    """`callee` names `dataclasses.replace` through this module's imports."""
    head, _, rest = callee.partition(".")
    for imp in m.imports:
        if imp.alias != head or imp.level:
            continue
        if imp.name is None:
            return f"{imp.module}.{rest}" == "dataclasses.replace"
        return not rest and (imp.module, imp.name) == ("dataclasses", "replace")
    return False


def _replace_calls(ctx: CheckContext, m: Module) -> Iterator[tuple[CallSite, str, str]]:
    """(call, class fq, label) for `dataclasses.replace(obj, ...)` and `obj._replace(...)` on a typed `obj`."""
    idx = ctx.index
    for nc in m.name_calls:
        if nc.arg_type and nc.call.checkable and _is_dataclasses_replace(m, nc.callee):
            cls = idx.resolve_type(m, nc.arg_type)
            if cls is not None:
                yield nc.call, cls, f"dataclasses.replace({cls.rsplit('.', 1)[-1]}, ...)"
    for acc in m.member_accesses:
        if acc.attr == "_replace" and acc.call is not None and acc.call.checkable:
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is not None and idx.lookup_member_owner(cls, "_replace") is None:  # not the class's own method
                yield acc.call, cls, f"{cls.rsplit('.', 1)[-1]}._replace(...)"


def bad_replace_calls(ctx: CheckContext) -> Iterator[Finding]:
    """WC201: `replace`/`_replace` with keywords that are not fields of a project dataclass or NamedTuple."""
    idx = ctx.index
    for m in ctx.changed_modules():
        for call, cls, label in _replace_calls(ctx, m):
            got = idx.constructor_spec(cls)
            if got is None or got[1] != "fields" or not ctx.is_new_line(m, call.line):
                continue
            names = got[0].positional + got[0].kwonly
            # `obj` may be a subclass here (`isinstance` in a branch), so its fields count too.
            unknown = [
                k
                for k in call.kwnames
                if k not in names and all(idx.class_has_member(d, k) is False for d in idx.descendants(cls))
            ]
            if not unknown:
                continue
            hint = f"Fields: {', '.join(names)}."
            if close := did_you_mean(unknown[0], names):
                hint = f"{close} {hint}"
            yield finding("WC201", Severity.ERROR, m, call.line, f"`{label}` has no field `{unknown[0]}`", hint, cls)


def _display_spec(target: Target) -> ParamSpec:
    return bound_spec(target.spec, target.skip_first)


def _changed_signatures(ctx: CheckContext) -> dict[str, tuple[ParamSpec, Symbol]]:
    """fq of every callable whose parameters changed -> (old spec, new symbol)."""
    out: dict[str, tuple[ParamSpec, Symbol]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None:
            continue
        for qual, sym in m.symbols.items():
            old = base.symbols.get(qual)
            if old is None or old.params is None or sym.params is None or old.params == sym.params:
                continue
            out[f"{m.name}.{qual}"] = (old.params, sym)
    return out


def _changed_properties(ctx: CheckContext) -> dict[str, tuple[Symbol, ParamSpec | None, str]]:
    """Only methods converted into a known non-callable property."""
    changed: dict[str, tuple[Symbol, ParamSpec | None, str]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if (base and base.parse_error) or "property" in m.top_bound or m.has_star_import:
            continue
        for cls, info in m.classes.items():
            if info.dynamic or "property" in info.own_members():
                continue
            old_info = base.classes.get(cls) if base else None
            for name, kind in info.method_kinds.items():
                if kind != "property":
                    continue
                old_kind = old_info.method_kinds.get(name, "") if old_info else ""
                # Newly introduced properties are a separate WC201 concern; WC202
                # detects changed method contracts, not pre-existing or new properties.
                if old_kind not in ("instance", "class", "static"):
                    continue
                sym = m.symbols.get(f"{cls}.{name}")
                if sym is None or not sym.property_value or name in info.class_attrs or name in info.instance_attrs:
                    continue
                if sym.property_value != "literal" and (
                    sym.property_value in m.top_bound or sym.property_value in info.own_members()
                ):
                    continue
                old_spec = old_info.methods.get(name) if old_info else None
                old_sym = base.symbols.get(f"{cls}.{name}")
                if old_spec is None or old_sym is None or not _signature_trusted(old_sym):
                    continue
                changed[f"{m.name}.{cls}.{name}"] = sym, old_spec, old_kind
    return changed


def _static_member_owner(idx: ProjectIndex, cls: str, name: str, kinds: tuple[str, ...]) -> str | None:
    """Resolve a member only through known, non-dynamic single inheritance."""
    seen: set[str] = set()
    owner = None
    while cls not in seen:
        seen.add(cls)
        entry = idx.class_info(cls)
        if entry is None:
            return None
        _, info = entry
        bases = idx.class_bases(cls)
        if info.dynamic or len(bases) > 1:
            return None
        if owner is None and name in info.own_members():
            if info.method_kinds.get(name) not in kinds or name in info.class_attrs or name in info.instance_attrs:
                return None
            owner = cls
        if not bases:
            return owner
        parent = bases[0]
        if parent is None or parent.kind != "class":
            return None
        cls = parent.fq
    return None


def _known_dispatch_owner(idx: ProjectIndex, cls: str, name: str, kinds: tuple[str, ...]) -> str | None:
    owner = _static_member_owner(idx, cls, name, kinds)
    if owner and all(_static_member_owner(idx, d, name, kinds) == owner for d in idx.descendants(cls)):
        return owner
    return None


def _property_calls(ctx: CheckContext) -> Iterator[Finding]:
    """Report calls to newly non-callable properties, leaving unknown dispatch alone."""
    changed = _changed_properties(ctx)
    if not changed:
        return
    idx = ctx.index
    wanted = {fq.rsplit(".", 1)[-1] for fq in changed}
    owners: dict[tuple[str, str], str | None] = {}
    for m in idx.every_module():
        if m.parse_error:
            continue
        for acc in m.member_accesses:
            if acc.attr not in wanted or acc.call is None or not acc.call.checkable:
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None:
                continue
            # A typed receiver can be a subclass; only report where dispatch is known.
            key = (cls, acc.attr)
            if key not in owners:
                owners[key] = _known_dispatch_owner(idx, cls, acc.attr, ("property",))
            owner = owners[key]
            fq = f"{owner}.{acc.attr}"
            if fq not in changed:
                continue
            sym, old_spec, old_kind = changed[fq]
            if not ctx.is_new_line(m, acc.call.line) and (
                old_spec is None
                or old_spec.bind_error(acc.call.nargs, acc.call.kwnames, skip_first=old_kind in ("instance", "class"))
                is not None
            ):
                continue
            label = sym.qualname
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                acc.call.line,
                f"`{label}` is now a property, not a callable method",
                f"Access `{label}` without parentheses (defined at {sym.path}:{sym.line}).",
                fq,
            )


_METHOD_KINDS = ("instance", "static", "class")


def _former_properties(ctx: CheckContext) -> dict[str, tuple[Symbol, bool]]:
    """Methods which were definitely ordinary properties in the base revision."""
    out: dict[str, tuple[Symbol, bool]] = {}
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if not base or base.parse_error or base.has_star_import or "property" in base.top_bound:
            continue
        for cls, info in m.classes.items():
            old_info = base.classes.get(cls)
            if not old_info or old_info.dynamic or info.dynamic or "property" in old_info.own_members():
                continue
            for name, kind in info.method_kinds.items():
                if kind not in _METHOD_KINDS or old_info.method_kinds.get(name) != "property":
                    continue
                old, sym = base.symbols.get(f"{cls}.{name}"), m.symbols.get(f"{cls}.{name}")
                if not old or old.decorators != ["property"] or not sym or not sym.params:
                    continue
                if (
                    not old.params
                    or old.params.bind_error(1, [])
                    or sym.decorators not in ([], ["classmethod"], ["staticmethod"])
                ):
                    continue
                if any(d in m.top_bound or d in info.own_members() or m.has_star_import for d in sym.decorators):
                    continue
                if (
                    name in old_info.class_attrs
                    or name in old_info.instance_attrs
                    or name in ctx.index.foreign_attr_stores
                ):
                    continue
                value = old.property_value
                non_callable = bool(value) and (
                    value == "literal" or value not in base.top_bound | old_info.own_members()
                )
                out[f"{m.name}.{cls}.{name}"] = sym, non_callable
    return out


def _before_property_change(ctx: CheckContext) -> ProjectIndex:
    """Resolve old receivers against the old classes/imports, reusing the modules already parsed."""
    idx = ctx.index
    before = ProjectIndex(root=idx.root, config=idx.config, source_roots=idx.source_roots)
    modules = {m.path: m for m in idx.every_module() if m.path not in ctx.base_modules}
    modules.update((m.path, m) for m in ctx.base_modules.values() if m is not None)
    for path, mod in sorted(modules.items()):
        if not mod.importable:
            before.scripts[path] = mod
        else:
            before.by_path[path] = mod
            existing = before.modules.get(mod.name)
            if existing is None or (existing.is_test and not mod.is_test):
                before.modules[mod.name] = mod
    return before


def _former_property_reads(ctx: CheckContext) -> Iterator[Finding]:
    changed = _former_properties(ctx)
    if not changed:
        return
    idx = ctx.index
    names = {fq.rsplit(".", 1)[-1] for fq in changed}
    owners: dict[tuple[str, str], str | None] = {}
    old_owners: dict[tuple[str, str], str | None] = {}
    before = _before_property_change(ctx)

    def old_owner(module: Module, typ: str, name: str) -> str | None:
        cls = before.resolve_type(module, typ)
        if cls is None:
            return None
        key = (cls, name)
        if key not in old_owners:
            old_owners[key] = _known_dispatch_owner(before, cls, name, ("property",))
        return old_owners[key]

    for m in idx.every_module():
        old = ctx.base_modules.get(m.path, m)
        if m.parse_error or not old or old.parse_error:
            continue
        # A read line can be unchanged even when a parameter annotation or import changed.
        # Ambiguous old receivers are safe only if *all* dispatch to the same old property.
        old_types: dict[tuple[str, str, str], set[str]] = {}
        if old is not m:
            for previous in old.member_accesses:
                if previous.attr in names and previous.value_use:
                    key = (previous.receiver, previous.attr, previous.value_use[0])
                    old_types.setdefault(key, set()).add(previous.type_expr)
        for acc in m.member_accesses:
            if acc.attr not in names or not acc.value_use:
                continue
            kind, start, end = acc.value_use
            if ctx.changes.touches(m.path, start, end):
                continue
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is None:
                continue
            if acc.type_expr.startswith("@class:") and any(
                "classmethod" in s.decorators and s.line <= acc.line <= s.end_line for s in m.symbols.values()
            ):
                continue  # cls.member accesses the class, not a property value on an instance
            key = (cls, acc.attr)
            if key not in owners:
                owners[key] = _known_dispatch_owner(idx, cls, acc.attr, _METHOD_KINDS)
            fq = f"{owners[key]}.{acc.attr}"
            if fq not in changed:
                continue
            types = old_types.get((acc.receiver, acc.attr, kind), set()) if old is not m else {acc.type_expr}
            if not types:
                continue
            if any(old_owner(old, typ, acc.attr) != owners[key] for typ in types):
                continue
            sym, non_callable = changed[fq]
            if kind == "result" and not non_callable:
                continue  # forwarding a callable (or an unknown value) can still be correct
            spec = bound_spec(sym.params, "staticmethod" not in sym.decorators)
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                acc.line,
                f"`{sym.qualname}` changed from a property to a method; this reads the method instead of its value",
                f"Call the method to obtain its value. New signature: {signature_hint(sym.qualname, spec, sym)}.",
                fq,
            )


def _swapped_arguments(target: Target, call: CallSite, old: ParamSpec) -> list[tuple[str, str]]:
    """(meant for, now goes to) for positional arguments that reordered parameters send elsewhere."""
    new = target.spec.positional
    common = set(old.positional) & set(new)
    if [n for n in old.positional if n in common] == [n for n in new if n in common]:
        return []  # same order: parameters were only renamed, added or removed
    start = 1 if target.skip_first else 0
    passed = zip(old.positional[start : start + call.nargs], new[start:], strict=False)
    moved = [(was, now) for was, now in passed if was != now and was in common]
    return moved if len(moved) >= 2 else []


def _swap_finding(m: Module, call: CallSite, target: Target, moved: list[tuple[str, str]], new_sym: Symbol) -> Finding:
    keywords = target.spec.positional[target.spec.posonly :]
    if all(was in keywords for was, _ in moved):
        fix = f"Pass them by keyword ({', '.join(f'`{was}=`' for was, _ in moved)}), or reorder the arguments."
    else:
        fix = "Reorder the arguments."
    return finding(
        "WC202",
        Severity.WARNING,
        m,
        call.line,
        f"this call to `{target.label}` passes arguments in the old order: "
        + ", ".join(f"the one for `{was}` now goes to `{now}`" for was, now in moved),
        f"{fix} New signature: {signature_hint(target.label, _display_spec(target), new_sym)}",
        target.fq,
    )


def broken_callers(ctx: CheckContext) -> Iterator[Finding]:
    """WC202: callers broken by a change of signature or a property/method conversion."""
    yield from _property_calls(ctx)
    yield from _former_property_reads(ctx)
    changed = _changed_signatures(ctx)
    if not changed:
        return
    wanted = {fq.rsplit(".", 1)[-1] for fq in changed} | {
        fq.rsplit(".", 2)[-2] for fq in changed if fq.endswith(".__init__")
    }
    idx = ctx.index
    for m in idx.every_module():
        if m.parse_error:
            continue
        for call, target in _call_targets_filtered(ctx, m, wanted):
            if target.fq not in changed or ctx.is_new_line(m, call.line):
                continue
            old_spec, new_sym = changed[target.fq]
            if bind_problem(target, call, old_spec) is not None:
                continue
            new_problem = bind_problem(target, call)
            if new_problem is None:
                # The call still fits. Unless its arguments were edited too, it may now mean something else.
                edited = any(ctx.is_new_line(m, n) for n in range(call.line + 1, call.end_line + 1))
                if not edited and (moved := _swapped_arguments(target, call, old_spec)):
                    yield _swap_finding(m, call, target, moved, new_sym)
                continue
            yield finding(
                "WC202",
                Severity.ERROR,
                m,
                call.line,
                f"this call to `{target.label}` no longer fits its changed signature: {new_problem}",
                f"Update this call, or keep the old parameters. New signature: "
                f"{signature_hint(target.label, _display_spec(target), new_sym)}",
                target.fq,
            )


def _call_targets_filtered(ctx: CheckContext, m: Module, names: set[str]) -> Iterator[tuple[CallSite, Target]]:
    idx = ctx.index
    for nc in m.name_calls:
        if nc.call.checkable and nc.callee.rsplit(".", 1)[-1] in names:
            target = resolve_name_call(idx, m, nc.callee)
            if target is not None:
                yield nc.call, target
    for acc in m.member_accesses:
        if acc.call is not None and acc.call.checkable and acc.attr in names:
            cls = idx.resolve_type(m, acc.type_expr)
            if cls is not None:
                target = _method_target(idx, cls, acc.attr, via_instance=True)
                if target is not None:
                    yield acc.call, target


# Code that uses these can define a name without spelling it out: `globals()[name] = ...`, `sys.modules[__name__]`.
_BINDS_BY_STRING = {"globals", "locals", "vars", "exec", "eval", "modules"}


def _removed_from_module_but_in_all(ctx: CheckContext) -> Iterator[Finding]:
    """Names a change takes out of a module whose `__all__` still lists them: `import *` fails."""
    for m in ctx.changed_modules():
        base = ctx.base_modules.get(m.path)
        if base is None or m.dunder_all_partial or _BINDS_BY_STRING & m.referenced_names:
            continue
        for name, line in m.dunder_all_lines.items():
            old = base.symbols.get(name)
            if (old is None and name not in base.top_bound) or ctx.index.module_binds(m, name) is not False:
                continue
            new_name = ctx.renamed_to(m.path, old) if old else ""
            what = f"renamed to `{new_name}`" if new_name else "removes"
            fix = f"List `{new_name}` instead" if new_name else f"Take `{name}` out of `__all__`, or put `{name}` back"
            yield finding(
                "WC203",
                Severity.ERROR,
                m,
                line,
                f"`__all__` lists `{name}`, which this change {what}",
                f"{fix}. `from {m.name} import *` fails until then.",
                f"{m.name}.{name}",
            )


def dangling_references(ctx: CheckContext) -> Iterator[Finding]:
    """WC203: removed or renamed symbols and modules that other code still uses."""
    yield from _removed_from_module_but_in_all(ctx)
    idx = ctx.index
    gone: dict[str, dict[str, str]] = {}  # module name -> {removed name: new name or ""}
    for path in ctx.changes.changed_files:
        m = idx.module_at(path)
        if m is None or m.parse_error or not m.importable:
            continue
        removed = {
            s.name: ctx.renamed_to(path, s)
            for s in ctx.removed_symbols(path)
            if "." not in s.qualname and idx.module_defines(m, s.name) is False
        }
        if removed:
            gone[m.name] = removed
    moved = _moved_modules(ctx)
    if not gone and not moved:
        return
    for m in idx.every_module():
        if m.parse_error:
            continue
        yield from _dangling_in_module(ctx, m, gone, moved)
    yield from _dangling_in_docs(ctx, gone, moved)


_FENCE = re.compile(r"^[ \t]*```(?:python|py)[^\n]*\n(.*?)^[ \t]*```", re.S | re.M | re.I)


def _dangling_in_docs(
    ctx: CheckContext, gone: dict[str, dict[str, str]], moved: dict[str, MovedModule]
) -> Iterator[Finding]:
    """Imports in README/docs Python blocks of names this change removes. Info only: guides show old names on purpose."""
    root = ctx.index.root
    docs = [root / "README.md", *sorted((root / "docs").glob("**/*.md"))]
    for doc in docs:
        try:
            text = doc.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = doc.relative_to(root).as_posix()
        for block in _FENCE.finditer(text):
            try:
                tree = ast.parse(block[1])
            except SyntaxError:
                continue  # not runnable Python (shell session, pseudo-code)
            first = text.count("\n", 0, block.start(1)) + 1
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom) or node.level or not node.module:
                    continue
                line = first + node.lineno - 1
                for alias in node.names:
                    new = gone.get(node.module, {}).get(alias.name)
                    if new is not None:
                        what = f"renamed to `{new}`" if new else "removes"
                        yield finding(
                            "WC203",
                            Severity.INFO,
                            rel,
                            line,
                            f"example imports `{node.module}.{alias.name}`, which this change {what}",
                            "Update the example, or ignore this if it shows the old name on purpose.",
                            f"{node.module}.{alias.name}",
                        )
                for dead in moved:
                    if node.module == dead or node.module.startswith(dead + "."):
                        yield finding(
                            "WC203",
                            Severity.INFO,
                            rel,
                            line,
                            f"example imports `{dead}`, which this change moves or deletes",
                            "Update the example, or ignore this if it shows the old name on purpose.",
                            dead,
                        )


@dataclass
class MovedModule:
    """A module the change deletes or renames."""

    old_path: str
    new_path: str  # "" when the file was deleted
    new_name: str  # where its code went: the renamed module, or a new module defining the name ("")


def _moved_modules(ctx: CheckContext) -> dict[str, MovedModule]:
    """Old module name -> what became of it, for every module the change deletes or renames away."""
    idx = ctx.index
    new_path_of = {old: new for new, old in ctx.changes.renamed_from.items()}
    out: dict[str, MovedModule] = {}
    for old_path in sorted(ctx.changes.removed_paths()):
        new_path = new_path_of.get(old_path, "")
        base = ctx.base_modules.get(new_path or old_path)
        if base is None or not base.importable or base.name in idx.modules:
            continue
        new_mod = idx.module_at(new_path) if new_path else None
        new_name = new_mod.name if new_mod is not None and new_mod.importable else ""
        out[base.name] = MovedModule(old_path, new_path, new_name)
    return out


def _new_home(ctx: CheckContext, name: str | None) -> str:
    """The one new module of the change that defines `name`, or ""."""
    if not name:
        return ""
    homes = [
        m.name
        for p in sorted(ctx.changes.new_files)
        if (m := ctx.index.module_at(p)) is not None and m.importable and not m.parse_error and name in m.top_bound
    ]
    return homes[0] if len(homes) == 1 else ""


def _redirected_import(imp: ImportRef, dead: str, new: str) -> str:
    """The import statement `imp` should become when module `dead` now lives at `new`."""
    if imp.name is None:
        target = new + imp.module[len(dead) :]
        return f"import {target}" + (f" as {imp.alias}" if imp.alias != imp.module else "")
    if imp.module == dead or imp.module.startswith(dead + "."):
        stmt = f"from {new + imp.module[len(dead) :]} import {imp.name}"
        return stmt + (f" as {imp.alias}" if imp.alias != imp.name else "")
    parent, _, last = new.rpartition(".")  # `from pkg import dead_module`
    stmt = f"from {parent} import {last}" if parent else f"import {last}"
    return stmt + (f" as {imp.alias}" if imp.alias != last else "")


def _moved_module_finding(ctx: CheckContext, m: Module, imp: ImportRef, dead: str, moved: MovedModule) -> Finding:
    new = moved.new_name or (_new_home(ctx, imp.name) if imp.module == dead else "")
    if moved.new_path:
        msg = f"imports `{dead}`, which this change renames to `{moved.new_name or moved.new_path}`"
    else:
        msg = f"imports `{dead}`, which this change deletes ({moved.old_path})"
    if new:
        verb = "was renamed to" if moved.new_path else "moved to"
        hint = f"`{dead}` {verb} `{new}`; change the import to `{_redirected_import(imp, dead, new)}`."
    else:
        hint = "Remove or redirect this import."
    return finding("WC203", Severity.ERROR, m, imp.line, msg, hint, dead)


def _dangling_in_module(
    ctx: CheckContext, m: Module, gone: dict[str, dict[str, str]], moved: dict[str, MovedModule]
) -> Iterator[Finding]:
    for imp in m.imports:
        if ctx.is_new_line(m, imp.line) or imp.in_try:
            continue
        full = f"{imp.module}.{imp.name}" if imp.name and imp.name != "*" else imp.module
        for dead, info in moved.items():
            if imp.module == dead or full == dead or imp.module.startswith(dead + "."):
                yield _moved_module_finding(ctx, m, imp, dead, info)
        removed = gone.get(imp.module, {})
        if imp.name and imp.name in removed:
            yield _dangling(m, imp.line, imp.module, imp.name, removed[imp.name])
    own = gone.get(m.name, {})
    aliases = {imp.alias: imp.module if imp.name is None else f"{imp.module}.{imp.name}" for imp in m.imports}
    reported: set[tuple[int, str]] = set()
    for ref in m.attr_refs:
        target = aliases.get(ref.base)
        if target not in gone or ref.attr not in gone[target] or ctx.is_new_line(m, ref.line):
            continue
        if (ref.line, ref.attr) not in reported:
            reported.add((ref.line, ref.attr))
            yield _dangling(m, ref.line, target, ref.attr, gone[target][ref.attr])
    if own:
        for use in m.name_loads:
            if use.name not in own or use.name in m.bound_names or ctx.is_new_line(m, use.line):
                continue
            if (use.line, use.name) not in reported:
                reported.add((use.line, use.name))
                yield _dangling(m, use.line, m.name, use.name, own[use.name])


def _dangling(m: Module, line: int, module: str, name: str, new_name: str) -> Finding:
    if new_name:
        msg = f"uses `{module}.{name}`, which this change renamed to `{new_name}`"
        hint = f"Use `{new_name}` here."
    else:
        msg = f"uses `{module}.{name}`, which this change removes"
        hint = "Update this reference, or keep the removed definition."
    return finding("WC203", Severity.ERROR, m, line, msg, hint, f"{module}.{name}")


RULES = {
    "WC201": lambda ctx: chain(bad_calls(ctx), bad_replace_calls(ctx)),
    "WC202": broken_callers,
    "WC203": dangling_references,
}
