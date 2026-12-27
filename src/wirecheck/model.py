"""Core data model: what wirecheck knows about a project."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

    @property
    def rank(self) -> int:
        return {"error": 3, "warning": 2, "info": 1}[self.value]


@dataclass
class ParamSpec:
    """What a callable accepts, for checking call sites."""

    positional: list[str] = field(default_factory=list)  # positional-only + regular, in order
    n_required: int = 0  # positional parameters without a default
    posonly: int = 0  # how many of `positional` are positional-only
    kwonly: list[str] = field(default_factory=list)
    kwonly_required: list[str] = field(default_factory=list)
    vararg: bool = False
    varkw: bool = False

    def bind_error(self, nargs: int, kwnames: list[str], skip_first: bool = False) -> str | None:
        """Why a call with `nargs` positional args and `kwnames` keywords cannot bind, or None."""
        positional = self.positional[1:] if skip_first and self.positional else list(self.positional)
        required = max(0, self.n_required - (1 if skip_first and self.positional else 0))
        posonly = max(0, self.posonly - (1 if skip_first and self.positional else 0))
        if nargs > len(positional) and not self.vararg:
            return f"takes at most {len(positional)} positional argument(s) but {nargs} were given"
        keyword_ok = set(positional[posonly:]) | set(self.kwonly)
        for kw in kwnames:
            if kw not in keyword_ok and not self.varkw:
                if kw in positional[:posonly]:
                    return f"`{kw}` is positional-only"
                return f"has no parameter `{kw}`"
        filled = set(positional[:nargs]) | set(kwnames)
        for name in positional[:required]:
            if name not in filled:
                return f"missing required argument `{name}`"
        for name in self.kwonly_required:
            if name not in kwnames:
                return f"missing required keyword argument `{name}`"
        for kw in kwnames:
            if kw in positional[:nargs]:
                return f"got multiple values for `{kw}`"
        return None

    def render(self) -> str:
        parts = list(self.positional)
        if self.posonly:
            parts.insert(self.posonly, "/")
        if self.vararg:
            parts.append("*args")
        elif self.kwonly:
            parts.append("*")
        parts.extend(self.kwonly)
        if self.varkw:
            parts.append("**kwargs")
        return "(" + ", ".join(parts) + ")"


@dataclass
class Symbol:
    """A definition: function, class, method or module-level constant."""

    name: str
    qualname: str  # e.g. "Client.send" or "helper"
    kind: str  # "function" | "class" | "method" | "constant" | "variable"
    module: str  # dotted module name
    path: str  # repo-relative posix path
    line: int
    end_line: int
    decorators: list[str] = field(default_factory=list)
    bases: list[str] = field(default_factory=list)
    signature: str = ""
    arg_count: int = 0
    has_docstring: bool = False
    annotated: bool = False
    body_hash: str = ""  # structural hash of the body, names normalised
    body_size: int = 0  # number of AST statements in the body
    params: ParamSpec | None = None
    stub: str = ""  # "pass" | "ellipsis" | "docstring" | "not-implemented" | "not-implemented-constant" when the body is a placeholder
    test_asserts: int = -1  # for test functions: assertion count (-1 = not a test)
    test_skips: list[str] = field(default_factory=list)  # skip / xfail markers on a test
    test_patched_calls: list[str] = field(default_factory=list)  # monkeypatched targets asserted directly
    property_value: str = ""  # definite literal or simple return annotation for a property getter

    @property
    def is_dunder(self) -> bool:
        return self.name.startswith("__") and self.name.endswith("__")

    @property
    def is_private(self) -> bool:
        return self.name.startswith("_") and not self.is_dunder


@dataclass
class ClassInfo:
    """Everything that can be looked up on a class defined in this module."""

    name: str
    line: int
    bases: list[str] = field(default_factory=list)  # dotted, as written
    decorators: list[str] = field(default_factory=list)
    methods: dict[str, ParamSpec | None] = field(default_factory=dict)
    method_kinds: dict[str, str] = field(default_factory=dict)  # name -> "instance" | "static" | "class" | "property"
    class_attrs: set[str] = field(default_factory=set)
    instance_attrs: set[str] = field(default_factory=set)
    fields: list[str] = field(default_factory=list)  # fields that are `__init__` parameters, in order
    init_names: dict[str, str] = field(default_factory=dict)  # field -> `__init__` name when it differs ("" = unknown)
    kw_only: list[str] = field(default_factory=list)  # fields that are keyword-only in `__init__`
    kw_only_unknown: bool = False  # some field may be keyword-only in a way we cannot tell
    attr_types: dict[str, str] = field(default_factory=dict)  # attribute -> dotted type as written
    dynamic: bool = False  # __getattr__, setattr(self, ...), metaclass, unknown decorator...
    dataclass_like: bool = False
    read_only: set[str] = field(default_factory=set)  # `@property` members with no setter

    def own_members(self) -> set[str]:
        return set(self.methods) | self.class_attrs | self.instance_attrs


@dataclass
class CallSite:
    line: int
    nargs: int
    kwnames: list[str] = field(default_factory=list)
    star: bool = False  # *args at the call
    kwstar: bool = False  # **kwargs at the call
    expects_error: bool = False  # inside `with pytest.raises(TypeError)` and friends: a bad call on purpose
    end_line: int = 0  # last line of a call written over several lines

    @property
    def checkable(self) -> bool:
        return not (self.star or self.kwstar or self.expects_error)


@dataclass
class NameCall:
    """A call whose callee is a plain or dotted name: f(...), mod.f(...), Cls(...)."""

    callee: str
    call: CallSite
    arg_type: str = ""  # type of a plain-name first argument when known (kept for `replace` calls only)


@dataclass
class MemberAccess:
    """`receiver.attr` where the receiver's class is known locally."""

    receiver: str  # as written, e.g. "self" or "self.repo" or "user"
    type_expr: str  # dotted class name as written in this module, or "@class:Name" for self
    attr: str
    line: int
    call: CallSite | None = None
    value_use: tuple[str, int, int] | None = None  # (operation/result, first/last line of consuming expression)


@dataclass
class Marker:
    line: int
    kind: str  # "give-up" | "test-special-case" | "custom-test-env"
    text: str
    excerpt: str = ""  # the source text the marker was found in, trimmed


@dataclass
class ImportRef:
    """One imported binding."""

    module: str  # absolute dotted module that is imported from / imported
    name: str | None  # name imported from module (None for `import x`)
    alias: str  # local binding name
    line: int
    level: int = 0  # relative import level (0 = absolute)
    is_star: bool = False
    in_try: bool = False  # inside try/except (optional dependency)
    type_checking: bool = False  # inside `if TYPE_CHECKING:`
    in_function: bool = False  # a lazy import inside a function body
    version_checked: bool = False  # only reached after the code looked at the Python version


@dataclass
class DynamicImport:
    """A literal module name passed to importlib.import_module()."""

    module: str
    line: int
    in_try: bool = False


@dataclass
class AttrRef:
    base: str  # local name the attribute is read from
    attr: str
    line: int


@dataclass
class NameUse:
    name: str
    line: int


@dataclass
class HiddenUse:
    """A load of a name that the module binds, but only in a scope the load cannot see."""

    name: str
    line: int
    bound_line: int


@dataclass
class Module:
    path: str
    name: str  # dotted module name; the repo relative path for TypeScript and JavaScript
    language: str = "python"  # "python" | "typescript" | "javascript"
    # Exported name -> (source path, source name). Local exports name this
    # module; reexports name the module they forward to. Empty for Python,
    # where `dunder_all` and imports carry the same facts.
    exports: dict[str, tuple[str, str]] = field(default_factory=dict)
    has_star_reexport: bool = False  # `export * from "./x"`: lookups are unknown
    export_unknown: bool = False  # ambient blocks, `export =`, dynamic CommonJS
    is_package: bool = False  # __init__.py
    is_test: bool = False
    is_entry: bool = False  # has `if __name__ == "__main__"`
    parse_error: str | None = None
    parse_error_line: int = 0
    importable: bool = True  # False for files whose path is not a module name (scripts/build-docs.py)
    symbols: dict[str, Symbol] = field(default_factory=dict)  # qualname -> Symbol
    imports: list[ImportRef] = field(default_factory=list)
    attr_refs: list[AttrRef] = field(default_factory=list)
    name_loads: list[NameUse] = field(default_factory=list)
    bound_names: set[str] = field(default_factory=set)  # every name bound anywhere in the module
    hidden_loads: list[HiddenUse] = field(default_factory=list)
    top_bound: set[str] = field(default_factory=set)  # names bound at module level
    # Every identifier read (names and attrs), except a module-level function that names itself in its own body.
    referenced_names: set[str] = field(default_factory=set)
    string_refs: set[str] = field(default_factory=set)  # identifiers mentioned inside string constants
    dunder_all: list[str] | None = None
    dunder_all_lines: dict[str, int] = field(default_factory=dict)  # name in `__all__` -> its line
    dunder_all_partial: bool = False  # `__all__` also uses `other.__all__`, `__all__.remove(name)` or the like
    has_star_import: bool = False
    has_module_getattr: bool = False
    dynamic_imports: bool = False  # importlib / pkgutil / __import__ usage
    dynamic_import_calls: list[DynamicImport] = field(default_factory=list)
    uses_logging: bool = False
    print_calls: list[int] = field(default_factory=list)
    bare_excepts: list[int] = field(default_factory=list)  # not those that end in a plain `raise`
    suppressions: dict[int, set[str]] = field(default_factory=dict)  # line -> rule ids ("*" = all)
    file_suppressions: set[str] = field(default_factory=set)  # whole-file rule ids ("*" = all)
    lines: int = 0
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    name_calls: list[NameCall] = field(default_factory=list)
    member_accesses: list[MemberAccess] = field(default_factory=list)
    member_stores: list[MemberAccess] = field(default_factory=list)  # `receiver.attr = ...`, `+=` included
    context_uses: list[MemberAccess] = field(default_factory=list)  # `with X():` -> attr is the needed `__enter__`
    markers: list[Marker] = field(default_factory=list)
    foreign_attr_stores: set[str] = field(default_factory=set)  # `obj.x = ...` where obj is not self/cls

    def top_level(self) -> list[Symbol]:
        return [s for s in self.symbols.values() if "." not in s.qualname]


@dataclass
class Finding:
    rule: str
    severity: Severity
    path: str
    line: int
    message: str
    hint: str = ""
    symbol: str = ""

    def to_dict(self) -> dict:
        return {
            "rule": self.rule,
            "severity": self.severity.value,
            "path": self.path,
            "line": self.line,
            "message": self.message,
            "hint": self.hint,
            "symbol": self.symbol,
        }
