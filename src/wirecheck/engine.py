"""The public engine: mine the repository's contracts and judge a change against them."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import claims, gitdiff
from .checks import CheckContext, build_base_modules, run_checks
from .config import Config, load_config
from .conventions import Conventions, find_hubs, mine
from .deps import DependencyOracle, declared_at
from .gitdiff import ChangeSet
from .index import ProjectIndex, build_index, list_files
from .model import Finding, Severity

# Rules cheap and local enough to run after every single edit.
FAST_RULES: set[str] = {"WC100", "WC101", "WC102", "WC103", "WC104", "WC105", "WC201", "WC401", "WC402", "WC404"}
_MIN_HISTORY_COMMITS = 20


@dataclass
class CheckResult:
    """The outcome of one `run_check`."""

    root: Path
    base: str | None
    findings: list[Finding]
    files_checked: list[str]
    duration_s: float
    stats: dict = field(default_factory=dict)
    contracts: Conventions = field(default_factory=Conventions)
    claim_verdicts: list[claims.Verdict] | None = None

    def failed(self, fail_on: Severity) -> bool:
        """True when any finding is at least as severe as `fail_on`."""
        return any(f.severity.rank >= fail_on.rank for f in self.findings)

    def counts(self) -> dict[str, int]:
        out = {"error": 0, "warning": 0, "info": 0}
        for f in self.findings:
            out[f.severity.value] += 1
        return out


def _project_root(root: Path) -> Path:
    root = Path(root).resolve()
    if (root / ".git").exists():
        return root
    try:
        return gitdiff.toplevel(root)
    except gitdiff.GitError:
        return root


def _collect(
    root: Path, cfg: Config, base: str | None, staged: bool, paths: list[str] | None, files: list[str] | None
) -> tuple[ChangeSet, bool]:
    """The change set and whether git was usable."""
    if files is not None:
        missing = missing_files(root, files)
        if missing:
            raise ValueError("--files: no such file: " + ", ".join(missing))
        return gitdiff.changes_for_files(root, files), False
    if not (root / ".git").exists() and not gitdiff.is_git_repo(root):
        if staged or base is not None:
            raise ValueError("--staged and --base require a Git working tree")
        if paths is not None:
            missing = _missing_paths(root, paths, set())
            if missing:
                raise ValueError("no such path: " + ", ".join(missing))
        listed = [p for p in list_files(root, cfg) if p.endswith(".py")]
        if paths is not None:
            wanted = gitdiff._normalise_paths(root, paths)
            listed = [p for p in listed if gitdiff._selected(p, wanted)]
        return gitdiff.changes_for_files(root, listed), False
    resolved = gitdiff.resolve_base(root, base) if base is not None else "HEAD"
    changes = gitdiff.collect_at_root(root, resolved, staged=staged, paths=paths)
    if paths is not None:
        missing = _missing_paths(root, paths, changes.touched)
        if missing:
            raise ValueError("no such path: " + ", ".join(missing))
    return changes, True


def _diff_evidence(root: Path, base: str | None, staged: bool) -> claims.Evidence:
    """Treat unavailable evidence as unknown, including on the initial commit."""
    ev = claims.Evidence()
    try:
        args = [
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-relative",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-U0",
        ]
        if staged:
            args.append("--cached")
        args.extend((base or gitdiff._empty_tree_id(root), "--"))
        ev.files = claims.parse_unified_diff(gitdiff._git(root, *args).decode("utf-8", "replace"))
        if not staged:
            untracked = gitdiff._git(root, "ls-files", "-z", "--others", "--exclude-standard")
            for raw in filter(None, untracked.split(b"\0")):
                rel = raw.decode("utf-8", "surrogateescape")
                path = root / rel
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > 1_000_000:
                    ev.files.append(claims.FileDiff(path=rel, status="added"))
                    ev.truncated = True
                    continue
                data = path.read_bytes()
                text = "" if b"\x00" in data[:8000] else data.decode("utf-8-sig", "replace")
                ev.files.append(claims.FileDiff(path=rel, status="added", added=text.splitlines()))
        reqs = [
            f
            for f in ev.files
            if f.added and claims.is_requirements(f.path) and (staged or not (root / f.path).is_symlink())
        ]
        if base and reqs:
            ev.known_dependencies = declared_at(root, base)
        staged_texts = gitdiff.read_blobs(root, [f":{f.path}" for f in reqs]) if staged else {}
        for f in reqs:
            raw = staged_texts.get(f":{f.path}") if staged else (root / f.path).read_bytes()
            f.text = None if raw is None else gitdiff.decode_text(raw)
    except (gitdiff.GitError, OSError):
        ev.truncated = True
    return ev


def _check_claims(
    root: Path,
    cfg: Config,
    changes: ChangeSet,
    has_git: bool,
    findings: list[Finding],
    report: str | None,
    transcript: str | Path | None,
    rules: set[str] | None,
    report_path: str | Path | None,
) -> list[claims.Verdict] | None:
    wanted = [
        r for r in (claims.UNBACKED, claims.CONTRADICTED) if cfg.rule_enabled(r) and (rules is None or r in rules)
    ]
    if not wanted:
        return None
    ev = _diff_evidence(root, changes.base, changes.staged) if has_git else claims.Evidence(truncated=True)
    ev.broken_callers = [f for f in findings if f.rule in ("WC202", "WC203")]
    if transcript is not None:
        try:
            final, edits, ev.test_runs = claims.read_transcript(transcript)
        except OSError as exc:
            raise ValueError(f"cannot read transcript {transcript}: {exc}") from exc
        if report is None:
            report = final
        # An attempted edit can have failed, been reverted, or never been staged.
        # Prefer the actual diff whenever it is available.
        if not has_git:
            ev.files.extend(edits)
    # Neither the report nor the log containing it may supply evidence for its claims.
    ignored = {Path(p).resolve() for p in (transcript, report_path) if p is not None}
    if report:
        ev.files = [
            f
            for f in ev.files
            if (not ignored or (root / f.path).resolve() not in ignored)
            and "\n".join(f.added).strip() != report.strip()
        ]
    verdicts, issues = claims.check_report(report or "", ev)
    for f in issues:
        if f.rule in wanted:
            f.severity = cfg.severity.get(f.rule, f.severity)
            findings.append(f)
    return verdicts


def missing_files(root: Path, files: list[str]) -> list[str]:
    """The given files that do not exist (relative paths are taken from the repository root)."""
    return [f for f in files if not (Path(f) if Path(f).is_absolute() else root / f).is_file()]


def _missing_paths(root: Path, paths: list[str], touched: set[str]) -> list[str]:
    """The given paths that are neither on disk nor matched by anything in the change."""
    missing: list[str] = []
    for raw in paths:
        pp = Path(raw)
        target = pp if pp.is_absolute() else root / pp
        try:
            norm = target.resolve().relative_to(root).as_posix()
        except ValueError:
            missing.append(raw)
            continue
        if (root / norm).exists():
            continue
        norm = norm.rstrip("/")
        if norm in ("", ".") or any(t == norm or t.startswith(norm + "/") for t in touched):
            continue
        missing.append(raw)
    return missing


def _history_loader(root: Path, use_cache: bool):
    def load():
        try:
            from .history import mine_history
        except ImportError:  # pragma: no cover - history is an optional component
            return None
        try:
            hist = mine_history(root, use_cache=use_cache)
        except Exception:  # noqa: BLE001 - history is advisory; never fail the gate on it
            return None
        return hist if hist.commits_used >= _MIN_HISTORY_COMMITS else None

    return load


def mine_contracts(
    root: Path, config: Config | None = None, use_cache: bool = True
) -> tuple[ProjectIndex, Conventions]:
    """Index the project and mine its contracts, without judging any change."""
    root = _project_root(root)
    cfg = config or load_config(root)
    index = build_index(root, cfg, use_cache=use_cache)
    index.save_cache()
    # Contracts describe the committed project: files that are new in the working tree
    # (often the agent's own work in progress) must not dilute them.
    pending: set[str] = set()
    if gitdiff.is_git_repo(root) and gitdiff.has_commits(root):
        try:
            pending = set(gitdiff.collect_changes(root, "HEAD").new_files)
        except gitdiff.GitError:
            pending = set()
    contracts = mine(index, pending)
    contracts.hubs = find_hubs(index, pending)
    return index, contracts


def run_check(
    root: Path,
    base: str | None = None,
    *,
    staged: bool = False,
    paths: list[str] | None = None,
    files: list[str] | None = None,
    rules: set[str] | None = None,
    config: Config | None = None,
    use_cache: bool = True,
    report: str | None = None,
    transcript: str | Path | None = None,
    include_contracts: bool = True,
    report_path: str | Path | None = None,
) -> CheckResult:
    """Judge the change in `root` (working tree vs `base`, the index, or explicit files).

    With `report` (the agent's own summary) or `transcript` (a Claude Code JSONL transcript,
    whose final message is the report), the claims in the report are checked too (WC6xx).
    Set include_contracts=False to skip mining on a clean or non-Python diff.
    """
    started = time.perf_counter()
    root = _project_root(root)
    if files is not None and (staged or base is not None or paths is not None):
        raise ValueError("--files cannot be combined with --staged, --base or path filters")
    cfg = config or load_config(root, staged=staged)
    changes, has_git = _collect(root, cfg, base, staged, paths, files)
    # CLI and hooks don't consume the contract map. No Python diff means no code rules to run.
    if not include_contracts and not changes.added_lines and not changes.deleted_files:
        result = CheckResult(root, changes.base, [], [], 0.0)
        if report is not None or transcript is not None:
            result.claim_verdicts = _check_claims(
                root, cfg, changes, has_git, result.findings, report, transcript, rules, report_path
            )
        result.duration_s = round(time.perf_counter() - started, 4)
        return result
    tree = gitdiff.StagedTree.load(root) if staged else None
    index = build_index(root, cfg, staged_tree=tree, use_cache=use_cache)
    changed = set(changes.changed_files)
    contracts = mine(index, exclude_paths=changed)
    ctx = CheckContext(
        index=index,
        changes=changes,
        contracts=contracts,
        deps=DependencyOracle(
            root, index.top_packages, cfg.known_packages, manifest_dirs=index.manifests, staged_tree=tree
        ),
        base_modules=build_base_modules(index, changes),
        hubs=find_hubs(index, set(changes.new_files)),
        history_loader=_history_loader(root, use_cache) if has_git else None,
        touched=changes.touched if has_git else None,
    )
    contracts.hubs = ctx.hubs
    findings = run_checks(ctx, rules) if changed or changes.deleted_files or changes.touched else []
    verdicts = None
    if report is not None or transcript is not None:
        verdicts = _check_claims(root, cfg, changes, has_git, findings, report, transcript, rules, report_path)
    index.save_cache()
    stats = dict(index.stats)
    stats.update({"changed_files": len(changed), "deleted_files": len(changes.deleted_files)})
    return CheckResult(
        root=root,
        base=changes.base,
        findings=findings,
        files_checked=sorted(changed),
        duration_s=round(time.perf_counter() - started, 4),
        stats=stats,
        contracts=contracts,
        claim_verdicts=verdicts,
    )
