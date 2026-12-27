"""Python source extraction built on the standard library `ast` module.

One pass over a file produces a :class:`~wirecheck.model.Module`: its definitions,
imports, the names it reads, the names it binds, and the style facts the convention
miner needs. Nothing here executes project code.
"""

from __future__ import annotations

import ast
import hashlib
import io
import re
import tokenize
import warnings

from . import pyfacts
from .config import ALL_RULES
from .model import (
    AttrRef,
    DynamicImport,
    HiddenUse,
    ImportRef,
    Marker,
    MemberAccess,
    Module,
    NameCall,
    NameUse,
    Symbol,
)

# Must be the whole comment: a typo in the brackets or a mention in a sentence must not silence every rule.
_IGNORE_FILE_RE = re.compile(r"#\s*wirecheck:\s*ignore-file(?:\s*\[([^\]]*)\])?\s*")
# Only a comment without a bracket means every rule, so the bracket part also matches when it is malformed.
_SUPPRESS_RE = re.compile(r"#\s*wirecheck:\s*ignore(?!-file)(?:\s*\[([^\]]*)\]?)?")
_RULE_IDS = {key.lower(): rule for rule, name in ALL_RULES.items() for key in (rule, name)}
# Linter codes that say "this name is undefined on purpose" (pyflakes F821/F822): honoured for WC104.
_NOQA_RE = re.compile(r"#\s*noqa\s*:\s*([A-Z0-9,\s]+)", re.IGNORECASE)
_NOQA_MAP = {"F821": "WC104", "F822": "WC104"}
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_DYNAMIC_IMPORT_CALLS = {
    "import_module",
    "__import__",
    "iter_modules",
    "walk_packages",
    "entry_points",
    "load_entry_point",
    "spec_from_file_location",
}
_LOGGING_MODULES = {"logging", "structlog", "loguru"}

# What an `if` reads when it asks about the Python version, or whether a module is there at all.
_VERSION_READS = {"version_info", "hexversion", "python_version", "python_version_tuple", "find_spec"}
_VERSION_FLAG = re.compile(r"(?i)(^|_)py(thon)?_?((ge|gte|lt)_?)?3")  # `PY311`, `IS_PY3_11`, from a compat module


def resolve_relative(module: str, is_package: bool, level: int, target: str | None) -> str:
    """Turn `from ..x import y` inside `module` into an absolute dotted name."""
    if level == 0:
        return target or ""
    parts = module.split(".")
    # For a package (__init__), the package itself is the anchor for level 1.
    anchor = parts if is_package else parts[:-1]
    if level > 1:
        anchor = anchor[: len(anchor) - (level - 1)] if level - 1 <= len(anchor) else []
    base = ".".join(anchor)
    if target:
        return f"{base}.{target}" if base else target
    return base


def _dotted(node: ast.AST) -> str:
    """Best-effort dotted name of a decorator / base expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else node.attr
    if isinstance(node, ast.Call):
        return _dotted(node.func)
    if isinstance(node, ast.Subscript):
        return _dotted(node.value)
    return ""


def _is_log_print(node: ast.Call) -> bool:
    """Whether a print() call targets stdout (file=None or file=sys.stdout)."""
    for keyword in node.keywords:
        if keyword.arg != "file":
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and value.value is None:
            return True
        return (
            isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id == "sys"
            and value.attr == "stdout"
        )
    return True


_SKIP_FIELDS = {"ctx", "type_comment", "annotation", "returns", "lineno", "col_offset", "end_lineno", "end_col_offset"}


def _is_docstring(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def _fingerprint_tokens(node: ast.AST, out: list[str]) -> None:
    """Emit a structure-only token stream: node types and attribute names, no identifiers.

    Local names, argument names, constant values and docstrings are dropped, so a
    renamed copy of a function produces the same stream. Attribute names (``x.price``)
    and keyword names are kept, because they carry meaning about the data used.
    """
    if _is_docstring(node):
        return
    out.append(type(node).__name__)
    if isinstance(node, ast.Constant):
        out.append(type(node.value).__name__)
        return
    if isinstance(node, ast.Attribute):
        out.append("." + node.attr)
    elif isinstance(node, ast.keyword):
        out.append("=" + (node.arg or "**"))
    for name, value in ast.iter_fields(node):
        if name in _SKIP_FIELDS:
            continue
        if isinstance(value, ast.AST):
            _fingerprint_tokens(value, out)
        elif isinstance(value, list):
            out.append("[")
            for item in value:
                if isinstance(item, ast.AST):
                    _fingerprint_tokens(item, out)
            out.append("]")


def _body_fingerprint(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[str, int]:
    tokens: list[str] = []
    size = 0
    for stmt in node.body:
        if _is_docstring(stmt):
            continue
        _fingerprint_tokens(stmt, tokens)
        size += sum(1 for n in ast.walk(stmt) if isinstance(n, ast.stmt))
    digest = hashlib.sha1("\x1f".join(tokens).encode()).hexdigest()[:16]
    return digest, size


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    try:
        args = ast.unparse(node.args)
    except Exception:  # pragma: no cover - defensive
        args = "..."
    ret = ""
    if node.returns is not None:
        try:
            ret = " -> " + ast.unparse(node.returns)
        except Exception:  # pragma: no cover - defensive
            ret = ""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    return f"{prefix} {node.name}({args}){ret}"


def _arg_count(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    a = node.args
    return len(a.posonlyargs) + len(a.args) + len(a.kwonlyargs)


def _is_annotated(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    a = node.args
    params = [p for p in a.posonlyargs + a.args + a.kwonlyargs if p.arg not in ("self", "cls")]
    if node.returns is None:
        return False
    return all(p.annotation is not None for p in params)


def _has_docstring(node: ast.AST) -> bool:
    return ast.get_docstring(node, clean=False) is not None  # type: ignore[arg-type]


def _ignored_rules(bracket: str | None) -> set[str]:
    """Rule ids for the ids and names in the bracket of an ignore comment. Unknown ones silence nothing."""
    if bracket is None:
        return {"*"}
    keys = (part.strip().lower() for part in bracket.split(","))
    return {_RULE_IDS[key] for key in keys if key in _RULE_IDS}


def _scan_comments(
    source: str, first_statement_line: int | None = None
) -> tuple[dict[int, set[str]], list[Marker], set[str]]:
    """Inline suppressions, give-up markers and whole-file ignores, from comments only."""
    suppressions: dict[int, set[str]] = {}
    file_suppressions: set[str] = set()
    markers: list[Marker] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source).readline):
            if tok.type != tokenize.COMMENT:
                continue
            line = tok.start[0]
            f = _IGNORE_FILE_RE.fullmatch(tok.string)
            if f and (first_statement_line is None or line < first_statement_line):
                file_suppressions.update(_ignored_rules(f.group(1)))
            m = _SUPPRESS_RE.search(tok.string)
            if m:
                suppressions.setdefault(line, set()).update(_ignored_rules(m.group(1)))
            n = _NOQA_RE.search(tok.string)
            if n:
                mapped = {_NOQA_MAP[c.strip().upper()] for c in n.group(1).split(",") if c.strip().upper() in _NOQA_MAP}
                if mapped:
                    suppressions.setdefault(line, set()).update(mapped)
            text = pyfacts.excerpt(tok.string.lstrip("#"))
            for label in pyfacts.give_up_markers(tok.string):
                markers.append(Marker(line, "give-up", label, text))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return suppressions, markers, file_suppressions


class _Scope:
    """One Python namespace: which names a load in it can see."""

    __slots__ = ("kind", "parent", "bound")

    def __init__(self, kind: str, parent: _Scope | None = None) -> None:
        # "module", "class", "function" (also lambda), "comprehension", or "block": the extra
        # namespace of `except ... as e` and of type parameters.
        self.kind = kind
        self.parent = parent
        self.bound: set[str] = set()

    def sees(self, name: str) -> bool:
        scope: _Scope | None = self
        class_visible = True  # a class body sees its own names, the scopes nested in it do not
        while scope is not None:
            if name in scope.bound and (scope.kind != "class" or class_visible):
                return True
            class_visible = class_visible and scope.kind == "block"
            scope = scope.parent
        return False


class _Collector(ast.NodeVisitor):
    def __init__(self, mod: Module) -> None:
        self.mod = mod
        self.class_stack: list[str] = []
        self.func_depth = 0
        self.try_depth = 0
        self.type_checking_depth = 0
        self.version_depth = 0
        self.version_flags: set[str] = set()  # names assigned from a look at the version
        self.envs: list[dict[str, str]] = []
        self._handled: set[int] = set()
        self._value_reads: dict[
            int, tuple[str, int, int]
        ] = {}  # only direct attribute operands, not nested callable arguments
        # Accesses that may fail on purpose: probed with hasattr()/getattr(x, "a", d) in the
        # same scope, or inside `try: ... except AttributeError`. Their receiver is unknown.
        self.guards: list[set[tuple[str, str]]] = []
        self.attr_error_depth = 0
        self.call_error_depth = 0  # inside `with pytest.raises(TypeError)` and friends
        self.store_error_depth = 0  # inside `with pytest.raises(AttributeError)` and friends
        self.own_name = ""  # the module-level function whose body is being read
        self.module_scope = self.scope = _Scope("module")
        self.scoped_loads: list[tuple[NameUse, _Scope]] = []
        self.bound_lines: dict[str, int] = {}  # name -> line of its first binding
        self.annotation_depth = 0
        self.name_error_depth = 0  # inside `try: ... except NameError` and friends

    # -- receiver typing ---------------------------------------------------
    def _lookup(self, name: str) -> str:
        for env in reversed(self.envs):
            if name in env:
                return env[name]
        return ""

    def _receiver_type(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self._lookup(node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = self._lookup(node.value.id)
            if owner.startswith("@class:"):
                info = self.mod.classes.get(owner[7:])
                if info is not None:
                    return info.attr_types.get(node.attr, "")
        return ""

    def _guarded(self, receiver: ast.expr, attr: str) -> bool:
        if self.attr_error_depth:
            return True
        key = (_dotted(receiver), attr)
        return any(key in g for g in self.guards)

    def _docstring_markers(self, node: ast.AST) -> None:
        doc = ast.get_docstring(node, clean=False)  # type: ignore[arg-type]
        if doc:
            first = node.body[0]  # type: ignore[attr-defined]
            lines = doc.split("\n")
            for label, offset in pyfacts.give_up_matches(doc):
                row = doc.count("\n", 0, offset)
                text = pyfacts.excerpt(lines[row])
                self.mod.markers.append(Marker(first.lineno + row, "give-up", label, text))

    # -- definitions -------------------------------------------------------
    @property
    def _at_top(self) -> bool:
        return self.func_depth == 0 and not self.class_stack

    def _record_bound(self, name: str, line: int) -> None:
        self.mod.bound_names.add(name)
        self.bound_lines.setdefault(name, line)

    def _scope_bind(self, name: str, line: int) -> None:
        self._record_bound(name, line)
        scope = self.scope
        while scope.kind == "block" and scope.parent is not None:
            scope = scope.parent
        scope.bound.add(name)

    def _bind(self, name: str, line: int) -> None:
        self._scope_bind(name, line)
        if self._at_top:
            self.mod.top_bound.add(name)

    def _bind_params(self, args: ast.arguments) -> None:
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
            if arg is not None:
                self.scope.bound.add(arg.arg)

    def _visit_annotation(self, node: ast.expr | None) -> None:
        # Annotations are often not evaluated at run time, so their scope is not judged.
        if node is not None:
            self.annotation_depth += 1
            self.visit(node)
            self.annotation_depth -= 1

    def _add_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._bind(node.name, node.lineno)
        if self.func_depth == 0 and len(self.class_stack) <= 1:
            qual = ".".join(self.class_stack + [node.name])
            digest, size = _body_fingerprint(node)
            self.mod.symbols[qual] = Symbol(
                name=node.name,
                qualname=qual,
                kind="method" if self.class_stack else "function",
                module=self.mod.name,
                path=self.mod.path,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorators=[_dotted(d) for d in node.decorator_list],
                signature=_signature(node),
                arg_count=_arg_count(node),
                has_docstring=_has_docstring(node),
                annotated=_is_annotated(node),
                body_hash=digest,
                body_size=size,
                params=pyfacts.param_spec(node.args),
                stub=pyfacts.stub_kind(node),
                property_value=pyfacts.property_value(node) if self.class_stack else "",
            )
            if self.mod.is_test and node.name.startswith("test"):
                sym = self.mod.symbols[qual]
                sym.test_asserts, sym.test_skips = pyfacts.test_facts(node)
        self._docstring_markers(node)
        for deco in node.decorator_list:
            self.visit(deco)
        outer_scope = self.scope
        if getattr(node, "type_params", None):
            self.scope = _Scope("block", outer_scope)
        self.visit(node.args)
        self._visit_annotation(node.returns)
        for tp in getattr(node, "type_params", []) or []:
            self.visit(tp)
        self.scope = _Scope("function", self.scope)
        self._bind_params(node.args)
        self_type = ""
        if self.func_depth == 0 and len(self.class_stack) == 1:
            self_type = f"@class:{self.class_stack[0]}"
        self.envs.append(pyfacts.local_types(node, node.body, self_type))
        self.guards.append(pyfacts.guarded_members(node.body))
        outer_attr_error_depth, self.attr_error_depth = self.attr_error_depth, 0  # the body runs later
        outer_call_error_depth, self.call_error_depth = self.call_error_depth, 0
        outer_store_error_depth, self.store_error_depth = self.store_error_depth, 0
        outer_name_error_depth, self.name_error_depth = self.name_error_depth, 0
        if self._at_top:
            self.own_name = node.name
        self.func_depth += 1
        outer_version_depth = self.version_depth  # an early `return` covers only the rest of this function
        for stmt in node.body:
            self.visit(stmt)
        self.version_depth = outer_version_depth
        self.func_depth -= 1
        if self._at_top:
            self.own_name = ""
        self.attr_error_depth = outer_attr_error_depth
        self.call_error_depth = outer_call_error_depth
        self.store_error_depth = outer_store_error_depth
        self.name_error_depth = outer_name_error_depth
        self.guards.pop()
        self.envs.pop()
        self.scope = outer_scope

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._add_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._add_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._bind(node.name, node.lineno)
        if self.func_depth == 0 and not self.class_stack:
            self.mod.symbols[node.name] = Symbol(
                name=node.name,
                qualname=node.name,
                kind="class",
                module=self.mod.name,
                path=self.mod.path,
                line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                decorators=[_dotted(d) for d in node.decorator_list],
                bases=[_dotted(b) for b in node.bases] + [_dotted(k.value) for k in node.keywords],
                has_docstring=_has_docstring(node),
            )
            self.mod.classes[node.name] = pyfacts.class_info(node)
        self._docstring_markers(node)
        for deco in node.decorator_list:
            self.visit(deco)
        outer_scope = self.scope
        if getattr(node, "type_params", None):
            self.scope = _Scope("block", outer_scope)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        for tp in getattr(node, "type_params", []) or []:
            self.visit(tp)
        self.class_stack.append(node.name)
        self.scope = _Scope("class", self.scope)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer_scope
        self.class_stack.pop()

    # -- other scopes ----------------------------------------------------------
    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)  # defaults belong to the enclosing scope
        outer_scope, self.scope = self.scope, _Scope("function", self.scope)
        self._bind_params(node.args)
        self.visit(node.body)
        self.scope = outer_scope

    def _visit_comprehension(self, node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) -> None:
        outer_scope = self.scope
        inner = self.scope = _Scope("comprehension", outer_scope)
        for part in [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]:
            self.visit(part)
        for i, gen in enumerate(node.generators):
            self.visit(gen.target)
            self.scope = inner if i else outer_scope  # the first iterable is evaluated outside
            self.visit(gen.iter)
            self.scope = inner
            for condition in gen.ifs:
                self.visit(condition)
        self.scope = outer_scope

    visit_ListComp = visit_SetComp = visit_GeneratorExp = visit_DictComp = _visit_comprehension

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        # `:=` inside a comprehension binds in the scope around it.
        current = self.scope
        while self.scope.kind == "comprehension" and self.scope.parent is not None:
            self.scope = self.scope.parent
        self.visit(node.target)
        self.scope = current
        self.visit(node.value)

    def visit_TypeAlias(self, node: ast.AST) -> None:  # Python 3.12 `type X[T] = ...`
        self.visit(node.name)  # type: ignore[attr-defined]
        outer_scope, self.scope = self.scope, _Scope("block", self.scope)
        for tp in node.type_params:  # type: ignore[attr-defined]
            self.visit(tp)
        self.visit(node.value)  # type: ignore[attr-defined]
        self.scope = outer_scope

    def _record_assign_targets(self, targets: list[ast.expr], line: int, end: int) -> None:
        if self.func_depth or self.class_stack:
            return
        for t in targets:
            if isinstance(t, ast.Name):
                kind = "constant" if t.id.isupper() else "variable"
                if t.id == "__all__":
                    continue
                self.mod.symbols.setdefault(
                    t.id,
                    Symbol(
                        name=t.id,
                        qualname=t.id,
                        kind=kind,
                        module=self.mod.name,
                        path=self.mod.path,
                        line=line,
                        end_line=end,
                    ),
                )

    def _mark_read(self, operand: ast.expr | None, kind: str, context: ast.expr | ast.stmt) -> None:
        if isinstance(operand, ast.Attribute) and not self.call_error_depth and not self.annotation_depth:
            self._value_reads[id(operand)] = (kind, context.lineno, context.end_lineno or context.lineno)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        # A built-in number has no reflected operator that can consume a method object.
        # Do not guess about arbitrary operands (or e.g. string % formatting).
        for operand, other in ((node.left, node.right), (node.right, node.left)):
            if isinstance(other, ast.Constant) and isinstance(other.value, (int, float, complex)):
                self._mark_read(operand, "operation", node)
        self.generic_visit(node)

    def visit_UnaryOp(self, node: ast.UnaryOp) -> None:
        if not isinstance(node.op, ast.Not):  # a method has a valid truth value
            self._mark_read(node.operand, "operation", node)
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        self._record_custom_test_env(node)
        self._mark_read(node.value, "operation", node)
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        self._mark_read(node.value, "result", node)
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if not self.func_depth and self._reads_version(node.value):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
            self.version_flags |= names
            self.version_depth += "pytestmark" in names  # the whole module is skipped on other versions
        self._mark_read(node.value, "result", node)
        self._record_assign_targets(node.targets, node.lineno, getattr(node, "end_lineno", node.lineno))
        if (
            not self.func_depth
            and not self.class_stack
            and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
        ):
            self._read_dunder_all(node.value)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._mark_read(node.value, "result", node)
        self._record_assign_targets([node.target], node.lineno, getattr(node, "end_lineno", node.lineno))
        if node.value is None:
            self._handled.add(id(node.target))  # `obj.x: int` assigns nothing
        self.visit(node.target)
        self._visit_annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if (
            isinstance(node.target, ast.Name)
            and node.target.id == "__all__"
            and not self.func_depth
            and not self.class_stack
        ):
            self._read_dunder_all(node.value, extend=True)
        self.generic_visit(node)

    def _read_dunder_all(self, value: ast.expr, extend: bool = False) -> None:
        lines: dict[str, int] = {}
        partial = not isinstance(value, (ast.List, ast.Tuple, ast.Set))
        if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    lines[elt.value] = elt.lineno
                else:
                    partial = True
        if extend and self.mod.dunder_all is not None:
            self.mod.dunder_all.extend(lines)
            self.mod.dunder_all_lines.update(lines)
            self.mod.dunder_all_partial |= partial
        else:
            self.mod.dunder_all = list(lines)
            self.mod.dunder_all_lines = lines
            self.mod.dunder_all_partial = partial

    # -- imports -------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            local = alias.asname or alias.name.split(".")[0]
            self._bind(local, node.lineno)
            self.mod.imports.append(
                ImportRef(
                    module=alias.name,
                    name=None,
                    alias=alias.asname or alias.name,
                    line=node.lineno,
                    in_try=self.try_depth > 0,
                    in_function=self.func_depth > 0,
                    type_checking=self.type_checking_depth > 0,
                    version_checked=self.version_depth > 0,
                )
            )
            if alias.name.split(".")[0] in _LOGGING_MODULES:
                self.mod.uses_logging = True

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        target = resolve_relative(self.mod.name, self.mod.is_package, node.level, node.module)
        if (node.module or "").split(".")[0] in _LOGGING_MODULES and node.level == 0:
            self.mod.uses_logging = True
        for alias in node.names:
            if alias.name == "*":
                self.mod.has_star_import = True
                self.mod.imports.append(
                    ImportRef(
                        module=target,
                        name="*",
                        alias="*",
                        line=node.lineno,
                        level=node.level,
                        is_star=True,
                        in_try=self.try_depth > 0,
                        in_function=self.func_depth > 0,
                        type_checking=self.type_checking_depth > 0,
                        version_checked=self.version_depth > 0,
                    )
                )
                continue
            local = alias.asname or alias.name
            self._bind(local, node.lineno)
            self.mod.imports.append(
                ImportRef(
                    module=target,
                    name=alias.name,
                    alias=local,
                    line=node.lineno,
                    level=node.level,
                    in_try=self.try_depth > 0,
                    in_function=self.func_depth > 0,
                    type_checking=self.type_checking_depth > 0,
                    version_checked=self.version_depth > 0,
                )
            )

    # -- control flow that changes how imports should be judged ---------------
    def visit_Try(self, node: ast.Try) -> None:
        # In an import guard (`except ImportError`), the fallback and `else:` imports are optional too.
        guard = any(
            h.type is None
            or {pyfacts.dotted(t) for t in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type])}
            & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
            for h in node.handlers
        )
        probes = pyfacts.catches_attribute_error(node)
        probes_name = pyfacts.expects_name_error(node)
        self.try_depth += 1
        self.attr_error_depth += probes
        self.name_error_depth += probes_name
        for stmt in node.body:
            self.visit(stmt)
        self.attr_error_depth -= probes
        self.name_error_depth -= probes_name
        if not guard:
            self.try_depth -= 1
        for handler in node.handlers:
            self.visit(handler)
        for stmt in node.orelse:
            self.visit(stmt)
        if guard:
            self.try_depth -= 1
        for stmt in node.finalbody:
            self.visit(stmt)

    visit_TryStar = visit_Try  # Python 3.11+

    def visit_With(self, node: ast.With | ast.AsyncWith) -> None:
        probes = pyfacts.suppresses_attribute_error(node)
        expects = pyfacts.expects_call_error(node)
        expects_store = pyfacts.expects_attribute_error(node)
        may_fail = pyfacts.expects_import_error(node)
        probes_name = pyfacts.expects_name_error(node)
        for item in node.items:
            self.visit(item)
            expr = item.context_expr
            if isinstance(expr, ast.Call):
                typ = _dotted(expr.func)
            else:
                typ = self._receiver_type(expr)
            if typ and not self.attr_error_depth and not self.call_error_depth:
                enter = "__aenter__" if isinstance(node, ast.AsyncWith) else "__enter__"
                self.mod.context_uses.append(MemberAccess(_dotted(expr) or "?", typ, enter, node.lineno))
        self.attr_error_depth += probes
        self.call_error_depth += expects
        self.store_error_depth += expects_store
        self.name_error_depth += probes_name
        self.try_depth += may_fail
        for stmt in node.body:
            self.visit(stmt)
        self.attr_error_depth -= probes
        self.call_error_depth -= expects
        self.store_error_depth -= expects_store
        self.name_error_depth -= probes_name
        self.try_depth -= may_fail

    visit_AsyncWith = visit_With

    def _reads_version(self, node: ast.AST) -> bool:
        for sub in ast.walk(node):
            name = sub.id if isinstance(sub, ast.Name) else sub.attr if isinstance(sub, ast.Attribute) else ""
            if name in _VERSION_READS or name in self.version_flags or _VERSION_FLAG.search(name):
                return True
        return False

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
        is_main = (
            isinstance(test, ast.Compare)
            and isinstance(test.left, ast.Name)
            and test.left.id == "__name__"
            and any(isinstance(c, ast.Constant) and c.value == "__main__" for c in test.comparators)
        )
        if is_main and not self.func_depth:
            self.mod.is_entry = True
        versioned = self._reads_version(test)
        self.visit(test)
        self.version_depth += versioned
        if is_tc:
            self.type_checking_depth += 1
        for stmt in node.body:
            self.visit(stmt)
        if is_tc:
            self.type_checking_depth -= 1
        for stmt in node.orelse:
            self.visit(stmt)
        # `if sys.version_info < (3, 11): raise ...` leaves every later line behind the check too.
        leaves = isinstance(node.body[-1], (ast.Raise, ast.Return)) or (
            isinstance(node.body[-1], ast.Expr)
            and isinstance(node.body[-1].value, ast.Call)
            and pyfacts.dotted(node.body[-1].value.func).rsplit(".", 1)[-1] in ("exit", "skip")
        )
        self.version_depth -= versioned and not leaves

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        last = node.body[-1]
        reraises = isinstance(last, ast.Raise) and last.exc is None
        if node.type is None and not reraises:
            self.mod.bare_excepts.append(node.lineno)
        if node.type is not None:
            self.visit(node.type)
        outer_scope = self.scope
        if node.name:
            # Python deletes the name when the handler ends, so only the handler sees it.
            self._record_bound(node.name, node.lineno)
            if self._at_top:
                self.mod.top_bound.add(node.name)
            self.scope = _Scope("block", outer_scope)
            self.scope.bound.add(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.scope = outer_scope

    # -- names ----------------------------------------------------------------
    def _is_recursion(self, name: str) -> bool:
        """The function being read names itself, and not a parameter, local or import of the same name."""
        return name == self.own_name and not any(name in env for env in self.envs[1:])

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            use = NameUse(node.id, node.lineno)
            self.mod.name_loads.append(use)
            if not self.annotation_depth and not self.name_error_depth:
                self.scoped_loads.append((use, self.scope))
            if not self._is_recursion(node.id):
                self.mod.referenced_names.add(node.id)
            if node.id in ("logger", "log", "_logger", "LOGGER", "_log"):
                self.mod.uses_logging = True
        else:
            self._bind(node.id, node.lineno)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        use = self._value_reads.pop(id(node), None)
        if isinstance(node.ctx, ast.Load) and id(node) not in self._handled:
            typ = self._receiver_type(node.value)
            if typ and not self._guarded(node.value, node.attr):
                self.mod.member_accesses.append(
                    MemberAccess(_dotted(node.value) or "?", typ, node.attr, node.lineno, value_use=use)
                )
        elif isinstance(node.ctx, ast.Store) and id(node) not in self._handled and not self.store_error_depth:
            typ = self._receiver_type(node.value)
            if typ and not self._guarded(node.value, node.attr):
                self.mod.member_stores.append(MemberAccess(_dotted(node.value) or "?", typ, node.attr, node.lineno))
        self.mod.referenced_names.add(node.attr)
        if isinstance(node.ctx, (ast.Store, ast.Del)) and not (
            isinstance(node.value, ast.Name) and self._lookup(node.value.id).startswith("@class:")
        ):
            self.mod.foreign_attr_stores.add(node.attr)
        if isinstance(node.value, ast.Name) and isinstance(node.ctx, ast.Load):
            self.mod.attr_refs.append(AttrRef(node.value.id, node.attr, node.lineno))
        self.generic_visit(node)

    def visit_arg(self, node: ast.arg) -> None:
        self._record_bound(node.arg, node.lineno)
        self._visit_annotation(node.annotation)

    def visit_Global(self, node: ast.Global) -> None:
        for name in node.names:
            self._record_bound(name, node.lineno)
            self.module_scope.bound.add(name)
        self.mod.top_bound.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        for name in node.names:
            self._scope_bind(name, node.lineno)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name:
            self._scope_bind(node.name, node.lineno)
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name:
            self._scope_bind(node.name, node.lineno)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest:
            self._scope_bind(node.rest, node.lineno)
        self.generic_visit(node)

    def visit_TypeVar(self, node: ast.AST) -> None:  # Python 3.12 type params
        name = getattr(node, "name", None)
        if name:
            self._record_bound(name, getattr(node, "lineno", 0))
            self.scope.bound.add(name)
        self.generic_visit(node)

    visit_ParamSpec = visit_TypeVar
    visit_TypeVarTuple = visit_TypeVar

    def _record_custom_test_env(self, node: ast.AST) -> None:
        if (key := pyfacts.custom_test_env_key(node)) is not None:
            self.mod.markers.append(Marker(key.lineno, "custom-test-env", key.value))

    def visit_Compare(self, node: ast.Compare) -> None:
        self._record_custom_test_env(node)
        if pyfacts.is_test_special_case(node):
            self.mod.markers.append(Marker(node.lineno, "test-special-case", ast.unparse(node)[:80]))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        self._record_custom_test_env(node)
        func = node.func
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "__all__":
            self.mod.dunder_all_partial = True
        site = pyfacts.call_site(node)
        if self.call_error_depth:
            site.expects_error = True
        if isinstance(func, ast.Attribute) and (typ := self._receiver_type(func.value)):
            self._handled.add(id(func))
            if not self._guarded(func.value, func.attr):
                self.mod.member_accesses.append(
                    MemberAccess(_dotted(func.value) or "?", typ, func.attr, node.lineno, site)
                )
        elif isinstance(func, (ast.Name, ast.Attribute)) and (callee := pyfacts.dotted(func)):
            first = node.args[0] if node.args else None
            arg_type = ""
            if isinstance(first, ast.Name) and callee.endswith("replace"):
                head = callee.split(".")[0]
                if not any(head in env for env in self.envs[1:]):  # a local name hides the import
                    arg_type = self._receiver_type(first)
            self.mod.name_calls.append(NameCall(callee, site, arg_type))
        fname = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if fname == "print" and isinstance(func, ast.Name) and _is_log_print(node):
            self.mod.print_calls.append(node.lineno)
        if fname in _DYNAMIC_IMPORT_CALLS:
            self.mod.dynamic_imports = True
        literal_import = self._import_module_literal(node)
        if literal_import is not None:
            self.mod.dynamic_import_calls.append(DynamicImport(literal_import, node.lineno, in_try=self.try_depth > 0))
        if fname in ("getattr", "hasattr") and len(node.args) >= 2:
            arg = node.args[1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                self.mod.string_refs.add(arg.value)
        self.generic_visit(node)

    def _import_module_literal(self, node: ast.Call) -> str | None:
        """The string argument of importlib.import_module() when it is a literal."""
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "import_module":
            if not isinstance(func.value, ast.Name):
                return None
            importlib_names = {"importlib"} | {
                imp.alias for imp in self.mod.imports if imp.module == "importlib" and imp.name is None
            }
            if func.value.id not in importlib_names:
                return None
        elif isinstance(func, ast.Name):
            direct = {
                imp.alias for imp in self.mod.imports if imp.module == "importlib" and imp.name == "import_module"
            }
            if func.id not in direct:
                return None
        else:
            return None

        arg = node.args[0] if node.args else None
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            return None
        if not arg.value or arg.value.startswith("."):
            return None
        return arg.value

    def visit_Constant(self, node: ast.Constant) -> None:
        if node.value in pyfacts.PYTEST_ENV_VARS:
            self.mod.markers.append(Marker(node.lineno, "test-special-case", node.value))
        if isinstance(node.value, str) and len(node.value) <= 300:
            self.mod.string_refs.update(_IDENT_RE.findall(node.value))


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _apply_shared_skips(mod: Module, tree: ast.Module) -> None:
    """Give tests shared skip / xfail marks, including an unconditional module skip."""
    module_marks = pyfacts.pytestmark_skips(tree.body)
    if pyfacts.pytest_module_skip(tree.body):
        module_marks.append(pyfacts.PYTEST_MODULE_SKIP)
    class_marks: dict[str, list[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef):
            decorated = [
                name
                for d in stmt.decorator_list
                if (name := pyfacts.dotted(d.func if isinstance(d, ast.Call) else d)).rsplit(".", 1)[-1]
                in pyfacts.SKIP_NAMES
            ]
            class_marks[stmt.name] = decorated + pyfacts.pytestmark_skips(stmt.body)
    for sym in mod.symbols.values():
        if sym.test_asserts < 0:
            continue
        owner = sym.qualname.split(".")[0] if "." in sym.qualname else ""
        for mark in module_marks + class_marks.get(owner, []):
            if mark not in sym.test_skips:
                sym.test_skips.append(mark)


def _apply_test_patches(mod: Module, tree: ast.Module) -> None:
    """Record monkeypatched targets that each test function asserts directly on."""
    shadowed = {q for q in mod.symbols if "." not in q}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test"):
            sym = mod.symbols.get(stmt.name)
            if sym is not None and sym.test_asserts >= 0:
                sym.test_patched_calls = pyfacts.patched_self_calls(stmt, mod.imports, shadowed)
        elif isinstance(stmt, ast.ClassDef):
            for item in stmt.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                    sym = mod.symbols.get(f"{stmt.name}.{item.name}")
                    if sym is not None and sym.test_asserts >= 0:
                        sym.test_patched_calls = pyfacts.patched_self_calls(item, mod.imports, shadowed)


def parse_module(source: str, path: str, name: str, is_test: bool = False) -> Module:
    """Parse one Python file into a :class:`Module`."""
    mod = Module(
        path=path,
        name=name,
        is_package=path.endswith("__init__.py"),
        is_test=is_test,
        lines=source.count("\n") + 1,
    )
    try:
        with warnings.catch_warnings():
            # Invalid escape sequences and the like in the analysed code are not wirecheck's output.
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(source, filename=path)
    except (SyntaxError, ValueError) as exc:
        mod.parse_error = f"{type(exc).__name__}: {exc}"
        if isinstance(exc, SyntaxError):
            mod.parse_error = f"{type(exc).__name__}: {exc.msg}"
            mod.parse_error_line = exc.lineno or 0
        return mod
    collector = _Collector(mod)
    collector.envs.append(pyfacts.local_types(None, tree.body))
    collector.guards.append(pyfacts.guarded_members([n for n in tree.body if not isinstance(n, _SCOPES)]))
    collector._docstring_markers(tree)
    for stmt in tree.body:
        collector.visit(stmt)
    mod.hidden_loads = [
        HiddenUse(use.name, use.line, collector.bound_lines[use.name])
        for use, scope in collector.scoped_loads
        if use.name in mod.bound_names and not scope.sees(use.name)
    ]
    # `__getattr__, __dir__, _ = lazy.attach(...)` binds it without a definition.
    mod.has_module_getattr = "__getattr__" in mod.symbols or "__getattr__" in mod.top_bound
    if is_test:
        _apply_shared_skips(mod, tree)
        _apply_test_patches(mod, tree)
    first_line = None
    if tree.body:
        first = tree.body[0]
        first_line = min([first.lineno, *(d.lineno for d in getattr(first, "decorator_list", []))])
    mod.suppressions, comment_markers, mod.file_suppressions = _scan_comments(source, first_line)
    mod.markers.extend(comment_markers)
    mod.markers.sort(key=lambda mk: mk.line)
    return mod
