"""Pure helpers that turn AST nodes into the facts the contract checks need.

Kept separate from the visitor in ``pyparse`` so each fact can be tested on its own:
parameter specs, annotation types, class membership, local receiver types, stub
bodies, test assertions and give-up markers.
"""

from __future__ import annotations

import ast
import re

from .model import CallSite, ClassInfo, ImportRef, ParamSpec

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

DATACLASS_DECORATORS = {
    "dataclass",
    "dataclasses.dataclass",
    "attr.s",
    "attr.attrs",
    "attrs.define",
    "attrs.frozen",
    "attrs.mutable",
    "attr.define",
    "attr.frozen",
    "define",
    "frozen",
    "mutable",
    "pydantic.dataclasses.dataclass",
}
ATTRS_DECORATORS = DATACLASS_DECORATORS - {"dataclass", "dataclasses.dataclass", "pydantic.dataclasses.dataclass"}
ATTRS_FIELD_CALLS = {"attr.ib", "attr.attrib", "attr.field", "attrs.field", "field"}
DATACLASS_FIELD_CALLS = {"field", "dataclasses.field"}
KW_ONLY_MARKERS = {"KW_ONLY", "dataclasses.KW_ONLY"}
TUPLE_LIKE_BASES = {"NamedTuple", "typing.NamedTuple", "TypedDict", "typing.TypedDict", "typing_extensions.TypedDict"}
# Class decorators that do not add attributes we cannot see.
HARMLESS_CLASS_DECORATORS = DATACLASS_DECORATORS | {
    "total_ordering",
    "functools.total_ordering",
    "unique",
    "enum.unique",
    "final",
    "typing.final",
    "runtime_checkable",
    "typing.runtime_checkable",
    "deprecated",
    "typing_extensions.deprecated",
    "warnings.deprecated",
}

_LINE_END = r"[^\w\n]*(?:\n|\Z)"


def _stand_in(kind: str, noun: str) -> str:
    """Pattern for words such as "dummy values" where they say that the code fakes something.

    The same words are normal in statistics, SQL and forms ("split the sample data"), so they only count when they
    are the whole comment, when the code returns or uses them, or when they are there "for now" or "for testing".
    """
    return (
        rf"(?:^\W*(?:just |some |for now,? )?{kind} {noun}(?={_LINE_END})"
        rf"|\b(?:return(?:s|ing)?|us(?:e|es|ing)|hard-?coded) (?:a |some )?{kind} {noun}\b"
        rf"|\b{kind} {noun} (?:for (?:now|testing|demo\w*)|until)\b)"
    )


_GIVE_UP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("TODO", re.compile(r"(?<![A-Za-z])(?:TODO|FIXME)(?![A-Za-z])", re.IGNORECASE)),
    ("XXX/HACK", re.compile(r"(?<![A-Za-z])(?:XXX|HACK)(?![A-Za-z])")),
    (
        "in a real implementation",
        re.compile(
            r"\bin a (?:real|production|full|complete|proper) "
            r"(?:implementation|app|application|system|scenario|world|project|environment|setting|codebase)\b",
            re.IGNORECASE,
        ),
    ),
    ("for simplicity", re.compile(r"\bfor (?:simplicity|brevity|the sake of simplicity)\b", re.IGNORECASE)),
    ("simplified", re.compile(r"\bsimplified (?:version|implementation|logic|example|approach)\b", re.IGNORECASE)),
    (
        "placeholder",
        re.compile(
            r"\b(?:this is (?:just |only )?a|as a|temporary|stub|dummy) place-?holder\b"
            r"|\bplace-?holder (?:implementation|logic|code|function|method|data|response|for now|until)\b"
            # "Placeholder shown in the search box" describes a feature, "Placeholder: ..." or "Placeholder for ..." a gap
            rf"|^\W*place-?holder(?:{_LINE_END}|\s*[:;,.(\u2013\u2014-]|\s+for\b(?! the| user)|\s+to be\b"
            r"|\s+(?:that|which) (?:always |just |only )?returns?\b)"
            r"|" + _stand_in("place-?holder", "values?"),
            re.IGNORECASE,
        ),
    ),
    (
        "mock data",
        re.compile(
            r"\b(?:mock|fake) (?:data|implementation|response|values?|results?)\b"
            r"|\b(?:dummy|sample) (?:implementation|response)\b"
            r"|" + _stand_in("(?:dummy|sample)", "(?:data|values?|results?)"),
            re.IGNORECASE,
        ),
    ),
    (
        "not implemented",
        # "501 Not Implemented" is the name of an HTTP status
        re.compile(
            r"\bnot yet implemented\b|\bnot implemented yet\b"
            r"|(?<!501 )(?<!501: )(?<!501 \()\bnot implemented\b(?!\W{1,3}501\b)",
            re.IGNORECASE,
        ),
    ),
    ("implement later", re.compile(r"\bimplement (?:this|me|later|here)\b", re.IGNORECASE)),
    (
        "you would implement",
        re.compile(
            r"\byou (?:would|will|should|may|might|can) (?:need to |want to )?(?:implement|replace|add|plug in)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "replace with real",
        re.compile(r"\breplace (?:this |it )?with (?:the |a |an |your )?(?:real|actual|proper)\b", re.IGNORECASE),
    ),
    ("hardcoded for now", re.compile(r"\bhard-?coded (?:for now|temporarily)\b", re.IGNORECASE)),
    (
        "existing code elided",
        re.compile(r"(?:\.\.\.|…)\s*\(?\s*(?:existing|rest of(?: the)?|remaining|other|previous) code", re.IGNORECASE),
    ),
    (
        "rest unchanged",
        re.compile(
            r"\brest of (?:the )?(?:code|file|function|implementation) (?:remains|stays|is) (?:the same|unchanged)\b",
            re.IGNORECASE,
        ),
    ),
]

SKIP_NAMES = ("skip", "skipif", "skipIf", "skipUnless", "xfail", "expectedFailure")
PYTEST_MODULE_SKIP = "module: pytest.skip"
SKIP_IN_IF = "if: "  # prefix of a skip in a test body that depends on a condition


def dotted(node: ast.AST | None) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = dotted(node.value)
        return f"{inner}.{node.attr}" if inner else ""
    return ""


def param_spec(args: ast.arguments) -> ParamSpec:
    positional = [a.arg for a in args.posonlyargs + args.args]
    n_defaults = len(args.defaults)
    kwonly = [a.arg for a in args.kwonlyargs]
    kwonly_required = [a.arg for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None]
    return ParamSpec(
        positional=positional,
        n_required=len(positional) - n_defaults,
        posonly=len(args.posonlyargs),
        kwonly=kwonly,
        kwonly_required=kwonly_required,
        vararg=args.vararg is not None,
        varkw=args.kwarg is not None,
    )


def annotation_type(node: ast.expr | None) -> str:
    """The single class an annotation names, as written, or "" when it is not one class."""
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            return annotation_type(ast.parse(node.value, mode="eval").body)
        except SyntaxError:
            return ""
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = dotted(node)
        return "" if name in ("None", "Any", "typing.Any", "object") else name
    if isinstance(node, ast.Subscript):
        head = dotted(node.value)
        if head in ("Optional", "typing.Optional"):
            return annotation_type(node.slice)
        if head in ("Annotated", "typing.Annotated", "typing_extensions.Annotated") and isinstance(
            node.slice, ast.Tuple
        ):
            return annotation_type(node.slice.elts[0]) if node.slice.elts else ""
        return ""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        left, right = node.left, node.right
        if isinstance(right, ast.Constant) and right.value is None:
            return annotation_type(left)
        if isinstance(left, ast.Constant) and left.value is None:
            return annotation_type(right)
    return ""


def constructor_type(value: ast.expr | None) -> str:
    """`Foo(...)` or `pkg.Foo(...)` → "Foo"/"pkg.Foo" when it looks like a class call.

    `DB(...)` may be a class or a constant; `ProjectIndex.resolve_type` keeps project classes only.
    """
    if isinstance(value, ast.Await):
        return ""
    if isinstance(value, ast.Call):
        name = dotted(value.func)
        last = name.rsplit(".", 1)[-1]
        if last[:1].isupper():
            return name
    return ""


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _agreed(types: list[str]) -> str:
    """The one type every entry names, or "" when they are empty, unknown or disagree."""
    return types[0] if types and types[0] and all(t == types[0] for t in types) else ""


def value_type(value: ast.expr | None, names: dict[str, str]) -> str:
    """The class of an assigned value: a class call, a typed name, or `a or B()` / `B() if c else a`.

    `names` gives the known types of plain names (e.g. annotated parameters). Branches
    that are the constant `None` are ignored; all other branches must name the same class.
    """
    if isinstance(value, ast.Name):
        return names.get(value.id, "")
    if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
        return _agreed([value_type(v, names) for v in value.values if not _is_none(v)])
    if isinstance(value, ast.IfExp):
        return _agreed([value_type(v, names) for v in (value.body, value.orelse) if not _is_none(v)])
    return constructor_type(value)


def call_site(node: ast.Call) -> CallSite:
    return CallSite(
        line=node.lineno,
        nargs=sum(1 for a in node.args if not isinstance(a, ast.Starred)),
        kwnames=[k.arg for k in node.keywords if k.arg],
        star=any(isinstance(a, ast.Starred) for a in node.args),
        kwstar=any(k.arg is None for k in node.keywords),
        end_line=node.end_lineno or node.lineno,
    )


def _strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


_STUB_TEXT_RE = re.compile(
    r"\bnot (?:yet )?implemented\b|\bto be implemented\b|\bimplement (?:this|me|later|here)\b", re.IGNORECASE
)
# "todo.txt", "My TODO list" and a status "TODO" are normal values, "TODO: call the gateway" is not.
_STUB_TAG_RE = re.compile(r"^\W*(?:TODO|FIXME)\s*[:(-]\s*\w")
_BARE_TAG_RE = re.compile(r"^\W*(?:TODO|FIXME)\W*$")
_HTTP_501_RE = re.compile(r"\b501\b")


def _str_literal(node: ast.expr | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _is_stub_text(text: str, bare_tag: bool = True) -> bool:
    if _STUB_TAG_RE.search(text) or bare_tag and _BARE_TAG_RE.search(text):
        return True
    # "501 Not Implemented" in any phrasing is an intentional HTTP status, not a stub.
    return bool(_STUB_TEXT_RE.search(text)) and not _HTTP_501_RE.search(text)


def _print_stub_text(call: ast.Call) -> str:
    if dotted(call.func) not in ("print", "builtins.print") or not call.args:
        return ""
    if any(isinstance(n, ast.Call) for kw in call.keywords for n in ast.walk(kw.value)):
        return ""
    parts: list[str] = []
    for arg in call.args:
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return ""
        parts.append(arg.value)
    return " ".join(parts)


def stub_kind(node: FunctionNode) -> str:
    """Non-empty when the function body is a placeholder."""
    body = _strip_docstring(node.body)
    if not body:
        return "docstring"
    if len(body) != 1:
        return ""
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return "pass"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
        return "ellipsis"
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        name = dotted(exc)
        if name in ("NotImplementedError", "builtins.NotImplementedError"):
            return "not-implemented"
        # `raise NotImplemented` is the same placeholder with a mistake in it (it raises a TypeError)
        if name in ("NotImplemented", "builtins.NotImplemented"):
            return "not-implemented-constant"
    if isinstance(stmt, ast.Return) and _is_stub_text(_str_literal(stmt.value), bare_tag=False):
        return "return-stub"
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call) and _is_stub_text(_print_stub_text(stmt.value)):
        return "print-stub"
    if (
        isinstance(stmt, ast.Assert)
        and isinstance(stmt.test, ast.Constant)
        and not stmt.test.value
        and _is_stub_text(_str_literal(stmt.msg))
    ):
        return "assert-stub"
    return ""


def _walk_own(nodes: list[ast.stmt]):
    """Walk statements without descending into nested functions, classes or lambdas."""
    stack: list[ast.AST] = list(reversed(nodes))
    while stack:
        node = stack.pop()
        yield node
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            stack.append(child)


def _unreachable_assertions(body: list[ast.stmt]) -> set[int]:
    """Nodes whose assertions never count: after a top-level return or inside a swallowed try/with."""
    ignored: set[int] = set()
    for i, stmt in enumerate(body):
        if isinstance(stmt, ast.Return):
            for later in body[i + 1 :]:
                ignored.update(id(n) for n in ast.walk(later))
            break
    for sub in _walk_own(body):
        swallowed = (isinstance(sub, ast.Try) and _catches_assertion_error(sub)) or (
            isinstance(sub, (ast.With, ast.AsyncWith)) and _suppresses_assertion_error(sub)
        )
        if not swallowed:
            continue
        for stmt in sub.body:
            ignored.update(id(n) for n in ast.walk(stmt))
    return ignored


def test_facts(node: FunctionNode) -> tuple[int, list[str]]:
    """(number of meaningful assertions, skip / xfail markers) for a test function.

    A skip in the body that only runs inside an `if` is marked as `if: pytest.skip`.
    """
    skips = []
    for deco in node.decorator_list:
        name = dotted(deco.func if isinstance(deco, ast.Call) else deco)
        if name.rsplit(".", 1)[-1] in SKIP_NAMES:
            skips.append(name)
    in_if = {
        id(sub)
        for branch in _walk_own(node.body)
        if isinstance(branch, ast.If) and not isinstance(branch.test, ast.Constant)  # `if True:` is no condition
        for sub in _walk_own(branch.body + branch.orelse)
    }
    ignored = _unreachable_assertions(node.body)
    asserts = 0
    for sub in _walk_own(node.body):
        if id(sub) in ignored:
            continue
        prefix = SKIP_IN_IF if id(sub) in in_if else ""
        if isinstance(sub, ast.Assert):
            test = sub.test
            if isinstance(test, ast.Constant) and bool(test.value):
                continue  # `assert True` proves nothing
            asserts += 1
        elif isinstance(sub, ast.Raise):
            exc = sub.exc.func if isinstance(sub.exc, ast.Call) else sub.exc
            name = dotted(exc)
            if name in ("unittest.SkipTest", "SkipTest"):
                skips.append(prefix + name)
        elif isinstance(sub, ast.Call):
            name = dotted(sub.func)
            last = name.rsplit(".", 1)[-1]
            if last in ("skip", "skipTest", "xfail"):
                skips.append(prefix + (name or last))
            elif last.startswith("assert") or last in ("raises", "warns", "fail", "expect"):
                asserts += 1
        elif isinstance(sub, ast.withitem):
            pass
    return asserts, skips


_CONTEXT_ASSERT_METHODS = {
    "assertRaises",
    "assertRaisesRegex",
    "assertWarns",
    "assertWarnsRegex",
    "assertLogs",
    "assertNoLogs",
}


def _monkeypatch_target(call: ast.Call) -> str:
    """Dotted string target of `monkeypatch.setattr("pkg.mod.func", value)`, or "" if dynamic/ambiguous."""
    if dotted(call.func) != "monkeypatch.setattr":
        return ""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return ""
    kw = {k.arg: k.value for k in call.keywords if k.arg is not None}
    if "name" in kw:
        return ""
    if "target" not in kw and ((len(call.args) == 2 and "value" not in kw) or (len(call.args) == 1 and "value" in kw)):
        target_node = call.args[0]
    elif not call.args and "target" in kw and "value" in kw:
        target_node = kw["target"]
    else:
        return ""
    if not (isinstance(target_node, ast.Constant) and isinstance(target_node.value, str)):
        return ""
    target = target_node.value
    parts = target.split(".")
    if len(parts) < 2 or not all(p.isidentifier() for p in parts):
        return ""
    return target


def _module_import_aliases(imports: list[ImportRef]) -> dict[str, str]:
    """Unique top-level non-star import bindings -> dotted target names."""
    seen: dict[str, set[str]] = {}
    for imp in imports:
        if imp.is_star or imp.in_function:
            continue
        if imp.name is None:
            seen.setdefault(imp.alias, set()).add(imp.module)
        elif imp.module:
            seen.setdefault(imp.alias, set()).add(f"{imp.module}.{imp.name}")
    return {alias: next(iter(targets)) for alias, targets in seen.items() if len(targets) == 1}


def _resolve_call_target(func: ast.expr, aliases: dict[str, str], shadowed: set[str]) -> str:
    """Resolve an attribute call callee using module aliases, or "" if bare/dynamic/shadowed.

    Bare calls (`save(1)` after `from app.store import save`) return "" because
    `monkeypatch.setattr("app.store.save", ...)` does not rebind a local name imported by value.
    """
    if not isinstance(func, ast.Attribute):
        return ""
    name = dotted(func)
    if not name:
        return ""
    parts = name.split(".")
    if parts[0] in shadowed:
        return ""
    for i in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:i])
        if prefix in aliases:
            return f"{aliases[prefix]}.{'.'.join(parts[i:])}"
    return name


def _unwrap_assert_subjects(node: ast.expr) -> list[ast.expr]:
    """Direct subject expressions of an assertion, without descending into call arguments."""
    if isinstance(node, ast.Await):
        return _unwrap_assert_subjects(node.value)
    if isinstance(node, ast.NamedExpr):
        return _unwrap_assert_subjects(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _unwrap_assert_subjects(node.operand)
    if isinstance(node, ast.BoolOp):
        out: list[ast.expr] = []
        for value in node.values:
            out.extend(_unwrap_assert_subjects(value))
        return out
    if isinstance(node, ast.Compare):
        out = _unwrap_assert_subjects(node.left)
        for comp in node.comparators:
            out.extend(_unwrap_assert_subjects(comp))
        return out
    return [node]


def _assigned_targets(stmts: list[ast.stmt]) -> set[str]:
    """Simple names written, deleted, bound or imported directly in `stmts`."""
    names: set[str] = set()
    for n in _walk_own(stmts):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            names.add(n.id)
        elif (
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            or isinstance(n, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar))
            and n.name
        ):
            names.add(n.name)
        elif isinstance(n, ast.MatchMapping) and n.rest:
            names.add(n.rest)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            for alias in n.names:
                if alias.name != "*":
                    names.add((alias.asname or alias.name).split(".")[0])
    return names


def _is_raises_context(node: ast.With | ast.AsyncWith) -> bool:
    for item in node.items:
        ctx = item.context_expr
        if isinstance(ctx, ast.Call):
            last = dotted(ctx.func).rsplit(".", 1)[-1]
            if last == "raises" or last.startswith("assertRaises"):
                return True
    return False


def _is_monkeypatch_context(node: ast.With | ast.AsyncWith) -> bool:
    return any(
        isinstance(item.context_expr, ast.Call) and dotted(item.context_expr.func) == "monkeypatch.context"
        for item in node.items
    )


def _check_subjects(
    subjects: list[ast.expr],
    patched: set[str],
    tainted: dict[str, set[str]],
    aliases: dict[str, str],
    shadowed: set[str],
    hits: set[str],
) -> None:
    if not patched:
        return
    for subj in subjects:
        if isinstance(subj, ast.Call):
            target = _resolve_call_target(subj.func, aliases, shadowed)
            if target in patched:
                hits.add(target)
        elif isinstance(subj, ast.Name) and subj.id in tainted:
            hits.update(tainted[subj.id] & patched)


def _invalidate_names(
    names: set[str], tainted: dict[str, set[str]], aliases: dict[str, str], shadowed: set[str]
) -> None:
    for name in names:
        tainted.pop(name, None)
        aliases.pop(name, None)
        shadowed.add(name)


def patched_self_calls(
    node: FunctionNode, module_imports: list[ImportRef] | None = None, module_shadowed: set[str] | None = None
) -> list[str]:
    """Dotted targets that a test monkeypatches with `monkeypatch.setattr` and asserts directly on.

    Tracks statements sequentially without descending into nested functions, classes or lambdas.
    Patches inside branches or `with monkeypatch.context()` stay scoped to that block, and
    `monkeypatch.undo()` clears active patches. Ordinary dependency mocks stay silent because
    only exact direct assertion subjects are checked.
    """
    base_aliases = _module_import_aliases(module_imports or [])
    base_shadowed = set(module_shadowed or ()) | {
        arg.arg
        for arg in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            node.args.vararg,
            node.args.kwarg,
        )
        if arg is not None
    }
    for name in base_shadowed:
        base_aliases.pop(name, None)
    ignored = _unreachable_assertions(node.body)
    hits: set[str] = set()

    def bind_import(
        stmt: ast.Import | ast.ImportFrom, aliases: dict[str, str], shadowed: set[str], tainted: dict[str, set[str]]
    ) -> None:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.level > 0 or not stmt.module:
                for alias in stmt.names:
                    if alias.name == "*":
                        aliases.clear()
                    else:
                        _invalidate_names({(alias.asname or alias.name).split(".")[0]}, tainted, aliases, shadowed)
                return
            for alias in stmt.names:
                if alias.name == "*":
                    aliases.clear()
                    continue
                local = alias.asname or alias.name
                aliases[local] = f"{stmt.module}.{alias.name}"
                shadowed.discard(local)
                tainted.pop(local, None)
        else:
            for alias in stmt.names:
                local = alias.asname or alias.name
                aliases[local] = alias.name
                shadowed.discard(local.split(".")[0])
                tainted.pop(local.split(".")[0], None)

    def walk_block(
        stmts: list[ast.stmt],
        patched: set[str],
        tainted: dict[str, set[str]],
        aliases: dict[str, str],
        shadowed: set[str],
        in_raises: bool = False,
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.Assert):
                if id(stmt) not in ignored:
                    _check_subjects(_unwrap_assert_subjects(stmt.test), patched, tainted, aliases, shadowed, hits)
            elif isinstance(stmt, ast.Expr):
                val = stmt.value
                if isinstance(val, ast.Call):
                    func_name = dotted(val.func)
                    if func_name == "monkeypatch.undo":
                        patched.clear()
                        tainted.clear()
                    elif not in_raises and (target := _monkeypatch_target(val)):
                        patched.add(target)
                    elif id(val) not in ignored:
                        last = func_name.rsplit(".", 1)[-1]
                        if last.startswith("assert") and last not in _CONTEXT_ASSERT_METHODS:
                            args = list(val.args) + [kw.value for kw in val.keywords if kw.arg != "msg"]
                            subjects: list[ast.expr] = []
                            for arg in args:
                                subjects.extend(_unwrap_assert_subjects(arg))
                            _check_subjects(subjects, patched, tainted, aliases, shadowed, hits)
                        elif in_raises:
                            _check_subjects(_unwrap_assert_subjects(val), patched, tainted, aliases, shadowed, hits)
                elif in_raises and isinstance(val, ast.Await) and id(val) not in ignored:
                    _check_subjects(_unwrap_assert_subjects(val), patched, tainted, aliases, shadowed, hits)
            elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                if isinstance(stmt, ast.Assign):
                    targets, value = stmt.targets, stmt.value
                else:
                    targets, value = [stmt.target], stmt.value
                if value is not None:
                    rhs = value.value if isinstance(value, ast.Await) else value
                    if in_raises and isinstance(rhs, ast.Call) and id(value) not in ignored:
                        _check_subjects(_unwrap_assert_subjects(rhs), patched, tainted, aliases, shadowed, hits)
                    if len(targets) == 1 and isinstance(targets[0], ast.Name):
                        lhs = targets[0].id
                        new_taint: set[str] | None = None
                        if isinstance(rhs, ast.Call):
                            target = _resolve_call_target(rhs.func, aliases, shadowed)
                            if target in patched:
                                new_taint = {target}
                        _invalidate_names({lhs}, tainted, aliases, shadowed)
                        if new_taint:
                            tainted[lhs] = new_taint
                    else:
                        written = {
                            n.id
                            for t in targets
                            for n in ast.walk(t)
                            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                        }
                        _invalidate_names(written, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.AugAssign):
                if isinstance(stmt.target, ast.Name):
                    _invalidate_names({stmt.target.id}, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.Delete):
                written = {
                    n.id
                    for t in stmt.targets
                    for n in ast.walk(t)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Del)
                }
                _invalidate_names(written, tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
                bind_import(stmt, aliases, shadowed, tainted)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                _invalidate_names({stmt.name}, tainted, aliases, shadowed)
            elif isinstance(stmt, ast.If):
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                bound = {
                    n.id for n in ast.walk(stmt.target) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
                body_tainted = dict(tainted)
                body_aliases = dict(aliases)
                body_shadowed = set(shadowed)
                _invalidate_names(bound, body_tainted, body_aliases, body_shadowed)
                walk_block(stmt.body, set(patched), body_tainted, body_aliases, body_shadowed, in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(bound | _assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, ast.While):
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(stmt.body + stmt.orelse), tainted, aliases, shadowed)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                bound = {
                    n.id
                    for item in stmt.items
                    if item.optional_vars is not None
                    for n in ast.walk(item.optional_vars)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
                child_raises = in_raises or _is_raises_context(stmt)
                if _is_monkeypatch_context(stmt) or child_raises != in_raises:
                    child_tainted = dict(tainted)
                    child_aliases = dict(aliases)
                    child_shadowed = set(shadowed)
                    _invalidate_names(bound, child_tainted, child_aliases, child_shadowed)
                    walk_block(stmt.body, set(patched), child_tainted, child_aliases, child_shadowed, child_raises)
                    _invalidate_names(bound | _assigned_targets(stmt.body), tainted, aliases, shadowed)
                else:
                    _invalidate_names(bound, tainted, aliases, shadowed)
                    walk_block(stmt.body, patched, tainted, aliases, shadowed, in_raises)
            elif isinstance(stmt, (ast.Try, ast.TryStar)):
                all_stmts = list(stmt.body) + list(stmt.orelse) + list(stmt.finalbody)
                walk_block(stmt.body, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                for handler in stmt.handlers:
                    all_stmts.extend(handler.body)
                    h_tainted = dict(tainted)
                    h_aliases = dict(aliases)
                    h_shadowed = set(shadowed)
                    if handler.name:
                        _invalidate_names({handler.name}, h_tainted, h_aliases, h_shadowed)
                    walk_block(handler.body, set(patched), h_tainted, h_aliases, h_shadowed, in_raises)
                walk_block(stmt.orelse, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                walk_block(stmt.finalbody, set(patched), dict(tainted), dict(aliases), set(shadowed), in_raises)
                _invalidate_names(_assigned_targets(all_stmts), tainted, aliases, shadowed)
            elif isinstance(stmt, ast.Match):
                all_case_stmts: list[ast.stmt] = []
                for case in stmt.cases:
                    all_case_stmts.extend(case.body)
                    pbound = {
                        n.name for n in ast.walk(case.pattern) if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name
                    } | {n.rest for n in ast.walk(case.pattern) if isinstance(n, ast.MatchMapping) and n.rest}
                    c_tainted = dict(tainted)
                    c_aliases = dict(aliases)
                    c_shadowed = set(shadowed)
                    _invalidate_names(pbound, c_tainted, c_aliases, c_shadowed)
                    walk_block(case.body, set(patched), c_tainted, c_aliases, c_shadowed, in_raises)
                    _invalidate_names(pbound, tainted, aliases, shadowed)
                _invalidate_names(_assigned_targets(all_case_stmts), tainted, aliases, shadowed)

    walk_block(node.body, set(), {}, base_aliases, base_shadowed)
    return sorted(hits)


def property_value(node: FunctionNode) -> str:
    """A plain property getter that returns a known non-callable value, or an unknown empty string."""
    if not isinstance(node, ast.FunctionDef) or len(node.decorator_list) != 1:
        return ""
    if not isinstance(node.decorator_list[0], ast.Name) or node.decorator_list[0].id != "property":
        return ""
    if node.returns is not None:
        ann = annotation_type(node.returns)
        # Unknown annotations (including Callable, aliases, Any and object) are not proof.
        return ann if ann in {"int", "float", "bool", "str", "bytes", "complex", "list", "tuple", "dict", "set"} else ""
    body = node.body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    # Only a single unconditional literal return; do not guess about arbitrary expressions.
    if len(body) == 1 and isinstance(body[0], ast.Return):
        value = body[0].value
        if value is None or isinstance(value, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set)):
            return "literal"
    return ""


def class_info(node: ast.ClassDef) -> ClassInfo:
    """Collect every member a class visibly defines, and whether that list can be trusted."""
    info = ClassInfo(
        name=node.name,
        line=node.lineno,
        bases=[dotted(b) or "?" for b in node.bases],
        decorators=[dotted(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list],
    )
    if any(k.arg == "metaclass" for k in node.keywords):
        info.dynamic = True
    if any(d not in HARMLESS_CLASS_DECORATORS for d in info.decorators):
        info.dynamic = True
    info.dataclass_like = any(d in DATACLASS_DECORATORS for d in info.decorators) or any(
        b in TUPLE_LIKE_BASES for b in info.bases
    )
    is_attrs = any(d in ATTRS_DECORATORS for d in info.decorators)
    class_kw_only = _decorator_kw_only(node)
    if is_attrs and class_kw_only is not False:
        info.kw_only_unknown = True  # whether attrs applies it to inherited fields too depends on the version
    after_kw_only_marker = False
    candidates: dict[str, set[str]] = {}  # attribute -> types of the values assigned to it
    declared: dict[str, set[str]] = {}  # attribute -> annotated types (class body or `self.x: T`)

    for stmt in node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decos = {dotted(d.func if isinstance(d, ast.Call) else d) for d in stmt.decorator_list}
            if "staticmethod" in decos:
                kind = "static"
            elif "classmethod" in decos:
                kind = "class"
            elif (
                "property" in decos
                or "cached_property" in decos
                or "functools.cached_property" in decos
                or any(d.endswith((".setter", ".getter", ".deleter")) for d in decos)
            ):
                kind = "property"
            else:
                kind = "instance"
            if stmt.name in info.methods and info.method_kinds.get(stmt.name) == "property":
                kind = "property"
            info.methods[stmt.name] = param_spec(stmt.args)
            info.method_kinds[stmt.name] = kind
            if decos == {"property"}:
                info.read_only.add(stmt.name)
            elif not decos & {f"{stmt.name}.getter", f"{stmt.name}.deleter"}:
                info.read_only.discard(stmt.name)  # a setter, or a new definition of the name
            _collect_self_stores(stmt, info, candidates, declared)
        elif isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        info.class_attrs.add(n.id)
                        if n.id == "__slots__":
                            info.instance_attrs.update(_string_elts(stmt.value))
            # `x = attr.ib()` is a field even without an annotation
            if (
                is_attrs
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and isinstance(stmt.value, ast.Call)
                and dotted(stmt.value.func) in ATTRS_FIELD_CALLS
            ):
                _add_attrs_field(info, stmt.targets[0].id, stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            name = stmt.target.id
            info.class_attrs.add(name)
            ann = dotted(stmt.annotation.value) if isinstance(stmt.annotation, ast.Subscript) else ""
            if ann in ("ClassVar", "typing.ClassVar"):
                pass
            elif is_attrs:
                _add_attrs_field(info, name, stmt.value)
            elif dotted(stmt.annotation) in KW_ONLY_MARKERS:  # dataclass `_: KW_ONLY` is a marker, not a field
                after_kw_only_marker = True
            else:
                _add_field(info, name, stmt.value, True if after_kw_only_marker else class_kw_only)
            declared.setdefault(name, set()).add(annotation_type(stmt.annotation))
        elif isinstance(stmt, ast.ClassDef):
            info.class_attrs.add(stmt.name)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                info.class_attrs.add((alias.asname or alias.name).split(".")[0])
        else:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    info.class_attrs.add(n.id)
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    info.read_only.discard(n.name)  # under `if` or `try`, this may be the setter
    if "__getattr__" in info.methods or "__getattribute__" in info.methods:
        info.dynamic = True
    info.attr_types = attribute_types(declared, candidates)
    frozen = any(d in ("frozen", "attr.frozen", "attrs.frozen") for d in info.decorators) or any(
        isinstance(d, ast.Call)
        and dotted(d.func) in DATACLASS_DECORATORS
        and _flag(d, DATACLASS_DECORATORS, "frozen", False)
        for d in node.decorator_list
    )
    if frozen or any(b in ("NamedTuple", "typing.NamedTuple") for b in info.bases):
        info.frozen_fields = set(info.fields)
    return info


def _flag(value: ast.expr | None, calls: set[str], flag: str, default: bool | None) -> bool | None:
    """The literal bool `flag=` of a `calls(...)` value, `default` when it is not given, None when it cannot be told."""
    if not (isinstance(value, ast.Call) and dotted(value.func) in calls):
        return default
    for k in value.keywords:
        if k.arg is None:  # `**opts` may carry the flag
            return None
        if k.arg == flag:
            ok = isinstance(k.value, ast.Constant) and isinstance(k.value.value, bool)
            return k.value.value if ok else None
    return default


def _in_init(value: ast.expr | None, calls: set[str]) -> bool | None:
    """Whether a field is an `__init__` parameter: False for `init=False`, None when it cannot be told."""
    return _flag(value, calls, "init", True)


def _decorator_kw_only(node: ast.ClassDef) -> bool | None:
    """`kw_only=` of a dataclass or attrs decorator."""
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and dotted(d.func) in DATACLASS_DECORATORS:
            return _flag(d, DATACLASS_DECORATORS, "kw_only", False)
    return False


def _note_kw_only(info: ClassInfo, name: str, kw_only: bool | None) -> None:
    if kw_only is None:
        info.kw_only_unknown = True
    elif kw_only:
        info.kw_only.append(name)


def _add_field(info: ClassInfo, name: str, value: ast.expr | None, kw_only: bool | None) -> None:
    in_init = _in_init(value, DATACLASS_FIELD_CALLS)
    if in_init is False:
        return
    info.fields.append(name)
    if in_init is None:
        info.init_names[name] = ""
    _note_kw_only(info, name, _flag(value, DATACLASS_FIELD_CALLS, "kw_only", kw_only))  # the field's own wins


def _add_attrs_field(info: ClassInfo, name: str, value: ast.expr | None) -> None:
    """attrs names the `__init__` parameter after the field minus its leading underscores, unless `alias=` is given."""
    in_init = _in_init(value, ATTRS_FIELD_CALLS)
    if in_init is False:
        return
    info.fields.append(name)
    init_name = name.lstrip("_")
    if isinstance(value, ast.Call) and dotted(value.func) in ATTRS_FIELD_CALLS:
        for k in value.keywords:
            if k.arg is None:  # `**opts` may carry an alias
                init_name = ""
            elif k.arg == "alias":
                ok = isinstance(k.value, ast.Constant) and isinstance(k.value.value, str)
                init_name = k.value.value if ok else ""
    if in_init is None:
        init_name = ""
    if init_name != name:
        info.init_names[name] = init_name  # "" = unknown
    _note_kw_only(info, name, _flag(value, ATTRS_FIELD_CALLS, "kw_only", False))


def attribute_types(declared: dict[str, set[str]], assigned: dict[str, set[str]]) -> dict[str, str]:
    """Attribute -> class, when the declarations and assignments name one class.

    A declaration (`dep: Mailer`) types the attribute even when the value assigned to it
    is untyped (`self.dep = dep`); an assignment of another known class makes it unknown.
    """
    out: dict[str, str] = {}
    for attr in set(declared) | set(assigned):
        types = declared.get(attr) or assigned.get(attr, set())
        if len(types) != 1 or not (only := next(iter(types))):
            continue
        if attr in declared and assigned.get(attr, set()) - {"", only}:
            continue
        out[attr] = only
    return out


def _string_elts(value: ast.expr) -> set[str]:
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return {e.value for e in value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return {value.value}
    return set()


def _collect_self_stores(
    func: FunctionNode, info: ClassInfo, candidates: dict[str, set[str]], declared: dict[str, set[str]]
) -> None:
    params = func.args.posonlyargs + func.args.args
    if not params:
        return
    decos = {dotted(d) for d in func.decorator_list}
    if "staticmethod" in decos:
        return
    me = params[0].arg
    param_types = {a.arg: annotation_type(a.annotation) for a in params + func.args.kwonlyargs}
    for sub in ast.walk(func):
        if isinstance(sub, ast.Call):
            name = dotted(sub.func)
            if name in ("setattr", "vars", "object.__setattr__") and sub.args and dotted(sub.args[0]) == me:
                info.dynamic = True
        elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name) and sub.value.id == me:
            if sub.attr == "__dict__":
                info.dynamic = True
            if isinstance(sub.ctx, (ast.Store, ast.Del)):
                info.instance_attrs.add(sub.attr)
        if isinstance(sub, ast.Assign):
            for t in sub.targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == me:
                    candidates.setdefault(t.attr, set()).add(value_type(sub.value, param_types))
        elif isinstance(sub, ast.AnnAssign):
            t = sub.target
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == me:
                declared.setdefault(t.attr, set()).add(annotation_type(sub.annotation))


def local_types(func: FunctionNode | None, body: list[ast.stmt], self_type: str = "") -> dict[str, str]:
    """Receiver types for names bound in one scope. "" marks a name whose type is unknown.

    A name gets a type only when every binding in the scope agrees: an annotation, or
    an assignment from a class call. Anything else (loops, tuple unpacking, other calls)
    makes it unknown, so the checks stay silent about it.
    """
    seen: dict[str, set[str]] = {}

    def bind(name: str, typ: str) -> None:
        seen.setdefault(name, set()).add(typ)

    param_types: dict[str, str] = {}
    if func is not None:
        params = func.args.posonlyargs + func.args.args
        decos = {dotted(d) for d in func.decorator_list}
        for i, a in enumerate(params + func.args.kwonlyargs):
            if i == 0 and self_type and "staticmethod" not in decos and a in params:
                bind(a.arg, self_type)
            else:
                param_types[a.arg] = annotation_type(a.annotation)
                bind(a.arg, param_types[a.arg])
        for extra in (func.args.vararg, func.args.kwarg):
            if extra is not None:
                bind(extra.arg, "")
    for node in _walk_own(body):
        if isinstance(node, ast.Assign):
            # A bare alias (`x = dep`) stays unknown: `dep` may be rebound before it.
            typ = "" if isinstance(node.value, ast.Name) else value_type(node.value, param_types)
            for t in node.targets:
                if isinstance(t, ast.Name):
                    bind(t.id, typ)
                else:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                            bind(n.id, "")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            bind(node.target.id, annotation_type(node.annotation))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name):
                    bind(n.id, "")
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            for n in ast.walk(node.optional_vars):
                if isinstance(n, ast.Name):
                    bind(n.id, "")
        elif isinstance(node, ast.NamedExpr):
            bind(node.target.id, constructor_type(node.value))
        elif isinstance(node, (ast.AugAssign,)) and isinstance(node.target, ast.Name):
            bind(node.target.id, "")
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bind(node.name, "")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bind((alias.asname or alias.name).split(".")[0], "")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for n in node.names:
                bind(n, "")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bind(node.name, "")
    return {name: (next(iter(types)) if len(types) == 1 else "") for name, types in seen.items()}


def give_up_markers(text: str) -> list[str]:
    return [label for label, rx in _GIVE_UP_PATTERNS if rx.search(text)]


def give_up_matches(text: str) -> list[tuple[str, int]]:
    """(label, offset of the first match) for every give-up pattern found in `text`."""
    out = []
    for label, rx in _GIVE_UP_PATTERNS:
        m = rx.search(text)
        if m:
            out.append((label, m.start()))
    return out


def excerpt(text: str, limit: int = 80) -> str:
    """One line of source, whitespace-collapsed and trimmed to `limit` characters."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3].rstrip() + "..."


def guarded_members(nodes: list[ast.stmt]) -> set[tuple[str, str]]:
    """(receiver, attribute) pairs probed with `hasattr(x, "a")` or `getattr(x, "a", default)`.

    Code that probes for an attribute expects it may be missing, so accesses to it on
    the same receiver are unknown rather than wrong.
    """
    out: set[tuple[str, str]] = set()
    for nodes_root in nodes:
        for node in ast.walk(nodes_root):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or len(node.args) < 2:
                continue
            if node.func.id == "hasattr" or (node.func.id == "getattr" and len(node.args) >= 3):
                attr = node.args[1]
                if isinstance(attr, ast.Constant) and isinstance(attr.value, str):
                    receiver = dotted(node.args[0])
                    if receiver:
                        out.add((receiver, attr.value))
    return out


def _names_exception(node: ast.expr | None, names: set[str]) -> bool:
    elts = node.elts if isinstance(node, ast.Tuple) else [node]
    return any(dotted(e).rsplit(".", 1)[-1] in names for e in elts if e is not None)


def _names_attribute_error(node: ast.expr | None) -> bool:
    return _names_exception(node, {"AttributeError"})


_ASSERTION_ERRORS = {"AssertionError", "Exception", "BaseException"}


def _catches_assertion_error(node: ast.Try) -> bool:
    """A `try` whose handlers swallow a failed assertion (bare `except`, AssertionError, Exception...)."""
    for h in node.handlers:
        if h.type is None or _names_exception(h.type, _ASSERTION_ERRORS):
            return not any(
                isinstance(n, ast.Raise) or (isinstance(n, ast.Call) and dotted(n.func).rsplit(".", 1)[-1] == "fail")
                for n in _walk_own(h.body)
            )
    return False


def _suppresses_assertion_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with contextlib.suppress(AssertionError):` hides a failed assertion."""
    for item in node.items:
        call = item.context_expr
        if (
            isinstance(call, ast.Call)
            and dotted(call.func).rsplit(".", 1)[-1] == "suppress"
            and any(_names_exception(arg, _ASSERTION_ERRORS) for arg in call.args)
        ):
            return True
    return False


def catches_attribute_error(node: ast.Try) -> bool:
    """A `try` whose handlers catch AttributeError explicitly or with a bare `except:`."""
    return any(h.type is None or _names_attribute_error(h.type) for h in node.handlers)


_EXPECTS_RE = re.compile(r"suppress$|raises$|assertRaises")
_CALL_ERRORS = {"TypeError", "Exception", "BaseException"}


def expects_call_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(TypeError):` / `with self.assertRaises*(TypeError, ...):`.

    A test that asserts a call fails with TypeError makes a bad call on purpose.
    """
    return _expects_raise(node, _CALL_ERRORS)


def expects_attribute_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(AttributeError):` and friends: a test makes a bad assignment on purpose."""
    return _expects_raise(node, {"AttributeError", "Exception", "BaseException"})


def _expects_raise(node: ast.With | ast.AsyncWith, errors: set[str]) -> bool:
    for item in node.items:
        call = item.context_expr
        if not isinstance(call, ast.Call) or not call.args:
            continue
        name = dotted(call.func).rsplit(".", 1)[-1]
        if name != "raises" and not name.startswith("assertRaises"):
            continue
        first = call.args[0]
        elts = first.elts if isinstance(first, ast.Tuple) else [first]
        if any(dotted(e).rsplit(".", 1)[-1] in errors for e in elts):
            return True
    return False


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def expects_import_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with pytest.raises(ImportError):`, `assertRaises(...)` or `suppress(...)`: the import may fail on purpose."""
    for item in node.items:
        call = item.context_expr
        if not isinstance(call, ast.Call):
            continue
        if not dotted(call.func).rsplit(".", 1)[-1].startswith(("raises", "assertRaises", "suppress")):
            continue
        for arg in call.args:
            elts = arg.elts if isinstance(arg, ast.Tuple) else [arg]
            if any(dotted(e).rsplit(".", 1)[-1] in _IMPORT_ERRORS for e in elts):
                return True
    return False


def suppresses_attribute_error(node: ast.With | ast.AsyncWith) -> bool:
    """`with contextlib.suppress(AttributeError):` and friends."""
    for item in node.items:
        call = item.context_expr
        if (
            isinstance(call, ast.Call)
            and dotted(call.func).rsplit(".", 1)[-1] == "suppress"
            and any(_names_attribute_error(a) for a in call.args)
        ):
            return True
    return False


def expects_name_error(node: ast.Try | ast.With | ast.AsyncWith) -> bool:
    """Code that asks whether a name exists: `except NameError`, `suppress(NameError)`, `raises(NameError)`."""
    if not isinstance(node, (ast.With, ast.AsyncWith)):
        caught = [h.type for h in node.handlers]
    else:
        calls = [i.context_expr for i in node.items if isinstance(i.context_expr, ast.Call)]
        caught = [a for c in calls if _EXPECTS_RE.match(dotted(c.func).rsplit(".", 1)[-1]) for a in c.args]
    return any(
        t is None or any(dotted(e) == "NameError" for e in (t.elts if isinstance(t, ast.Tuple) else [t]))
        for t in caught
    )


def pytestmark_skips(body: list[ast.stmt]) -> list[str]:
    """Skip / xfail marks applied to every test in a module or class body via `pytestmark = ...`."""
    out: list[str] = []
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            continue
        marks = value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        for mark in marks:
            name = dotted(mark.func if isinstance(mark, ast.Call) else mark)
            if name.rsplit(".", 1)[-1] in SKIP_NAMES:
                out.append(f"pytestmark: {name}")
    return out


def _module_skip_callee(stmt: ast.stmt) -> str:
    """A direct module-level call with an explicit, unambiguous allow_module_level=True."""
    if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
        return ""
    call = stmt.value
    names = [kw.arg for kw in call.keywords]
    if (
        set(names) - {"reason", "allow_module_level"}
        or len(names) != len(set(names))
        or len(call.args) + ("reason" in names) > 1
        or any(isinstance(arg, ast.Starred) for arg in call.args)
    ):
        return ""
    reason = call.args[0] if call.args else next((kw.value for kw in call.keywords if kw.arg == "reason"), None)
    if isinstance(reason, ast.Constant) and reason.value is not None and not isinstance(reason.value, str):
        return ""  # pytest rejects these literals rather than skipping the module
    if isinstance(reason, ast.UnaryOp) and (isinstance(reason.op, ast.Not) or isinstance(reason.operand, ast.Constant)):
        return ""
    if isinstance(
        reason, (ast.List, ast.Tuple, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp, ast.GeneratorExp)
    ):
        return ""
    for kw in call.keywords:
        if kw.arg == "allow_module_level" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return dotted(call.func)
    return ""


def _pytest_namespace(node: ast.AST, aliases: dict[str, str]) -> bool:
    """An explicit reference to an imported pytest module's attribute dictionary."""
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        return aliases.get(dotted(node.value)) == "pytest"
    return (
        isinstance(node, ast.Call)
        and dotted(node.func) == "vars"
        and len(node.args) == 1
        and not node.keywords
        and aliases.get(dotted(node.args[0])) == "pytest"
    )


def pytest_module_skip(body: list[ast.stmt]) -> bool:
    """Recognize module-scope pytest.skip, not conditional calls or uncertain aliases."""
    candidates = {stmt: name for stmt in body if (name := _module_skip_callee(stmt))}
    if not candidates:
        return False
    aliases: dict[str, str] = {}
    for stmt in body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                local = alias.asname or alias.name.split(".")[0]
                aliases.pop(local, None)
                if alias.name == "*":
                    aliases.clear()
                elif isinstance(stmt, ast.Import) and alias.name == "pytest":
                    aliases[local] = "pytest"
                elif (
                    isinstance(stmt, ast.ImportFrom)
                    and stmt.level == 0
                    and stmt.module == "pytest"
                    and alias.name == "skip"
                ):
                    aliases[local] = "pytest.skip"
            continue
        if stmt in candidates:
            root, _, rest = candidates[stmt].partition(".")
            if root in aliases and aliases[root] + ("." + rest if rest else "") == "pytest.skip":
                return True
        # Rebindings anywhere in a preceding statement make the import uncertain.
        # Nested local stores may conservatively hide a real skip; do not infer
        # whether a helper runs or try to follow arbitrary assignments/escapes.
        for node in ast.walk(stmt):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and (
                aliases.get(dotted(node.value)) == "pytest" or _pytest_namespace(node.value, aliases)
            ):
                return False  # an untracked alias can change pytest.skip later
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                aliases.pop(node.id, None)
            elif isinstance(
                node,
                (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar),
            ):
                aliases.pop(node.name or "", None)
            elif isinstance(node, ast.MatchMapping):
                aliases.pop(node.rest or "", None)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.name == "*":
                        aliases.clear()
                    else:
                        aliases.pop(alias.asname or alias.name.split(".")[0], None)
            elif (
                isinstance(node, ast.Call)
                and dotted(node.func) in ("exec", "eval")
                or (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and isinstance(node.value, ast.Call)
                    and dotted(node.value.func) in ("globals", "locals", "vars")
                    and not node.value.args
                    and not node.value.keywords
                )
            ):
                aliases.clear()
            elif (
                (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and node.attr in ("skip", "__dict__")
                    and aliases.get(dotted(node.value)) == "pytest"
                )
                or (
                    isinstance(node, ast.Subscript)
                    and isinstance(node.ctx, (ast.Store, ast.Del))
                    and _pytest_namespace(node.value, aliases)
                )
                or (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr
                    in ("update", "pop", "popitem", "clear", "setdefault", "__setitem__", "__delitem__")
                    and _pytest_namespace(node.func.value, aliases)
                )
            ):
                return False  # the module's skip function itself may have changed
            elif (
                isinstance(node, ast.Call)
                and dotted(node.func).rsplit(".", 1)[-1] in ("setattr", "delattr")
                and len(node.args) >= 2
                and aliases.get(dotted(node.args[0])) == "pytest"
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value in ("skip", "__dict__")
            ):
                return False
    return False


PYTEST_ENV_VARS = {"PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"}  # wirecheck: ignore[WC404]


CUSTOM_TEST_ENV_VARS = {"TESTING", "UNIT_TEST", "RUNNING_TESTS"}


def custom_test_env_key(node: ast.AST) -> ast.Constant | None:
    """Recognize literal keys in direct environment reads, not arbitrary strings."""
    key = None
    if isinstance(node, ast.Call) and dotted(node.func) in {"os.environ.get", "os.getenv"}:
        if node.args:
            key = node.args[0]
        else:
            key = next((kw.value for kw in node.keywords if kw.arg == "key"), None)
    elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and dotted(node.value) == "os.environ":
        key = node.slice
    elif (
        isinstance(node, ast.Compare)
        and len(node.ops) == 1
        and isinstance(node.ops[0], (ast.In, ast.NotIn))
        and dotted(node.comparators[0]) == "os.environ"
    ):
        key = node.left
    if isinstance(key, ast.Constant) and key.value in CUSTOM_TEST_ENV_VARS:
        return key
    return None


def is_test_special_case(node: ast.AST) -> bool:
    """`os.environ.get("PYTEST_CURRENT_TEST")`, `"pytest" in sys.modules` and friends."""
    if isinstance(node, ast.Constant) and node.value in PYTEST_ENV_VARS:
        return True
    if isinstance(node, ast.Compare):
        consts = {
            n.value for n in [node.left, *node.comparators] if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        attrs = {dotted(n) for n in [node.left, *node.comparators]}
        if consts & {"pytest", "_pytest", "unittest", "nose"} and any(
            a.endswith(("sys.modules", "sys.argv")) or a in ("modules", "argv") for a in attrs if a
        ):
            return True
        if any(
            isinstance(n, ast.Subscript) and dotted(n.value).endswith("sys.argv")
            for n in [node.left, *node.comparators]
        ) and consts & {"pytest"}:
            return True  # `sys.argv[1] == "test"` is usually a CLI subcommand, so only pytest counts
    return False
