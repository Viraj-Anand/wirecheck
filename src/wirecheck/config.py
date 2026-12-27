"""Configuration: `[tool.wirecheck]` in pyproject.toml, or a `.wirecheck.toml` file."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .model import Severity

DEFAULT_EXCLUDE = [
    ".git/*",
    "*/.git/*",
    ".venv/*",
    "venv/*",
    "*/.venv/*",
    "*/venv/*",
    "env/*",
    ".tox/*",
    "*/.tox/*",
    ".nox/*",
    "*/.nox/*",
    "build/*",
    "dist/*",
    "*/dist/*",
    "*/node_modules/*",
    "node_modules/*",
    "*.egg-info/*",
    "*/__pycache__/*",
    ".wirecheck/*",
    "site-packages/*",
    "*/site-packages/*",
]

# Files that frameworks or tools load by convention: never "unwired".
DEFAULT_ENTRY_GLOBS = [
    "setup.py",
    "noxfile.py",
    "tasks.py",
    "fabfile.py",
    "manage.py",
    "conftest.py",
    "*/conftest.py",
    "docs/*",
    "doc/*",
    "*/migrations/*",
    "*/__main__.py",
    "__main__.py",
    "scripts/*",
    "script/*",
    "bin/*",
    "tools/*",
    "examples/*",
    "example/*",
    "benchmarks/*",
    "bench/*",
    "*/management/commands/*",
    "*/alembic/versions/*",
    "alembic/versions/*",
    "*/settings.py",
    "*/settings/*",
    "*/wsgi.py",
    "*/asgi.py",
    "*/urls.py",
    "*/admin.py",
    "*/apps.py",
    "*/models.py",
    "*/signals.py",
    "*/templatetags/*",
    "*/plugins/*",
    "*/hooks/*",
]

DEFAULT_TEST_GLOBS = [
    "tests/*",
    "test/*",
    "*/tests/*",
    "*/test/*",
    "test_*.py",
    "*/test_*.py",
    "*_test.py",
    "*/*_test.py",
    "conftest.py",
    "*/conftest.py",
    "testing/*",
]

ALL_RULES = {
    # existence
    "WC100": "syntax-error",
    "WC101": "unresolved-import",
    "WC102": "unknown-package",
    "WC103": "unresolved-module-attribute",
    "WC104": "undefined-name",
    "WC105": "unknown-member",
    # interface
    "WC201": "bad-call",
    "WC202": "broken-caller",
    "WC203": "dangling-reference",
    # wiring
    "WC301": "orphan-symbol",
    "WC302": "unwired-module",
    "WC303": "missed-registration",
    "WC304": "co-change-missed",
    "WC305": "orphan-method",
    "WC306": "duplicate-helper",
    "WC307": "reinvented-helper",
    # honesty
    "WC401": "placeholder-implementation",
    "WC402": "give-up-marker",
    "WC403": "test-weakened",
    "WC404": "test-special-casing",
    # style
    "WC501": "naming-drift",
    "WC502": "print-in-logging-codebase",
    "WC503": "bare-except-drift",
    "WC504": "import-style-drift",
    "WC505": "missing-test",
    "WC506": "docstring-drift",
    "WC507": "type-hint-drift",
    # claims
    "WC601": "unbacked-claim",
    "WC602": "contradicted-claim",
}

# Baseline levels for the rule list. A check may lower the level for a particular
# finding, and project settings can override it.
DEFAULT_SEVERITY = {
    **dict.fromkeys(("WC100", "WC101", "WC102", "WC103", "WC104", "WC105"), Severity.ERROR),
    **dict.fromkeys(("WC201", "WC202", "WC203", "WC302", "WC303", "WC401", "WC403", "WC404", "WC602"), Severity.ERROR),
    **dict.fromkeys(
        ("WC301", "WC304", "WC306", "WC402", "WC501", "WC502", "WC503", "WC505", "WC601"), Severity.WARNING
    ),
    **dict.fromkeys(("WC305", "WC307", "WC504", "WC506", "WC507"), Severity.INFO),
}

DEFAULT_OFF = {"WC506", "WC507"}

RULE_DOCS = {
    "WC100": "A changed file does not parse, so no other rule can check it. "
    "Example: `def f(:` left behind by an interrupted edit. Reported as information only when the file "
    "did not parse before the change either.",
    "WC101": "An import names a project module or symbol that does not exist. "
    "Example: `from app.users import fetch_user` when app/users.py defines `get_user`.",
    "WC102": "A third-party package is imported that is neither installed nor declared as a dependency "
    "(error), or installed but undeclared (warning). Hallucinated package names are a supply-chain risk. "
    "Example: `import fastjsonx`.",
    "WC103": "An attribute is read from a project module that does not define it. "
    "Example: `utils.parse_dates(...)` when utils.py has `parse_date`.",
    "WC104": "A name is used that is never defined, imported or a builtin in that module. "
    "Example: calling `slugify(title)` without importing it.",
    "WC105": "A method or attribute is used on an object whose project class does not have it. "
    "Example: `self.repo.find_by_email(e)` when UserRepository only has `get_by_email`. "
    "Also an assignment to a property that has no setter, or to a field of a frozen class.",
    "WC201": "A project function, method or class is called with arguments it does not accept: an unknown "
    "keyword, too many positional arguments, or a missing required argument. "
    "Example: `create_user(email, role='admin')` when the signature is `create_user(email, name=None)`.",
    "WC202": "The change edits a signature and an existing call site elsewhere no longer fits it. "
    "Example: adding a required `tenant` parameter to `charge()` while billing.py still calls `charge(amount)`.",
    "WC203": "The change removes or renames a symbol or module that other code still imports or calls, or a name "
    "that the `__all__` of its module still lists. "
    "Example: renaming `get_user` to `fetch_user` while api.py still imports `get_user`.",
    "WC301": "A new top-level function or class is never used anywhere in the project (or only by tests). "
    "Example: a new `send_invoice()` that no code path calls.",
    "WC302": "A new module is not imported anywhere and is not an entry point, script, test or "
    "framework-loaded file. Example: services/billing.py that nothing imports.",
    "WC303": "A new module sits beside siblings that one hub module registers, and the hub does not register it. "
    "Example: routers/billing.py missing from routers/__init__.py which imports every other router.",
    "WC304": "History shows file A almost always changes together with file B, the change touches A but not B. "
    "Example: models.py changed without serializers.py (changed together in 18 of 20 past commits).",
    "WC305": "A new method's name is used nowhere in the project. Example: a new `Cart.recalculate()` never called.",
    "WC306": "A new function is structurally identical to an existing one. "
    "Example: a new `_slug(s)` that copies `text.slugify(s)` line for line.",
    "WC307": "A new function has the same name and arity as an existing project function elsewhere. "
    "Example: a second `format_money(amount)` in views.py while utils.format_money exists.",
    "WC401": "A new function's body is only `pass`, `...`, a docstring, `raise NotImplementedError` or `raise NotImplemented` and it is not "
    "abstract. Example: `def refund(order): pass`.",
    "WC402": "New comments or docstrings show the work was left unfinished or faked: TODO, 'in a real "
    "implementation', 'for simplicity', 'placeholder', 'mock data', '... existing code ...'.",
    "WC403": "The change weakens tests: deletes a test, adds skip/xfail, removes assertions, or monkeypatches a "
    "function and asserts directly on it. Example: adding `@pytest.mark.skip` to the failing test.",
    "WC404": "Library code checks whether it runs under a test, a classic way to fake a passing test. "
    "Example: `if os.environ.get('PYTEST_CURRENT_TEST'): return 42`.",
    "WC501": "A new name breaks the naming style the project consistently uses for that kind of symbol. "
    "Example: `def getUser()` in a snake_case codebase.",
    "WC502": "New `print()` in library code of a project that logs. Example: `print('saved')` instead of `logger.info`.",
    "WC503": "New bare `except:` in a project that never uses them.",
    "WC504": "A relative import where the project uses absolute imports, or the reverse.",
    "WC505": "A new module has no paired test file where the project pairs every module with `test_<module>.py`.",
    "WC506": "A new public function has no docstring where the project documents nearly all of them (off by default).",
    "WC507": "A new public function is not type-annotated where the project annotates nearly all of them "
    "(off by default).",
    "WC601": "The agent's report claims work the change does not show. Example: 'Added tests for `parse_date`' "
    "when no test file changed, or 'Created `utils/retry.py`' when no such file is in the diff. Checked only when a "
    "report is given (`--report`, or the transcript in the Claude Code Stop hook).",
    "WC602": "The agent's report is contradicted by the evidence. Example: 'All tests pass' when no test command ran "
    "in the session, or the last run after the final edit failed; 'No breaking changes' while a changed signature "
    "breaks untouched callers (WC202/WC203).",
}


def match_any(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


@dataclass
class Config:
    root: Path
    source_roots: list[str] = field(default_factory=list)  # empty = auto-detect
    exclude: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDE))
    entry_globs: list[str] = field(default_factory=lambda: list(DEFAULT_ENTRY_GLOBS))
    test_globs: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_GLOBS))
    disable: set[str] = field(default_factory=set)
    enable: set[str] = field(default_factory=set)
    severity: dict[str, Severity] = field(default_factory=dict)
    fail_on: Severity | Literal["never"] = Severity.ERROR  # "never": report findings, never fail
    min_confidence: float = 0.8  # how consistent a convention must be before drift is reported
    min_support: int = 8  # how many examples a convention needs before it is trusted
    decorated_is_wired: bool = True  # a decorator usually registers a function somewhere
    known_packages: set[str] = field(default_factory=set)  # import names to always accept
    max_file_bytes: int = 1_500_000

    def is_excluded(self, rel: str) -> bool:
        return match_any(rel, self.exclude)

    def is_test(self, rel: str) -> bool:
        return match_any(rel, self.test_globs)

    def is_entry(self, rel: str) -> bool:
        return match_any(rel, self.entry_globs)

    def rule_enabled(self, rule: str) -> bool:
        name = ALL_RULES.get(rule, "")
        if rule in self.disable or name in self.disable:
            return False
        if rule in DEFAULT_OFF:
            return rule in self.enable or name in self.enable
        return True


def _rule_key(value: object) -> str:
    text = str(value).strip()
    return text.upper() if text.upper().startswith("WC") else text


def _fail_on(value: str) -> Severity | Literal["never"]:
    if value.lower() == "never":
        return "never"
    try:
        return Severity(value.lower())
    except ValueError:
        raise ValueError(f"fail_on: {value!r} is not a severity; use error, warning, info or never") from None


def _severity(setting: str, value: str) -> Severity:
    try:
        return Severity(value.lower())
    except ValueError:
        raise ValueError(f"{setting}: {value!r} is not a severity; use error, warning or info") from None


def _apply(cfg: Config, data: dict) -> None:
    for key in ("source_roots", "exclude", "entry_points", "tests", "disable", "enable", "known_packages"):
        if key in data:
            value = data[key]
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError(f"{key} must be a list of strings")

    if "source_roots" in data:
        cfg.source_roots = [str(p).strip("/") or "." for p in data["source_roots"]]
    if "exclude" in data:
        cfg.exclude = list(DEFAULT_EXCLUDE) + list(data["exclude"])
    if "entry_points" in data:
        cfg.entry_globs = list(DEFAULT_ENTRY_GLOBS) + list(data["entry_points"])
    if "tests" in data:
        cfg.test_globs = list(DEFAULT_TEST_GLOBS) + list(data["tests"])
    if "disable" in data:
        cfg.disable = {_rule_key(r) for r in data["disable"]}
    if "enable" in data:
        cfg.enable = {_rule_key(r) for r in data["enable"]}
    if "severity" in data:
        severity = data["severity"]
        if not isinstance(severity, dict) or not all(isinstance(level, str) for level in severity.values()):
            raise ValueError("severity must be a table of strings")
        rule_ids = {name: rule_id for rule_id, name in ALL_RULES.items()}
        cfg.severity = {rule_ids.get(k.lower(), k.upper()): _severity(f"severity.{k}", v) for k, v in severity.items()}
    if "fail_on" in data:
        if not isinstance(data["fail_on"], str):
            raise ValueError("fail_on must be a string")
        cfg.fail_on = _fail_on(data["fail_on"])
    if "min_confidence" in data:
        if type(data["min_confidence"]) not in (int, float):
            raise ValueError("min_confidence must be a number")
        if not 0 <= data["min_confidence"] <= 1:
            raise ValueError("min_confidence must be between 0 and 1")
        cfg.min_confidence = float(data["min_confidence"])
    if "min_support" in data:
        if type(data["min_support"]) is not int:
            raise ValueError("min_support must be an integer")
        if data["min_support"] < 1:
            raise ValueError("min_support must be at least 1")
        cfg.min_support = data["min_support"]
    if "decorated_is_wired" in data:
        if not isinstance(data["decorated_is_wired"], bool):
            raise ValueError("decorated_is_wired must be a boolean")
        cfg.decorated_is_wired = data["decorated_is_wired"]
    if "known_packages" in data:
        cfg.known_packages = {str(p) for p in data["known_packages"]}


def cache_dir(root: Path) -> Path:
    """Where the caches of this project live: outside it, so that a pull request cannot bring its own."""
    base = Path(
        os.environ.get("LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    )
    if not base.is_absolute():  # no home folder: this path cannot be created, so there is no cache
        base = Path(os.devnull).absolute()
    return base / "wirecheck" / hashlib.sha256(os.fsencode(root.resolve())).hexdigest()[:20]


def config_before(root: Path, base: str | None) -> tuple[Config, bool]:
    """The settings from before the change, and whether the change has other ones.

    Used where the author of the change must not be able to switch the check off with it.
    """
    from .gitdiff import resolve_base

    rev = resolve_base(root, base)
    if rev is None:  # nothing is committed yet
        return load_config(root), False
    cfg = load_config(root, rev=rev)
    try:
        return cfg, load_config(root) != cfg
    except SystemExit:  # the new settings are not even valid
        return cfg, True


def load_config(root: Path, *, staged: bool = False, rev: str | None = None) -> Config:
    """The settings in the working tree, in the index (`staged`) or in the commit `rev`."""
    cfg = Config(root=root)
    dedicated = root / ".wirecheck.toml"
    pyproject = root / "pyproject.toml"
    texts: dict[str, str] = {}
    if staged:
        from .gitdiff import StagedTree

        tree = StagedTree.load(root, dedicated.name, pyproject.name)
        texts = tree.read([dedicated.name, pyproject.name])
    elif rev is not None:
        from .gitdiff import decode_text, read_blobs

        blobs = {
            name: read_blobs(root, [f"{rev}:{name}"])[f"{rev}:{name}"] for name in (dedicated.name, pyproject.name)
        }
        texts = {name: decode_text(raw) for name, raw in blobs.items() if raw is not None}
    from_git = staged or rev is not None

    def exists(path: Path) -> bool:
        return path.name in texts if from_git else path.is_file()

    def read(path: Path) -> str:
        return texts[path.name] if from_git else path.read_text(encoding="utf-8-sig")

    if exists(dedicated):
        try:
            _apply(cfg, tomllib.loads(read(dedicated)))
        except (tomllib.TOMLDecodeError, ValueError, OSError) as exc:
            raise SystemExit(f"wirecheck: could not read configuration file {dedicated.name}: {exc}") from exc
    elif exists(pyproject):
        try:
            data = tomllib.loads(read(pyproject))
        except (tomllib.TOMLDecodeError, ValueError, OSError) as exc:
            # The project's own pyproject.toml is not ours to reject: warn and use the defaults.
            print(f"wirecheck: ignoring pyproject.toml, which is not valid TOML ({exc})", file=sys.stderr)
            return cfg
        try:
            _apply(cfg, data.get("tool", {}).get("wirecheck", {}))
        except ValueError as exc:
            raise SystemExit(f"wirecheck: invalid [tool.wirecheck] settings: {exc}") from exc
    return cfg
