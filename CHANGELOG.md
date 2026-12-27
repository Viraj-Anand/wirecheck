# Changelog

## Unreleased

**New**
- WC202 warns about an old call that passes parameters by position after they changed places (#260).
- `# wirecheck: ignore-file` before the first statement silences a whole file, `# wirecheck: ignore-file[WC104]` only
  the named rules (#213).
- `fail_on = "never"` works in the settings too: findings are reported, nothing fails or blocks the agent from
  stopping (#223).
- Ignore comments take rule names as well as IDs, such as `ignore[unknown-member]` (#222).

**Important fixes**
- WC104 reports a name that only another scope defines, such as a local of another function or a class attribute
  used without `self.` (#232).
- An ignore comment with a rule name, a space before the bracket or a typo no longer silences every rule on its line
  (#222). Only a comment without a bracket does. Findings that such a comment hid by accident will show up now.
- A mistake in the settings no longer switches the agent hooks off without a word. They still let the agent go on, and
  say what is wrong and that nothing was checked (#217).
- The Stop hook lets the agent stop after one retry when it only words the same false claim differently. A test run
  that failed in the meantime counts as a new problem (#215).
- `check --files` refuses a path outside the project with exit code 2. Before, `../x.py` gave a clean result without a
  check (#218).

**Fewer false alarms**
- WC101 knows modules that git ignores on Windows too, such as a generated `_version.py` (#225).
- WC102 reads `tox.ini` and `noxfile.py` (#210), more names for conda files such as `environment-dev.yml`, and
  `dependencies: [a, b]` on one line (#208).
- WC104 knows `__cached__` (#219).
- WC402 leaves an old TODO alone that only moved, in the same file or to another one (#220).

**Catches more**
- WC105 reports an assignment to a property that has no setter, such as `cart.vat = 0` (#320).
- WC105 reports `with Box():` when a project class defines no `__enter__` (`__aenter__` for `async with`) (#316).
- WC201 finds a wrong field name in `dataclasses.replace(...)` and in `_replace(...)` of a `NamedTuple` (#212).
- WC203 finds a removed or renamed name that `__all__` of its module still lists (#226).
- WC403 finds a test, or a test file, whose new name pytest does not collect (#221).
- A normal comment no longer backs the claim that docstrings were added (#207).
- Claims about more kinds of files are checked, such as `.vue`, `.svelte`, `.ipynb`, `.tf`, `.csv` and `.env.example`
  (#224).

Thanks to @osamaPY, @moaedsamer, @Viraj-Anand, @KaranDev316, @om-kulkarni1281 and @IamWasee for these pull requests.

## 0.5.0 (2026-12-25)

**Safer against the change it checks**
- The GitHub Action no longer runs a `pip` module that lies in the checked project (#209, like all four points here).
- New hooks that call `python -m wirecheck` use `-P`, so they do not import from the project. A hook you already have
  keeps its command: if it holds `-m wirecheck`, put `-P` before the `-m`.
- The caches moved out of the project into your user cache folder, so a pull request cannot bring a cache that hides
  findings. `.wirecheck/cache.json` and `.wirecheck/history.json` can be deleted.
- The agent hooks and the Action use wirecheck's settings from before the change. `check --settings-from-base` does the
  same by hand.

**Fewer false alarms**
- WC101 stays silent when the import is expected to fail: inside `with pytest.raises(ImportError)`,
  `assertRaises(ImportError)` or `suppress(ImportError)`.
- WC101 leaves Cython modules (`.pyx`) alone (#171).
- WC102 reads the requirements files named in `[tool.setuptools.dynamic]` (#173).
- WC302 counts an import between two scripts in the same folder (#196).
- WC402 leaves normal words such as "split the sample data" and "501 Not Implemented" alone (#170).
- WC403 reports a skip inside an `if` as a warning, like `skipif` (#172).
- WC501 leaves method names alone that a base class prescribes (#148).
- WC505 accepts a test file with another name when it imports the new module (#175).
- "All tests pass" claims: `npm t`, `cargo t`, `nose2`, Behave, AVA and Cypress are known test commands (#169), and a
  compacted Claude Code conversation keeps its earlier test runs (#192).

**Catches more**
- WC101 finds `from app.Users import find` on Windows and macOS when the file is `users.py` (#171).
- WC101 finds missing modules in `importlib.import_module("...")` (#165).
- WC301 reports a function that only calls itself (#174).
- WC403 does not count assertions after a `return` or inside a `try` that hides the failure (#166).
- WC403 reports a deleted test when a new one with a similar name has fewer assertions (#193).
- WC403 notices a new `raise SkipTest` (#163).
- WC404 knows `PYTEST_VERSION` and `PYTEST_XDIST_WORKER` (#164).
- "Deleted `x.py`" must be a real deletion, not an edit (#162). A failed test run is no longer hidden by a later one in
  the same command (#194).

**Windows**
- `check` and the hooks work when the path of the repository has non-English letters. Before, the Stop hook let every
  change pass there (#190).
- Printing a name such as `नाम` to a pipe or a file no longer ends in an error (#168, #206).

**Other**
- `check --format junit` writes a JUnit report (#158). It stays valid XML when a finding contains control characters.
- Claims about files with non-English names in backticks are read as a whole (#151).
- Error messages name the setting whose value makes no sense (#149), and WC100 names the running Python version (#161).
- GitHub annotations about the agent's message no longer name `<agent report>` as a file (#152).
- Less memory when the cache is warm: 613 MB instead of 814 MB at the peak on a large project (#160).
- A page for almost every rule under `docs/rules` (#154, #155, #156, #157).
- `wirecheck install git` keeps an exact copy of a hook that it replaces (#189), also when you changed our own hook,
  and never overwrites an older copy (#191).

Thanks to @ShashankS1011, @IamWasee, @osamaPY, @KaranDev316, @MhDTam, @moaedsamer, @Anshieee and @lw-liuwang for the
pull requests in this release.

## 0.4.0 (2026-12-25)

**Important fixes**
- The final check of the Claude Code, Gemini CLI and Cursor hooks now sees what the agent committed. Before, an agent
  that committed its work before stopping was never blocked.
- `uvx wirecheck install ...` writes `uvx wirecheck` into the hook. Before, it wrote a command that no longer existed
  when uvx was done, so the hook did nothing.

**New**
- `check --select WC101,WC102` runs only these rules, `--ignore WC304` leaves rules out for one run. IDs and names
  both work, and `--select` also runs a rule that is off by default (#120).
- `wirecheck install cursor` adds hooks to Cursor (#53). They follow Cursor's documentation; nobody has reported a run
  inside Cursor itself yet.
- Settings with a value of the wrong type are refused with the name of the setting (#116). `severity` accepts rule
  names as well as IDs (#61).
- `check` with a path that is neither on disk nor in the change exits with code 2 (#58).

**Fewer false alarms**
- WC102 looks into the project's own virtual environment (`VIRTUAL_ENV`, `.venv`, `venv`). Before, a package that was
  installed only there was an error when wirecheck ran through uvx, pipx or a global install.
- Python files that are input for tests (`tests/data/...` without an `__init__.py`) are not judged.
- WC102 reads more dependency declarations: `setup.cfg` written on one line (#57), conda packages with a channel (#59),
  files included with `-r` (#62), Hatch environments (#64), UTF-16 requirements files, also with `--staged` (#141),
  and names such as `install_requires=REQS` in `setup.py` (#145).
- WC102 knows more packages whose import name is different (#63) and the standard library modules of newer
  Pythons (#123).
- WC401 follows import aliases of `ABC` and `Protocol` (#124).
- WC502 leaves `print(..., file=...)` alone, unless it prints to standard output (#142).
- WC503 leaves a bare `except` alone when it ends in `raise` (#140).

**Catches more**
- WC105 and WC201 follow a class with an all-capital name, such as `DB()` (#144).
- WC403 notices a module-level skip that switches off a whole test file (#66).
- "All tests pass" claims: Mocha's "N failing" is a failed run (#118), and a run of 0 tests proves nothing (#119).
- `#[test]` lines in Rust source files count as added tests (#117).

**Windows**
- The hooks, `--report -` and the MCP server read their input as UTF-8. Before, a curly quote in the agent's message
  switched the hook off without a word (#122).
- The installers accept a settings file with a byte order mark and keep non-English text readable (#121).

**Other**
- `check` says so when no Python file changed, instead of only "no findings".
- Indexing needs less memory: 153 MB instead of 275 MB at the peak on a project with 1,017 files (#51).
- Design for a TypeScript front end, and the module resolver it needs. No rule uses it yet (#52).

Thanks to @ShashankS1011, @M-Nabeegh, @s0um1kx, @Vuap12, @2000gautammehta-cell, @ds0008, @blazze-dev,
@shoubhitroy-create, @Falconspy6015, @zakehowell, @osamaPY, @MhDTam, @llnzfr, @KaranDev316, @IamWasee and
@Ashwani219 for the pull requests in this release.

## 0.3.0
- `wirecheck` with no arguments answers "the agent says done, can I trust it?" from the Claude Code logs on your
  machine: how often a test passed, failed or never ran after the last code edit, and how often the agent looked
  at its own diff, per model and effort. `wirecheck trust --days N` sets the period (default 30). Without logs it
  still prints the help text.
- `wirecheck install statusline` shows the same answer for the current session in Claude Code's status bar. It
  makes a backup of `settings.json` and never replaces a status line you already have.
- `wirecheck trend` shows the agent's habits by week and by model from the same logs: tests after the last edit, looks
  at its own diff, reads per code edit, partial test runs, and test runs piped so that the exit status is lost. A
  change is listed only when five sessions stand on each side of it.
- "Tests pass" claims: Node's `ℹ pass 14` lines count, and the Jest or Vitest total decides over an unrelated
  `ERROR` in the output.
- `wirecheck install gemini` adds hooks to Gemini CLI: a fast check after every file write and a full check before the
  agent finishes (#48).
- wirecheck works with the pre-commit framework: use the `wirecheck` hook from this repository (#50). pre-commit runs it
  in its own environment, so a package that is not declared in your project is a WC102 error there; declare it, or
  list it in `known_packages`. It checks staged changes only, so `pre-commit run --all-files` in CI checks nothing.
- WC401 reports `raise NotImplemented` as a placeholder, like `raise NotImplementedError` (#55).
- WC104 no longer reports `WindowsError` on Linux and macOS (#54).
- `check --output` with a path that cannot be written is a usage error, not an internal error (#56).
- SARIF file paths with spaces, `#` or non-ASCII letters are valid URIs (#49).
- CI also tests Python 3.14 and 3.15 (#22).

## 0.2.0
- "Tests pass" claims are judged on how agents really run tests. Runs through the PowerShell tool,
  `cd app` + newline + `pytest`, `timeout`, `coverage run`, `dotnet test` and similar runners now count; a subagent,
  an MCP command tool or an unknown script gives `unknown` instead of an error; editing the README after
  the tests no longer makes the run stale. "All tests pass" after only `-k`, `--lf` or one test file is now
  WC601. The failure modes come from anthropics/claude-code#104504.
- `wirecheck demo` checks a sample change before and after a fix in a temporary repository.
- `check --staged` reads imports, caller signatures, dependency manifests and rule settings
  from the Git index, including files outside a path filter.
- Report checks show backed, unknown, unbacked and contradicted claims in text, Markdown
  and JSON. They handle the first commit, reverted edits, zero failures, dry runs and
  missing results. A missing `--transcript` file is now a usage error.
- CLI, MCP and hooks skip Python indexing for clean or non-Python diffs while still checking
  reports. Parse cache entries distinguish test files from application code.
- New rule family **Claims**: WC601 unbacked-claim and WC602 contradicted-claim check the agent's own
  report against the diff and, in the Claude Code Stop hook, against the transcript (did a test run
  after the last edit, and did it pass). `check --report FILE|-`, `check --transcript FILE`, and a
  `report` argument on the MCP `wirecheck_check` tool.
- Claims study on 341 held-out agent PR descriptions, pre-registered; precision target not met;
  report and draft labels in `bench/results/claims_heldout.md`.
- Evaluation scripts read `gh` output as UTF-8 (Windows).
- CI runs the tests on Windows and macOS too; two hook tests no longer depend on the platform or on
  where the temp directory lives.
- WC201 knows attrs `__init__` names: private fields are passed without the leading underscore
  (`_host` -> `host=`), `alias=` is honoured, and `x = attr.ib()` fields without an annotation count.
- WC201 no longer counts `field(init=False)` (dataclasses and attrs) or the dataclass `_: KW_ONLY` marker
  as constructor parameters, so passing an `init=False` field is caught and the hint shows the real signature.
- WC201 catches too many positional arguments to dataclasses, attrs classes and NamedTuples, counting
  keyword-only fields (`_: KW_ONLY`, `kw_only=True` on the field or the decorator) as keyword-only.
- `check --format gitlab` writes a GitLab Code Quality report (#14).
- `wirecheck explain` without a rule lists every rule with its defaults (#17).
- Documentation pages for WC100 to WC105 (#18).

## 0.1.1 (2026-12-15)
- First release on PyPI (`pip install wirecheck`), published from GitHub Actions with trusted publishing.
- README hero image and badges; pull request template.

## 0.1.0 (2026-12-13)
First release.
- 27 contract rules in five families: existence, interface, wiring, honesty, style.
- `check`, `context`, `map`, `contracts`, `explain`, `install`, `hook`, `mcp` commands.
- Claude Code Stop and PostToolUse hooks, git pre-commit hook, GitHub Action with SARIF, MCP server.
- Co-change mining from git history (ROSE-style association rules).
- Evaluated on 448 agent pull requests and 480 human commits; reports and hand labels in
  `bench/results/`.
- Precision fixes found by those studies: monorepos with several packages of the same name,
  namespace distributions (`poetry-core` provides `poetry.core`), dependencies declared in
  sub-directories, extras and `.in`/`.lock` files, common import-name aliases, gettext's
  `_`, pyflakes `noqa: F821`, calls expected to raise `TypeError` in tests.
- Large repositories: a linear-time scan of config files and lazy cache loading (Azure SDK
  for Python: about 3 minutes cold, 36 s warm).
- A broken `pyproject.toml` in the checked repository is ignored with a warning.
