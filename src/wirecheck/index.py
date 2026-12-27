"""Project index: every module, class and callable, and who references what.

The index is the map of the territory that the contract checks are evaluated against.
Every lookup that can be undecidable for static analysis answers ``None`` ("unknown")
instead of guessing, so callers can stay silent.
"""

from __future__ import annotations

import builtins
import concurrent.futures
import contextlib
import enum
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field, is_dataclass
from dataclasses import fields as dataclass_fields
from pathlib import Path

from . import __version__
from .config import Config, cache_dir
from .gitdiff import StagedTree, decode_source
from .model import (
    AttrRef,
    CallSite,
    ClassInfo,
    DynamicImport,
    HiddenUse,
    ImportRef,
    Marker,
    MemberAccess,
    Module,
    NameCall,
    NameUse,
    ParamSpec,
    Symbol,
)
from .pyparse import parse_module

_CONFIG_SUFFIXES = {".toml", ".cfg", ".ini", ".yaml", ".yml", ".json", ".conf", ".ipynb"}  # notebooks import code too
_HANDLER_CONFIG_SUFFIXES = {".yaml", ".yml", ".json"}
_CONFIG_NAMES = {"setup.cfg", "Procfile", "Dockerfile", "Makefile", "tox.ini"}
# Matches start only at a word boundary and never backtrack, so long tokens (base64 in
# recorded test fixtures, minified JSON) cost linear time instead of quadratic.
_CONFIG_IDENT_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*+(?:[.:][A-Za-z_][A-Za-z0-9_]*+)+")
_CONFIG_SLASH_HANDLER_RE = re.compile(
    r"(?<![A-Za-z0-9_./:@-])"
    r"([A-Za-z_][A-Za-z0-9_]*+(?:/[A-Za-z_][A-Za-z0-9_]*+)++)\.([A-Za-z_][A-Za-z0-9_]*+)"
    r"(?![A-Za-z0-9_./:-])"
)
_NON_SYMBOL_EXTS = {
    "cfg", "conf", "css", "csv", "env", "gif", "gz", "htm", "html", "ico", "ini", "jpeg", "jpg",
    "js", "json", "lock", "log", "md", "pdf", "png", "py", "pyc", "rst", "sh", "sql", "svg",
    "tar", "toml", "ts", "txt", "wasm", "xml", "yaml", "yml", "zip",
}  # fmt: skip
_CACHE_SCHEMA = 37
_MODULE_DUNDERS = {
    "__file__",
    "__name__",
    "__doc__",
    "__path__",
    "__spec__",
    "__loader__",
    "__package__",
    "__dict__",
    "__builtins__",
    "__cached__",
    "__all__",
    "__annotations__",
    "__version__",
}
_PARALLEL_THRESHOLD = 200
_MAX_HOPS = 6

# Decorators that keep a function's signature as written.
SIGNATURE_PRESERVING_DECORATORS = {
    "staticmethod",
    "classmethod",
    "functools.cache",
    "cache",
    "functools.lru_cache",
    "lru_cache",
    "typing.final",
    "final",
    "typing.override",
    "override",
    "typing_extensions.override",
    "abstractmethod",
    "abc.abstractmethod",
    "deprecated",
    "typing_extensions.deprecated",
    "warnings.deprecated",
}

_ENUM_BASES = {
    "Enum",
    "IntEnum",
    "StrEnum",
    "Flag",
    "IntFlag",
    "enum.Enum",
    "enum.IntEnum",
    "enum.StrEnum",
    "enum.Flag",
    "enum.IntFlag",
    "ReprEnum",
    "enum.ReprEnum",
}
_TUPLE_BASES = {"NamedTuple", "typing.NamedTuple"}
_DICT_BASES = {"TypedDict", "typing.TypedDict", "typing_extensions.TypedDict"}
_NEUTRAL_BASES = {
    "object",
    "ABC",
    "abc.ABC",
    "Protocol",
    "typing.Protocol",
    "typing_extensions.Protocol",
    "Generic",
    "typing.Generic",
}


@dataclass(frozen=True)
class Ref:
    """What a name resolves to inside the project."""

    kind: str  # "module" | "class" | "function" | "method" | "value"
    fq: str  # fully qualified: "pkg.mod", "pkg.mod.Class", "pkg.mod.func", "pkg.mod.Class.meth"
    module: str  # the module that defines it
    qual: str = ""  # qualname inside the module ("" for modules)


# ------------------------------------------------------------------ discovery
def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    return out.stdout


def list_files(root: Path, cfg: Config) -> list[str]:
    """Repo-relative posix paths of candidate files, honouring .gitignore when possible."""
    listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    paths: list[str]
    if listed is not None:
        paths = [p for p in listed.split("\0") if p and (root / p).is_file()]
    else:
        paths = []
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = Path(dirpath).relative_to(root).as_posix()
            prefix = "" if rel_dir == "." else rel_dir + "/"
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not cfg.is_excluded(f"{prefix}{d}/x")]
            paths.extend(f"{prefix}{fn}" for fn in filenames)
    return sorted(p for p in paths if not cfg.is_excluded(p))


_MANIFEST_NAMES = {"pyproject.toml", "setup.py", "setup.cfg"}
_DEP_MANIFEST_NAMES = _MANIFEST_NAMES | {
    "Pipfile",
    "environment.yml",
    "environment.yaml",
    "hatch.toml",
    "tox.ini",
    "noxfile.py",
}
_MAX_MANIFEST_DIRS = 200
_IMPORT_RE = re.compile(r"^[ \t]*(?:from[ \t]+([A-Za-z_][\w.]*)[ \t]+import\b|import[ \t]+([A-Za-z_][\w.]*))", re.M)


def _parent(path: str) -> str:
    return path.rpartition("/")[0] or "."


def _package_dirs(py_files: list[str]) -> set[str]:
    return {_parent(p) for p in py_files if p.rsplit("/", 1)[-1] == "__init__.py"}


def _top_package_dirs(py_files: list[str]) -> set[str]:
    """Package directories whose parent is not itself a package."""
    pkgs = _package_dirs(py_files)
    return {d for d in pkgs if d != "." and _parent(d) not in pkgs}


def _in_tests_or_excluded(d: str, cfg: Config) -> bool:
    probe = f"{d}/x.py" if d != "." else "x.py"
    return cfg.is_test(probe) or cfg.is_excluded(probe)


def manifest_dirs(files: list[str], names: set[str] = _DEP_MANIFEST_NAMES) -> list[str]:
    """Directories (repo-relative, "." for the root) holding a packaging or dependency manifest."""
    found: set[str] = set()
    for f in files:
        base = f.rsplit("/", 1)[-1]
        if (
            base in names
            or (base.startswith("requirements") and base.endswith((".txt", ".in", ".lock")))
            or (
                names is _DEP_MANIFEST_NAMES
                and base.startswith(("environment", "conda"))
                and base.endswith((".yml", ".yaml"))
            )
        ):
            found.add(_parent(f))
    return sorted(found, key=lambda d: (d.count("/"), d))[:_MAX_MANIFEST_DIRS]


def _manifest_roots(py_files: list[str], files: list[str], cfg: Config) -> list[str]:
    """`packages/alpha/` (or its `src/`) when it has its own pyproject/setup and holds a package."""
    tops = _top_package_dirs(py_files)
    out: list[str] = []
    for d in manifest_dirs(files, _MANIFEST_NAMES):
        if d == "." or _in_tests_or_excluded(d, cfg) or d in _package_dirs(py_files):
            continue
        for cand in (f"{d}/src", d):
            if any(_parent(t) == cand for t in tops):
                out.append(cand)
                break
    return out


def _imported_package_parents(py_files: list[str], sources: dict[str, str], roots: list[str], cfg: Config) -> list[str]:
    """Parents of top-level packages that project code imports by their bare name.

    `tools/mypkg/__init__.py` makes `tools` a source root only when some file imports
    `mypkg` and none imports `tools.mypkg`.
    """
    candidates: dict[str, set[str]] = {}  # bare package name -> parent directories
    for t in _top_package_dirs(py_files):
        parent = _parent(t)
        if parent in roots or parent == "." or _in_tests_or_excluded(parent, cfg):
            continue
        if any(r != "." and parent.startswith(r + "/") for r in roots):
            continue  # already importable through an enclosing source root (e.g. src/ns_pkg/sub)
        name = t.rsplit("/", 1)[-1]
        if name.isidentifier():
            candidates.setdefault(name, set()).add(parent)
    candidates = {n: ps for n, ps in candidates.items() if len(ps) == 1}
    if not candidates:
        return []
    current_tops = {module_name_for(f, roots).split(".")[0] for f in py_files} - {""}
    imported: set[str] = set()
    for src in sources.values():
        for m in _IMPORT_RE.finditer(src):
            imported.add(m.group(1) or m.group(2))
    heads = {i.split(".")[0] for i in imported}
    out = []
    for name, parents in sorted(candidates.items()):
        parent = next(iter(parents))
        dotted_path = parent.replace("/", ".") + "." + name
        if (
            name in heads
            and name not in current_tops
            and not any(i == dotted_path or i.startswith(dotted_path + ".") for i in imported)
        ):
            out.append(parent)
    return out


def detect_source_roots(
    root: Path,
    py_files: list[str],
    cfg: Config,
    files: list[str] | None = None,
    sources: dict[str, str] | None = None,
) -> list[str]:
    """Directories that hold top-level packages, then the repo root.

    `src/`, `lib/` and `python/`; every directory with its own pyproject.toml, setup.py
    or setup.cfg that holds a package directly or in its `src/` (monorepos such as
    `packages/*/src/<pkg>`); and the parent of a top-level package that project code
    imports by its bare name.
    """
    if cfg.source_roots:
        return cfg.source_roots
    roots: list[str] = []
    for candidate in ("src", "lib", "python"):
        # A package (with __init__.py) or a namespace package (a sub-directory of .py files).
        if any(p.startswith(candidate + "/") and (p.endswith("__init__.py") or p.count("/") >= 2) for p in py_files):
            roots.append(candidate)
    roots.extend(r for r in _manifest_roots(py_files, files or [], cfg) if r not in roots)
    if sources is not None:
        roots.extend(_imported_package_parents(py_files, sources, roots, cfg))
    roots.append(".")
    return roots


def module_name_for(rel: str, source_roots: list[str]) -> str:
    """Dotted module name for a repo-relative path."""
    best = ""
    for sr in source_roots:
        if sr != "." and rel.startswith(sr + "/") and len(sr) > len(best):
            best = sr
    inner = rel[len(best) + 1 :] if best else rel
    parts = inner[:-3].split("/") if inner.endswith(".py") else inner.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if any(not p.isidentifier() for p in parts):
        return ""
    return ".".join(parts)


def script_module_name(rel: str) -> str:
    """A name for a file that is not importable (`scripts/build-docs.py`); it never collides."""
    return f"<{rel}>"


def module_name_or_script(rel: str, source_roots: list[str]) -> tuple[str, bool]:
    """(module name, importable) for a repo-relative path."""
    name = module_name_for(rel, source_roots)
    return (name, True) if name else (script_module_name(rel), False)


# --------------------------------------------------------------------- index
@dataclass
class ProjectIndex:
    root: Path
    config: Config
    source_roots: list[str]
    modules: dict[str, Module] = field(default_factory=dict)  # dotted name -> Module
    by_path: dict[str, Module] = field(default_factory=dict)
    # Files whose path is not a module name (`scripts/build-docs.py`): checked, never importable.
    scripts: dict[str, Module] = field(default_factory=dict)  # path -> Module
    manifests: list[str] = field(default_factory=list)  # directories with dependency manifests
    config_refs: set[str] = field(default_factory=set)
    text_files: list[str] = field(default_factory=list)
    top_packages: set[str] = field(default_factory=set)
    stats: dict = field(default_factory=dict)
    _ref_names: dict[str, set[str]] | None = None
    _path_modules: dict[str, Module] | None = None
    _path_tops: set[str] | None = None
    _classes: dict[str, tuple[Module, ClassInfo]] | None = None
    _subclasses: dict[str, set[str]] | None = None
    _foreign_stores: set[str] | None = None
    _base_cache: dict[str, list[Ref | None]] = field(default_factory=dict)
    # Loaded cache entries not consumed yet, keyed "sha:path:name". Entries are
    # popped as they are turned into modules, so a warm run does not retain a
    # serialized copy of every module next to the module itself.
    _parse_cache: dict[str, dict] = field(default_factory=dict)
    _parse_cache_keys: set[str] = field(default_factory=set)  # keys present in the cache file
    # Modules to persist, by cache key. These are references to modules the
    # index already holds; they are serialized one at a time on save, never
    # kept as a second serialized copy while the index is live.
    _parse_used: dict[str, Module] = field(default_factory=dict)
    _cache_dirty: bool = False
    use_cache: bool = True
    staged_tree: StagedTree | None = None

    def has_file(self, rel: str) -> bool:
        if self.staged_tree is not None:
            return rel in self.staged_tree.blobs
        return (self.root / rel).is_file()

    # ------------------------------------------------------------ parse cache
    def parse_cached(self, source: str, rel: str, name: str, is_test: bool) -> Module:
        """Parse `source`, reusing an earlier parse of identical content at the same path.

        The returned module is a fresh copy: callers may mutate it (the base
        revision lookup sets `importable`) without touching the indexed module
        or what will be written to the cache.
        """
        key = _cache_key(source, rel, name, is_test)
        used = self._parse_used.get(key)
        if used is not None:
            return _module_from_dict(_module_to_dict(used))
        entry = self._parse_cache.pop(key, None)
        if entry is not None:
            try:
                mod = _module_from_dict(entry)
            except (KeyError, TypeError, ValueError):
                pass
            else:
                self._parse_used[key] = mod
                return _module_from_dict(_module_to_dict(mod))
        mod = parse_module(source, rel, name, is_test=is_test)
        if not self.use_cache:
            return mod
        self.remember(key, mod)
        return _module_from_dict(_module_to_dict(mod))

    def remember(self, key: str, mod: Module) -> None:
        if self.use_cache:
            self._parse_used[key] = mod
            self._cache_dirty = True

    def save_cache(self) -> None:
        """Persist parses used in this run (stale entries are dropped)."""
        if self.use_cache and (self._cache_dirty or set(self._parse_used) != self._parse_cache_keys):
            _save_cache(self.root, self._parse_used)
            # Entries that were never used are gone from the file too, so the
            # loaded copies can go. Used parses stay reachable as modules.
            self._parse_cache = {}
            self._parse_cache_keys = set(self._parse_used)
            self._cache_dirty = False

    # ------------------------------------------------------------ modules
    @property
    def path_modules(self) -> dict[str, Module]:
        """Modules by their dotted path from the repository root (`src.app.util`).

        Projects that run from the repository root import through the source directory
        itself (`from src.app import x`); those imports must resolve too.
        """
        if self._path_modules is None:
            out: dict[str, Module] = {}
            for rel, mod in self.by_path.items():
                parts = rel[:-3].split("/") if rel.endswith(".py") else rel.split("/")
                if parts and parts[-1] == "__init__":
                    parts = parts[:-1]
                if parts and all(p.isidentifier() for p in parts):
                    out.setdefault(".".join(parts), mod)
            self._path_modules = out
        return self._path_modules

    def is_project_module(self, dotted: str) -> bool:
        if not dotted:
            return False
        top = dotted.split(".")[0]
        if top in self.top_packages:
            return True
        if self._path_tops is None:
            self._path_tops = {k.split(".")[0] for k in self.path_modules if "." in k}
        return top in self._path_tops

    def resolve(self, dotted: str) -> Module | None:
        found = self.modules.get(dotted)
        if found is None and dotted.startswith("<"):
            found = self.scripts.get(dotted[1:-1])
        if found is None and dotted:
            found = self.path_modules.get(dotted)
        return found

    def exists_near(self, importer_path: str, top: str) -> bool:
        """`top.py` or a `top/` directory next to the importer or in any directory above it.

        Scripts, tests run by pytest, and apps that add their folder to `sys.path` import
        such modules by bare name; wirecheck cannot know which, so these are never errors.
        """
        if self.staged_tree is not None:
            for parent in Path(importer_path).parents:
                if (
                    self.has_file((parent / f"{top}.py").as_posix())
                    or (parent / top).as_posix() in self.staged_tree.directories
                ):
                    return True
            return False
        here = (self.root / importer_path).parent
        root = self.root.resolve()
        while True:
            if (here / f"{top}.py").is_file() or (here / top / "__init__.py").is_file() or (here / top).is_dir():
                return True
            if here.resolve() == root or here.parent == here:
                return False
            here = here.parent

    def is_ignored(self, rel_paths: list[str]) -> bool:
        """True when git ignores any of these paths (generated code, build output)."""
        if not rel_paths:
            return False
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.root), "check-ignore", "--no-index", "-z", "--stdin"],
                input="\0".join(rel_paths),
                capture_output=True,
                encoding="utf-8",
                errors="surrogateescape",
                timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return bool(proc.stdout.strip())

    def module_at(self, path: str) -> Module | None:
        """The parsed file at a repo-relative path, importable or not."""
        return self.by_path.get(path) or self.scripts.get(path)

    def every_module(self) -> list[Module]:
        """Every parsed file: importable modules and scripts."""
        return [*self.by_path.values(), *self.scripts.values()]

    def module_defines(self, mod: Module, name: str) -> bool | None:
        """True/False if `name` is (not) available from `mod`; None when it cannot be known."""
        if mod.dunder_all and name in mod.dunder_all:
            return True
        return self.module_binds(mod, name)

    def module_binds(self, mod: Module, name: str) -> bool | None:
        """Like `module_defines`, without taking the word of `__all__` for it."""
        if name in mod.symbols or name in mod.top_bound or name in _MODULE_DUNDERS:
            return True
        if f"{mod.name}.{name}" in self.modules:
            return True  # submodule
        if mod.has_star_import or mod.has_module_getattr or mod.parse_error:
            return None
        return False

    def referencing_modules(self, name: str) -> set[str]:
        """Modules that read identifier `name` anywhere (names, attributes, strings, __all__)."""
        if self._ref_names is None:
            refs: dict[str, set[str]] = {}
            for m in self.modules.values():
                for ident in m.referenced_names | m.string_refs | set(m.dunder_all or []):
                    refs.setdefault(ident, set()).add(m.name)
            self._ref_names = refs
        return self._ref_names.get(name, set())

    def importers_of(self, target: str) -> set[str]:
        """Modules that import `target` (as a module, from it, or one of its submodules)."""
        module = self.modules.get(target)
        sibling_dir = None
        if module is not None and "." in target and not module.is_package:
            parent = _parent(module.path)
            if not self.has_file(f"{parent}/__init__.py"):
                sibling_dir = parent
        bare_target = target.rsplit(".", 1)[-1]
        out: set[str] = set()
        for m in self.modules.values():
            # Running a script adds its own directory to the import path.
            same_script_dir = sibling_dir is not None and _parent(m.path) == sibling_dir
            for imp in m.imports:
                full = f"{imp.module}.{imp.name}" if imp.name and imp.name != "*" else ""
                if (
                    imp.module == target
                    or imp.module.startswith(target + ".")
                    or full == target
                    or (same_script_dir and imp.module == bare_target)
                ):
                    out.add(m.name)
        out.discard(target)
        return out

    def config_mentions(self, module: str, name: str | None = None) -> bool:
        if name is None:
            return any(r == module or r.startswith((module + ".", module + ":")) for r in self.config_refs)
        return f"{module}.{name}" in self.config_refs or f"{module}:{name}" in self.config_refs

    def all_symbols(self) -> list[Symbol]:
        return [s for m in self.modules.values() for s in m.symbols.values()]

    # ------------------------------------------------------------ name resolution
    def _import_binding(self, mod: Module, name: str) -> ImportRef | None:
        """The single import that binds `name` in `mod`, or None (absent or ambiguous)."""
        found = [
            imp
            for imp in mod.imports
            if not imp.is_star
            and (imp.alias == name or (imp.name is None and "." in imp.alias and imp.alias.split(".")[0] == name))
        ]
        targets = {(i.module, i.name, i.alias) for i in found}
        if len(targets) != 1:
            return None
        return found[0]

    def resolve_local(self, mod: Module, name: str, hops: int = 0) -> Ref | None:
        """What a bare name means in `mod` (definition or import), or None if unknown/external."""
        if hops > _MAX_HOPS:
            return None
        if name in mod.classes:
            return Ref("class", f"{mod.name}.{name}", mod.name, name)
        sym = mod.symbols.get(name)
        if sym is not None and sym.kind == "function":
            return Ref("function", f"{mod.name}.{name}", mod.name, name)
        if sym is not None:
            return Ref("value", f"{mod.name}.{name}", mod.name, name)
        imp = self._import_binding(mod, name)
        if imp is None:
            return None
        if imp.name is None:
            target = imp.module if imp.alias == name else imp.module.split(".")[0]
            return Ref("module", target, target) if target in self.modules else None
        full = f"{imp.module}.{imp.name}"
        if full in self.modules:
            return Ref("module", full, full)
        return self.resolve_export(imp.module, imp.name, hops + 1)

    def resolve_export(self, module: str, name: str, hops: int = 0) -> Ref | None:
        """What `from module import name` gives, following re-exports."""
        target = self.modules.get(module)
        if target is None or hops > _MAX_HOPS:
            return None
        if f"{module}.{name}" in self.modules and name not in target.symbols:
            return Ref("module", f"{module}.{name}", f"{module}.{name}")
        return self.resolve_local(target, name, hops)

    def resolve_dotted(self, mod: Module, dotted: str) -> Ref | None:
        """Resolve `a.b.c` as written in `mod` to a project entity, or None."""
        parts = dotted.split(".")
        ref = self.resolve_local(mod, parts[0])
        for part in parts[1:]:
            if ref is None:
                return None
            if ref.kind == "module":
                sub = f"{ref.fq}.{part}"
                ref = Ref("module", sub, sub) if sub in self.modules else self.resolve_export(ref.fq, part)
            elif ref.kind == "class":
                owner = self.lookup_member_owner(ref.fq, part)
                if owner is None:
                    return None
                owner_mod, info = self.class_info(owner)
                if part in info.methods:
                    ref = Ref("method", f"{owner}.{part}", owner_mod.name, f"{info.name}.{part}")
                else:
                    return None
            else:
                return None
        return ref

    def resolve_type(self, mod: Module, type_expr: str) -> str | None:
        """Fully qualified project class for a receiver type, or None."""
        if type_expr.startswith("@class:"):
            fq = f"{mod.name}.{type_expr[7:]}"
            return fq if self.class_info(fq) else None
        ref = self.resolve_dotted(mod, type_expr)
        return ref.fq if ref is not None and ref.kind == "class" else None

    # ------------------------------------------------------------ classes
    @property
    def classes(self) -> dict[str, tuple[Module, ClassInfo]]:
        if self._classes is None:
            self._classes = {
                f"{m.name}.{name}": (m, info)
                for m in [*self.modules.values(), *self.scripts.values()]
                for name, info in m.classes.items()
            }
        return self._classes

    def class_info(self, fq: str) -> tuple[Module, ClassInfo] | None:
        return self.classes.get(fq)

    def class_bases(self, fq: str) -> list[Ref | None]:
        """Project bases of a class; None entries are bases that are external or unresolvable.

        Neutral bases (object, ABC, Protocol, Generic) are dropped; builtin, enum and
        tuple-like bases are returned as kind "builtin" so member lookups can use them.
        """
        if fq in self._base_cache:
            return self._base_cache[fq]
        entry = self.class_info(fq)
        out: list[Ref | None] = []
        if entry is not None:
            mod, info = entry
            for base in info.bases:
                core = base.split("[")[0]
                if core in _NEUTRAL_BASES:
                    continue
                if core in _ENUM_BASES or core in _TUPLE_BASES or core in _DICT_BASES:
                    out.append(Ref("builtin", core, "builtins"))
                    continue
                ref = self.resolve_dotted(mod, core) if core and core != "?" else None
                if ref is not None and ref.kind == "class":
                    out.append(ref)
                elif (
                    ref is None
                    and core in vars(builtins)
                    and isinstance(vars(builtins)[core], type)
                    and self._import_binding(mod, core) is None
                    and core not in mod.top_bound
                ):
                    out.append(Ref("builtin", core, "builtins"))
                else:
                    out.append(None)
        self._base_cache[fq] = out
        return out

    @property
    def subclasses(self) -> dict[str, set[str]]:
        if self._subclasses is None:
            subs: dict[str, set[str]] = {}
            for fq in self.classes:
                for b in self.class_bases(fq):
                    if b is not None and b.kind == "class":
                        subs.setdefault(b.fq, set()).add(fq)
            self._subclasses = subs
        return self._subclasses

    def descendants(self, fq: str) -> set[str]:
        out: set[str] = set()
        stack = [fq]
        while stack:
            for child in self.subclasses.get(stack.pop(), set()):
                if child not in out:
                    out.add(child)
                    stack.append(child)
        return out

    def is_mixin(self, fq: str) -> bool:
        """A class meant to be combined with others that supply some of its attributes."""
        name = fq.rsplit(".", 1)[-1]
        if name.endswith(("Mixin", "Mixins")):
            return True
        for child in self.subclasses.get(fq, set()):
            entry = self.class_info(child)
            if entry is not None and len(entry[1].bases) > 1:
                return True
        return False

    @property
    def foreign_attr_stores(self) -> set[str]:
        if self._foreign_stores is None:
            self._foreign_stores = (
                set().union(*(m.foreign_attr_stores for m in self.modules.values())) if self.modules else set()
            )
        return self._foreign_stores

    @staticmethod
    def _builtin_has(base: str, name: str) -> bool:
        if base in _ENUM_BASES:
            # IntEnum, IntFlag and StrEnum members are ints / strs too.
            kind = getattr(enum, base.rsplit(".", 1)[-1], enum.Enum)
            return hasattr(kind, name) or name in ("name", "value", "_name_", "_value_")
        if base in _TUPLE_BASES:
            return hasattr(tuple, name) or name in ("_fields", "_field_defaults", "_asdict", "_replace", "_make")
        if base in _DICT_BASES:
            return hasattr(dict, name)
        obj = vars(builtins).get(base)
        return obj is not None and hasattr(obj, name)

    def class_has_member(self, fq: str, name: str, _seen: frozenset[str] = frozenset()) -> bool | None:
        """True/False if instances of `fq` have attribute `name`; None when it cannot be known."""
        entry = self.class_info(fq)
        if entry is None or fq in _seen:
            return None
        _, info = entry
        if info.dynamic or "__new__" in info.methods:
            return None
        if name in info.own_members() or (name.startswith("__") and name.endswith("__") and name not in ("__enter__", "__aenter__")):
            return True
        unknown = False
        for base in self.class_bases(fq):
            if base is None:
                unknown = True
            elif base.kind == "builtin":
                if self._builtin_has(base.fq, name):
                    return True
            else:
                found = self.class_has_member(base.fq, name, _seen | {fq})
                if found:
                    return True
                if found is None:
                    unknown = True
        return None if unknown else False

    def class_members(self, fq: str, _seen: frozenset[str] = frozenset()) -> set[str]:
        entry = self.class_info(fq)
        if entry is None or fq in _seen:
            return set()
        out = set(entry[1].own_members())
        for base in self.class_bases(fq):
            if base is not None and base.kind == "class":
                out |= self.class_members(base.fq, _seen | {fq})
        return out

    def lookup_member_owner(self, fq: str, name: str, _seen: frozenset[str] = frozenset()) -> str | None:
        """The project class in `fq`'s ancestry (depth-first, in base order) that defines `name`."""
        entry = self.class_info(fq)
        if entry is None or fq in _seen:
            return None
        if name in entry[1].own_members():
            return fq
        for base in self.class_bases(fq):
            if base is not None and base.kind == "class":
                found = self.lookup_member_owner(base.fq, name, _seen | {fq})
                if found:
                    return found
        return None

    def method_spec(self, class_fq: str, name: str) -> tuple[str, ParamSpec, str, Symbol] | None:
        """(owner fq, spec, method kind, symbol) for a method that can be call-checked, else None."""
        owner = self.lookup_member_owner(class_fq, name)
        if owner is None:
            return None
        mod, info = self.class_info(owner)  # type: ignore[misc]
        spec = info.methods.get(name)
        if spec is None:
            return None
        sym = mod.symbols.get(f"{info.name}.{name}")
        if sym is None or not _signature_trusted(sym):
            return None
        return owner, spec, info.method_kinds.get(name, "instance"), sym

    def constructor_spec(self, class_fq: str, _seen: frozenset[str] = frozenset()) -> tuple[ParamSpec, str] | None:
        """Parameters accepted by `Class(...)`, and how to bind them; None when unknowable.

        Returns (spec, mode) where mode is "init" (bind skipping self), "fields" (only reject
        unknown keywords and surplus positionals), "dict" (a TypedDict: only reject unknown
        keywords) or "none" (takes no arguments).
        """
        entry = self.class_info(class_fq)
        if entry is None or class_fq in _seen:
            return None
        mod, info = entry
        if info.dynamic or "__new__" in info.methods:
            return None
        if "__init__" in info.methods:
            sym = mod.symbols.get(f"{info.name}.__init__")
            spec = info.methods["__init__"]
            if spec is None or sym is None or not _signature_trusted(sym):
                return None
            return spec, "init"
        bases = self.class_bases(class_fq)
        if any(b is not None and b.kind == "builtin" and b.fq in _ENUM_BASES for b in bases):
            return None
        if info.dataclass_like:
            positional: list[str] = []
            kwonly: list[str] = []
            mode = "fields"
            for b in bases:
                if b is None or b.kind == "builtin" and b.fq not in _TUPLE_BASES | _DICT_BASES:
                    return None
                if b.kind == "builtin" and b.fq in _DICT_BASES:
                    mode = "dict"  # a TypedDict also takes a mapping positionally
                if b.kind == "class":
                    parent = self.constructor_spec(b.fq, _seen | {class_fq})
                    if parent is None or parent[1] not in ("fields", "dict"):
                        return None
                    if parent[1] == "dict":
                        mode = "dict"
                    positional.extend(parent[0].positional)
                    kwonly.extend(parent[0].kwonly)
            if "" in info.init_names.values():
                return None
            for f in info.fields:
                name = info.init_names.get(f, f)
                is_kw = f in info.kw_only
                if name in positional or name in kwonly:  # redeclared: keeps its place unless it changes kind
                    if (name in kwonly) == is_kw:
                        continue
                    (kwonly if name in kwonly else positional).remove(name)
                (kwonly if is_kw else positional).append(name)
            if info.kw_only_unknown:  # counting every field as positional is still an upper bound
                positional, kwonly = positional + kwonly, []
            return ParamSpec(positional=positional, n_required=0, kwonly=kwonly), mode
        for b in bases:
            if b is None or b.kind == "builtin":
                return None
            parent = self.constructor_spec(b.fq, _seen | {class_fq})
            if parent is None:
                return None
            return parent
        return ParamSpec(), "none"


def _signature_trusted(sym: Symbol) -> bool:
    """A decorator other than a known signature-preserving one may change what a callable accepts."""
    return all(
        d in SIGNATURE_PRESERVING_DECORATORS or d.endswith((".setter", ".getter", ".deleter")) for d in sym.decorators
    )


# --------------------------------------------------------------------- caching
def _cache_path(root: Path) -> Path:
    return cache_dir(root) / "parse.json"


_SET_FIELDS = (
    "bound_names",
    "top_bound",
    "referenced_names",
    "string_refs",
    "foreign_attr_stores",
    "file_suppressions",
)


def _spec(d: dict | None) -> ParamSpec | None:
    return ParamSpec(**d) if d is not None else None


class _Deferred(list):
    """A list built from cached data on first use.

    Most checks read a module's calls and references only for changed files, so a warm run
    on a large repository should not rebuild millions of objects it never looks at.
    """

    __slots__ = ("_make", "_raw")

    def __init__(self, raw=(), make=None):
        if make is None:
            super().__init__(raw)
            self._raw, self._make = None, None
        else:
            super().__init__()
            self._raw, self._make = raw, make

    def _load(self) -> None:
        if self._make is not None:
            make, raw = self._make, self._raw
            self._make = self._raw = None
            super().extend(make(x) for x in raw)

    def __iter__(self):
        self._load()
        return super().__iter__()

    def __len__(self):
        self._load()
        return super().__len__()

    def __bool__(self):
        self._load()
        return super().__len__() > 0

    def __getitem__(self, i):
        self._load()
        return super().__getitem__(i)

    def __contains__(self, x):
        self._load()
        return super().__contains__(x)

    def __reversed__(self):
        self._load()
        return super().__reversed__()

    def __eq__(self, other):
        self._load()
        return super().__eq__(other)

    __hash__ = None  # lists are unhashable

    def __repr__(self):
        self._load()
        return super().__repr__()

    def __reduce__(self):
        return (list, (list(self),))


def _call_site(row: list) -> CallSite:
    return CallSite(*row)


def _name_call(row: list) -> NameCall:
    return NameCall(row[0], _call_site(row[1]), row[2])


def _member_access(row: list) -> MemberAccess:
    return MemberAccess(
        row[0], row[1], row[2], row[3], _call_site(row[4]) if row[4] else None, tuple(row[5]) if row[5] else None
    )


def _module_from_dict(d: dict) -> Module:
    d = dict(d)
    d["symbols"] = {k: Symbol(**{**v, "params": _spec(v.get("params"))}) for k, v in d["symbols"].items()}
    d["imports"] = [ImportRef(**i) for i in d["imports"]]
    d["attr_refs"] = _Deferred(d["attr_refs"], lambda a: AttrRef(a[0], a[1], a[2]))
    d["name_loads"] = _Deferred(d["name_loads"], lambda n: NameUse(n[0], n[1]))
    d["hidden_loads"] = [HiddenUse(**h) for h in d["hidden_loads"]]
    d["dynamic_import_calls"] = [DynamicImport(**c) for c in d.get("dynamic_import_calls", [])]
    d["classes"] = {
        k: ClassInfo(
            **{
                **v,
                "methods": {mk: _spec(mv) for mk, mv in v["methods"].items()},
                "class_attrs": set(v["class_attrs"]),
                "instance_attrs": set(v["instance_attrs"]),
                "read_only": set(v["read_only"]),
            }
        )
        for k, v in d["classes"].items()
    }
    d["name_calls"] = _Deferred(d["name_calls"], _name_call)
    d["member_accesses"] = _Deferred(d["member_accesses"], _member_access)
    d["member_stores"] = _Deferred(d["member_stores"], _member_access)
    d["context_uses"] = _Deferred(d["context_uses"], _member_access)
    d["markers"] = [Marker(**mk) for mk in d["markers"]]
    for key in _SET_FIELDS:
        d[key] = set(d[key])
    d["exports"] = {k: (v[0], v[1]) for k, v in d.get("exports", {}).items()}
    d["suppressions"] = {int(k): set(v) for k, v in d["suppressions"].items()}
    return Module(**d)


_FIELD_NAMES: dict[type, tuple[str, ...]] = {}


def _plain(value):
    """A JSON ready copy of a model value, without deepcopying or mutating it.

    Containers are copied shallowly and nested dataclasses become dicts, so the
    result can be dumped or turned back into a module while the original stays
    untouched. An unloaded `_Deferred` list already holds plain rows, so it
    serializes from those instead of materializing every object just to save.

    The deferred fields are stored as positional rows, not one dict per
    record. A warm run keeps those rows until a check reads them, and on a
    large tree the dict form was most of the retained memory: hundreds of
    thousands of small dicts with the same keys, where a row is one list.
    """
    if isinstance(value, AttrRef):
        return [value.base, value.attr, value.line]
    if isinstance(value, NameUse):
        return [value.name, value.line]
    if isinstance(value, CallSite):
        row = [value.line, value.nargs, list(value.kwnames), value.star, value.kwstar, value.expects_error]
        return [*row, value.end_line]
    if isinstance(value, NameCall):
        return [value.callee, _plain(value.call), value.arg_type]
    if isinstance(value, MemberAccess):
        return [
            value.receiver,
            value.type_expr,
            value.attr,
            value.line,
            _plain(value.call) if value.call else None,
            value.value_use,
        ]
    if isinstance(value, _Deferred):
        if value._make is not None:
            return list(value._raw)
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    cls = type(value)
    names = _FIELD_NAMES.get(cls)
    if names is None:
        if not is_dataclass(value) or isinstance(value, type):
            return value
        names = tuple(f.name for f in dataclass_fields(value))
        _FIELD_NAMES[cls] = names
    return {name: _plain(getattr(value, name)) for name in names}


def _module_to_dict(m: Module) -> dict:
    d = _plain(m)
    d["suppressions"] = {str(k): sorted(v) for k, v in m.suppressions.items()}
    return d


def _cache_key(source: str, rel: str, name: str, is_test: bool) -> str:
    digest = hashlib.sha1(source.encode("utf-8", errors="replace")).hexdigest()
    return f"{digest}:{rel}:{name}:{int(is_test)}"


def _load_cache(root: Path) -> dict:
    try:
        data = json.loads(_cache_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != _CACHE_SCHEMA or data.get("version") != __version__:
        return {}
    files = data.get("files", {})
    return files if isinstance(files, dict) else {}


def _save_cache(root: Path, entries: dict[str, Module]) -> None:
    """Write the cache one module at a time.

    Building one dict and one JSON string for the whole cache would briefly
    hold a second serialized copy of every module on top of the index, which
    is exactly the peak a cold run on a large repository cannot afford. The
    file format is unchanged.
    """
    p = _cache_path(root)
    with contextlib.suppress(OSError):
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"cache.{os.getpid()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(f'{{"schema": {_CACHE_SCHEMA}, "version": {json.dumps(__version__)}, "files": {{')
                for i, (key, mod) in enumerate(entries.items()):
                    if i:
                        fh.write(", ")
                    fh.write(json.dumps(key))
                    fh.write(": ")
                    fh.write(json.dumps(_module_to_dict(mod)))
                fh.write("}}")
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        tmp.replace(p)


# ------------------------------------------------------------------- building
def _read_sources(root: Path, py_files: list[str], overrides: dict[str, str | None], cfg: Config) -> dict[str, str]:
    """Repo-relative path -> source text of every Python file small enough to index."""
    out: dict[str, str] = {}
    for rel in py_files:
        if rel in overrides:
            out[rel] = overrides[rel] or ""
            continue
        try:
            raw = (root / rel).read_bytes()
        except OSError:
            continue
        if len(raw) <= cfg.max_file_bytes:
            out[rel] = decode_source(raw)
    return out


_ParseJob = tuple[str, str, str, bool]


def _parse_chunk(jobs: list[_ParseJob]) -> list[dict]:
    return [_module_to_dict(parse_module(src, rel, name, is_test=is_test)) for src, rel, name, is_test in jobs]


def _parse_serial(jobs: list[_ParseJob]):
    """Yield parsed modules, releasing each source text as it is consumed."""
    for i, job in enumerate(jobs):
        jobs[i] = None  # type: ignore[assignment]
        source, rel, name, is_test = job
        yield parse_module(source, rel, name, is_test=is_test)


def _parse_many(jobs: list[_ParseJob]):
    """Yield parsed modules in job order, streaming instead of listing them.

    Only a bounded window of chunks is in flight, so finished results and
    source texts are released as the caller consumes them rather than being
    held for the whole repository. Any pool failure falls back to serial
    parsing for the chunks not yielded yet.
    """
    workers = min(8, os.cpu_count() or 1)
    if len(jobs) < _PARALLEL_THRESHOLD or workers <= 1:
        yield from _parse_serial(jobs)
        return
    chunks = [jobs[i : i + 16] for i in range(0, len(jobs), 16)]
    jobs.clear()
    done = 0  # chunks already yielded
    try:
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=workers)
    except Exception:  # noqa: BLE001 - pool could not start; serial parsing below
        pool = None
    if pool is not None:
        try:
            pending: dict[int, concurrent.futures.Future] = {}
            submitted = 0
            while done < len(chunks):
                try:
                    while submitted < len(chunks) and len(pending) < workers * 2:
                        pending[submitted] = pool.submit(_parse_chunk, chunks[submitted])
                        submitted += 1
                    mods = [_module_from_dict(d) for d in pending.pop(done).result()]
                except Exception:  # noqa: BLE001 - any pool failure falls back to serial parsing below
                    break
                chunks[done] = []
                done += 1
                yield from mods
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    for chunk in chunks[done:]:
        yield from _parse_serial(chunk)


def build_index(
    root: Path,
    cfg: Config,
    overrides: dict[str, str | None] | None = None,
    use_cache: bool = True,
    *,
    staged_tree: StagedTree | None = None,
) -> ProjectIndex:
    """Index the project at `root`.

    `overrides` maps repo-relative paths to replacement source (None drops the file);
    it is used to build an index of another revision in memory.
    """
    root = root.resolve()
    overrides = overrides or {}
    if staged_tree is None:
        files = sorted(set(list_files(root, cfg)) | {p for p, s in overrides.items() if s is not None})
    else:
        files = sorted(p for p in staged_tree.blobs if not cfg.is_excluded(p))
    py_files = [f for f in files if f.endswith(".py") and not (f in overrides and overrides[f] is None)]
    text_files = [p for p in files if Path(p).suffix in _CONFIG_SUFFIXES or Path(p).name in _CONFIG_NAMES]
    if staged_tree is None:
        sources = _read_sources(root, py_files, overrides, cfg)
    else:
        sources = staged_tree.read(py_files, cfg.max_file_bytes)
        config_text = staged_tree.read(text_files, cfg.max_file_bytes)
    roots = detect_source_roots(root, py_files, cfg, files=files, sources=sources)
    index = ProjectIndex(root=root, config=cfg, source_roots=roots)
    index.manifests = manifest_dirs(files)
    index.staged_tree = staged_tree

    index.use_cache = use_cache
    index._parse_cache = _load_cache(root) if use_cache else {}
    index._parse_cache_keys = set(index._parse_cache)
    ready: dict[str, Module] = {}
    jobs: list[_ParseJob] = []
    keys: dict[str, str] = {}
    hits = 0
    for rel, source in sources.items():
        name, _importable = module_name_or_script(rel, roots)
        is_test = cfg.is_test(rel)
        key = _cache_key(source, rel, name, is_test)
        keys[rel] = key
        # Pop the entry: once it is a module, keeping the serialized form too
        # would double the memory of every cache hit for the whole run.
        entry = index._parse_cache.pop(key, None)
        if entry is not None:
            try:
                mod = _module_from_dict(entry)
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                pass
            else:
                ready[rel] = mod
                index._parse_used[key] = mod
                hits += 1
                continue
        jobs.append((source, rel, name, is_test))
    # Source texts of cache hits are dead now; misses live on in their job
    # until the streaming parser consumes them.
    del sources
    parsed = len(jobs)
    for mod in _parse_many(jobs):
        ready[mod.path] = mod
        index.remember(keys[mod.path], mod)
    del jobs, keys

    for rel in sorted(ready):
        mod = ready[rel]
        if mod.name.startswith("<"):
            mod.importable = False
            index.scripts[rel] = mod
            continue
        existing = index.modules.get(mod.name)
        if existing is None or (existing.is_test and not mod.is_test):
            index.modules[mod.name] = mod
        index.by_path[rel] = mod

    index.top_packages = {name.split(".")[0] for name in index.modules}
    index.text_files = text_files
    for rel in text_files:
        if staged_tree is not None:
            text = config_text.pop(rel, "")
        else:
            try:
                if (root / rel).stat().st_size > cfg.max_file_bytes:
                    continue
                text = (root / rel).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        index.config_refs.update(_CONFIG_IDENT_RE.findall(text))
        if Path(rel).suffix.lower() in _HANDLER_CONFIG_SUFFIXES:
            for mod_path, func in _CONFIG_SLASH_HANDLER_RE.findall(text):
                if func.lower() in _NON_SYMBOL_EXTS:
                    continue
                mod = index.modules.get(mod_path.replace("/", ".")) or index.by_path.get(f"{mod_path}.py")
                if mod is not None and (func in mod.symbols or func in mod.top_bound):
                    index.config_refs.add(f"{mod.name}.{func}")

    index.stats = {"modules": len(index.by_path), "parsed": parsed, "cache_hits": hits}
    return index
