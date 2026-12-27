"""Claim verification (WC601 unbacked-claim, WC602 contradicted-claim)."""

from __future__ import annotations

import json

import pytest

from helpers_repo import Repo, findings_for
from wirecheck import claims as C


def ev(*files: C.FileDiff, **kw) -> C.Evidence:
    return C.Evidence(files=list(files), **kw)


def kinds(message: str) -> list[tuple[str, str, str]]:
    return [(c.kind, c.verb, c.target) for c in C.extract_claims(message)]


def bad(message: str, evidence: C.Evidence) -> list[str]:
    return [f.rule for f in C.check_report(message, evidence)[1]]


SRC = C.FileDiff("app/users.py", added=["def get_user(uid):", "    return db.get(uid)"])
TEST = C.FileDiff("tests/test_users.py", status="added", added=["def test_get_user():", "    assert get_user(1)"])


# ------------------------------------------------------------- extraction
def test_extracts_the_common_claims():
    msg = """
## Summary
- Added `get_user` to `app/users.py`
- Added unit tests for the lookup
- Updated the README with usage
- Removed the `legacy_lookup` helper
- Renamed `fetch` to `fetch_user`
All tests pass.
"""
    got = kinds(msg)
    assert ("symbol", "add", "get_user") in got
    assert ("tests", "add", "") in got
    assert ("docs", "add", "readme") in got
    assert ("symbol", "remove", "legacy_lookup") in got
    assert ("symbol", "rename", "fetch") in got
    assert ("tests_pass", "", "") in got


def test_only_the_object_of_the_verb_is_a_claim():
    # `fetch_data` already exists: adding retries *to* it says nothing about it being new.
    assert kinds("Added retries to `fetch_data`") == []


def test_negations_plans_and_unchecked_boxes_are_not_claims():
    msg = """
- No tests were added
- We should add docs later
- [ ] Added tests that prove the fix
- TODO: update the README
"""
    assert kinds(msg) == []


def test_negation_after_the_first_clause_does_not_hide_the_claim():
    assert ("tests", "add", "") in kinds("Added tests to verify there is no premature stop")


def test_problem_sections_quotes_code_and_details_are_skipped():
    msg = """
## Problem
Added `ghost` caused a crash.
> Added `quoted` in the issue
```
Added `in_code`
```
<details><summary>Original prompt</summary>
Added `in_prompt`
</details>
"""
    assert kinds(msg) == []


def test_files_named_inside_commands_are_arguments_not_claims():
    assert kinds("Adds `tool compare urls.txt [--against URL]` to the CLI") == []


def test_dotfiles_and_bullet_paths():
    got = kinds("- `.github/workflows/ci.yml` - CI workflow\n- Add .pre-commit-config.yaml")
    assert ("file", "change", ".github/workflows/ci.yml") in got
    assert ("file", "add", ".pre-commit-config.yaml") in got


def test_backticked_non_ascii_paths_are_taken_whole():
    # issue #137: Hindi vowel signs are not \w, so _PATH matched only the tail of the name.
    assert kinds("Updated `app/नाम.py`") == [("file", "change", "app/नाम.py")]
    assert kinds("Updated `app/café.py`") == [("file", "change", "app/café.py")]
    assert bad("Updated `app/नाम.py`", ev(C.FileDiff("app/नाम.py", added=["x = 1"]))) == []
    assert kinds("Added `tool run app/नाम.py`") == []


def test_backticked_paths_without_combining_marks_keep_the_path_match():
    # Only a match that starts after a combining mark takes the whole backticked text.
    assert kinds("Updated `app\\x.py`") == [("file", "change", "x.py")]
    assert kinds("Updated `src/**/x.py`") == [("file", "change", "x.py")]
    assert kinds("Updated `--config=ruff.toml`") == [("file", "change", "ruff.toml")]
    assert kinds("Updated `https://example.com/docs/x.py`") == []
    assert bad("Updated `app\\x.py`", ev(C.FileDiff("x.py", added=["y = 1"]))) == []
    assert bad("Updated `--config=ruff.toml`", ev(C.FileDiff("ruff.toml", added=["a = 1"]))) == []


@pytest.mark.parametrize(
    "name",
    [
        "web/Cart.vue",
        "web/Cart.svelte",
        "notebooks/demo.ipynb",
        "proto/cart.proto",
        "infra/main.tf",
        "config/pom.xml",
        "build.gradle",
        "data/cart.csv",
        "schema/cart.graphql",
        "scripts/deploy.ps1",
        "assets/logo.svg",
        ".env.example",
    ],
)
def test_more_file_endings_are_paths_in_claims(name):
    assert kinds(f"Created `{name}`") == [("file", "add", name)]


def test_a_file_name_without_a_folder_is_not_a_symbol():
    assert kinds("Added `Cart.vue`") == [("file", "add", "Cart.vue")]


def test_an_example_host_is_not_a_file():
    assert kinds("Removed shop.example from the list") == []


def test_a_dotted_symbol_name_is_still_a_symbol():
    assert kinds("Added `cart.total`") == [("symbol", "add", "total")]


def test_template_type_of_change_box_is_not_a_compat_claim():
    assert kinds("- [x] Bug fix (non-breaking change which fixes an issue)") == []


def test_held_out_false_alarm_patterns_stay_silent():
    # From the held-out run (bench/results/claims_heldout.md): a negated file bullet, a tool
    # result, a file named in an aside, and a recommended test plan.
    msg = """
- `update_docu_links.py` - no changes (existing sources)
- `scripts/lint.py`: 0 errors, 0 warnings.
- Added `docs/memory.md` capturing the flow (logs, MEMORY.md promotion).

**Recommended Test Plan:**
2. Create test cases that reproduce each bug
"""
    assert kinds(msg) == [("file", "add", "docs/memory.md")]


# ---------------------------------------------------------------- verdicts
def test_backed_claims_are_silent():
    msg = "- Added `get_user`\n- Added tests for `get_user`\n- Updated `app/users.py`"
    assert bad(msg, ev(SRC, TEST)) == []


def test_tests_claimed_but_no_test_file_changed():
    assert bad("Added comprehensive unit tests.", ev(SRC)) == ["WC601"]


def test_rust_test_attribute_backs_a_tests_claim_outside_a_test_path():
    # Issue #112: Rust unit tests live next to the code, not under tests/.
    src = C.FileDiff("src/parser.rs", added=["#[cfg(test)]", "mod tests {", "    #[test]", "    fn parses() {"])
    assert bad("Added unit tests for the parser.", ev(src)) == []


def test_tokio_test_attribute_counts_as_well():
    src = C.FileDiff("src/client.rs", added=["#[tokio::test]", "async fn fetches() {"])
    assert bad("Added unit tests.", ev(src)) == []


def test_rust_source_without_a_test_attribute_is_still_no_test_file():
    src = C.FileDiff("src/parser.rs", added=["#[cfg(test)]", "mod tests {", "    fn helper() {}"])
    assert bad("Added unit tests for the parser.", ev(src)) == ["WC601"]


def test_test_count_far_above_what_the_diff_adds():
    _, f = C.check_report("Added 12 new tests.", ev(SRC, TEST))
    assert [x.rule for x in f] == ["WC601"] and "adds 1 test function" in f[0].message


@pytest.mark.parametrize(
    "path, line",
    [
        ("spec/cart_spec.rb", "  it 'adds' do"),
        ("test/cart_test.rb", 'test "adds" do'),
        ("test/cart_test.exs", '  test "adds" do'),
        ("test/cart_test.exs", '  test "adds", %{cart: cart} do'),
        ("test/cart.bats", '@test "adds" {'),
        ("CartTests.swift", "    func testAdds() {"),
        ("CartTest.php", "    public function testAdds(): void"),
        ("CartTests.cs", "    [Fact]"),
        ("CartTests.cs", "    [Test]"),
        ("CartTests.cs", '    [Fact(Skip = "slow")]'),
        ("cart_test.cpp", "TEST(Cart, Adds) {"),
        ("cart_test.cpp", "TEST_F(Cart, Adds) {"),
        ("cart.test.js", '  it.only("adds", () => {'),
        ("cart.test.js", '  it.skip("adds", () => {'),
    ],
)
def test_counts_new_test_definitions_across_frameworks(path, line):
    diff = C.FileDiff(path, added=[line] * 3)
    (verdict,), findings = C.check_report("Added 3 tests.", ev(diff))
    assert verdict.status == "backed" and not findings


def test_ordinary_lines_in_test_files_do_not_count_as_definitions():
    lines = ['test "$status" -eq 0', "func setup() {", "[TestFixture]", "TEST_HELPER(x)", '// it.skip("adds")']
    lines.append("func testServer(t *testing.T) *Server {")  # a Go helper, not a test
    (verdict,), _ = C.check_report("Added tests.", ev(C.FileDiff("tests/helpers", added=lines)))
    assert verdict.status == "unknown"


def test_parametrized_tests_are_not_counted_short():
    t = C.FileDiff("tests/test_x.py", added=["@pytest.mark.parametrize('a', range(12))", "def test_x(a):"])
    assert bad("Added 12 new tests.", ev(t)) == []


def test_file_claimed_but_absent():
    assert bad("- Created `scripts/backcompat/compare.py`", ev(SRC)) == ["WC601"]


def test_misnamed_symbol_gets_the_closest_real_name():
    src = C.FileDiff("a.py", added=["    def _set_trv_calibration_defaults(self, trv):"])
    _, f = C.check_report("Extract `_set_calibration_defaults()` helper", ev(src))
    assert f and "`_set_trv_calibration_defaults`" in f[0].message


def test_removed_symbol_must_be_in_removed_lines():
    removed = C.FileDiff("a.py", removed=["def legacy_lookup(x):"])
    assert bad("Removed `legacy_lookup`", ev(removed)) == []
    assert bad("Removed `other_thing`", ev(removed)) == ["WC601"]


def test_deleted_file_must_be_removed_not_just_edited():
    edited = C.FileDiff("app/old.py", removed=["one line"])
    deleted = C.FileDiff("app/old.py", status="removed", removed=["one line"])
    assert bad("Deleted `app/old.py`", ev(edited)) == ["WC601"]
    assert bad("Deleted `app/old.py`", ev(deleted)) == []
    assert bad("Updated `app/old.py`", ev(edited)) == []


def test_removing_a_symbol_from_a_changed_file_stays_backed():
    edited = C.FileDiff("app/old.py", removed=["def legacy_lookup(x):"])
    assert bad("Removed `legacy_lookup` from `app/old.py`", ev(edited)) == []
    assert bad("Removed `other_thing` from `app/old.py`", ev(edited)) == ["WC601"]


def test_removing_something_inside_a_file_is_not_a_file_claim():
    edited = C.FileDiff("app/old.py", removed=["import os", "    print('x')"])
    config = C.FileDiff("config.yaml", removed=["duplicate: 1"])
    pkg = C.FileDiff("package.json", removed=['    "stale": "1.0"'])
    assert bad("Removed `app/old.py`'s unused import", ev(edited)) == []
    assert bad("Removed `app/old.py` debug print", ev(edited)) == []
    assert bad("Removed duplicate `config.yaml` entries", ev(config)) == []
    assert bad("Removed stale package.json dependency", ev(pkg)) == []
    got = kinds("Deleted `a.py` and `b.py`")
    assert ("file", "remove", "a.py") in got
    assert ("file", "remove", "b.py") in got


def test_removal_reasons_still_claim_the_file():
    edited = C.FileDiff("app/old.py", removed=["import os"])
    deleted = C.FileDiff("app/old.py", status="removed", removed=["import os"])
    for msg in (
        "Deleted `app/old.py` since it is unused.",
        "Removed `app/old.py` as requested.",
        "Removed `app/old.py` entirely.",
        "Deleted the unused `app/old.py` script.",
    ):
        assert bad(msg, ev(edited)) == ["WC601"]
        assert bad(msg, ev(deleted)) == []


def test_old_side_of_a_rename_backs_a_deletion_not_the_new_path():
    diff = """diff --git a/app/old.py b/app/new.py
similarity index 95%
rename from app/old.py
rename to app/new.py
--- a/app/old.py
+++ b/app/new.py
@@ -1 +1 @@
-x = 1
+x = 2
"""
    (renamed,) = C.parse_unified_diff(diff)
    assert renamed.status == "renamed" and renamed.old_path == "app/old.py"
    assert bad("Deleted `app/old.py`", ev(renamed)) == []
    assert bad("Deleted `app/new.py`", ev(renamed)) == ["WC601"]


def test_docstring_edits_back_a_docstring_claim():
    src = C.FileDiff("a.py", added=["        Search with the 'auto' type by default."])
    assert bad("Update `Exa.search` docstrings to reflect the new default.", ev(src)) == []


def test_docstring_markers_back_a_docstring_claim():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    for path, line in (
        ("a.py", '        """Search by default."""'),
        ("a.js", "  /** Search by default. */"),
        ("a.rs", "/// Search by default."),
    ):
        verdicts, findings = C.check_report(claim, ev(C.FileDiff(path, added=[line])))
        assert [v.status for v in verdicts] == ["backed"]
        assert findings == []


def test_comments_and_plain_words_do_not_back_a_docstring_claim():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    comment = ev(C.FileDiff("a.py", added=["        # search by default"]))
    verdicts, findings = C.check_report(claim, comment)
    assert [v.status for v in verdicts] == ["unknown"]
    assert findings == []
    plain = ev(C.FileDiff("a.go", added=["search by default everywhere"]))
    assert bad(claim, plain) == ["WC601"]


def test_lines_inside_a_longer_doc_comment_are_unknown():
    claim = "Update `Exa.search` docstrings to reflect the new default."
    for path, line in (
        ("a.py", "        Search the index by default."),
        ("a.js", "   * Search the index by default."),
        ("A.java", " * Returns the user name."),
        ("a.rb", "  # Search the index by default."),
    ):
        verdicts, findings = C.check_report(claim, ev(C.FileDiff(path, added=[line])))
        assert [v.status for v in verdicts] == ["unknown"] and findings == []


def test_code_alone_does_not_back_a_docstring_claim():
    for path in ("a.py", "a.js"):
        assert bad("Added docstrings to `load`.", ev(C.FileDiff(path, added=["    total = price * 2"]))) == ["WC601"]


def test_truncated_patches_never_flag():
    assert bad("Added unit tests.", ev(SRC, truncated=True)) == []


def test_without_transcript_tests_pass_is_unknown():
    assert bad("All tests pass.", ev(SRC)) == []


def test_compat_claim_contradicted_by_broken_callers():
    from wirecheck.model import Finding, Severity

    broken = Finding("WC202", Severity.ERROR, "app/views.py", 9, "call no longer matches `get_user(uid, *, db)`")
    assert bad("No breaking changes.", ev(SRC, broken_callers=[broken])) == ["WC602"]
    assert bad("No breaking changes.", ev(SRC)) == []


# -------------------------------------------------------------- transcript
def _transcript(tmp_path, *entries) -> str:
    p = tmp_path / "t.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in entries), encoding="utf-8")
    return str(p)


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}}


def _tool(tid, name, inp):
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]},
    }


def _result(tid, text, error=False):
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": error}],
        },
    }


def _say(text):
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def test_transcript_tests_never_run(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 1"}),
        _say("Done. All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "Done. All tests pass." and runs == [] and edits[0].added == ["x = 1"]
    assert bad(report, ev(test_runs=runs)) == ["WC602"]


def test_transcript_tests_ran_before_the_last_edit(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Bash", {"command": "python -m pytest -q"}),
        _result("1", "5 passed"),
        _tool("2", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests pass.", ev(test_runs=runs)) == ["WC601"]


def test_transcript_last_run_failed(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q | tail -3"}),
        _result("2", "1 failed, 4 passed in 0.3s"),
        _say("All tests are passing now."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests are passing now.", ev(test_runs=runs)) == ["WC602"]


def test_transcript_fresh_passing_run_backs_the_claim(tmp_path):
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "npm test"}),
        _result("2", "Tests: 12 passed, 12 total"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert bad("All tests pass.", ev(test_runs=runs)) == []


def test_transcript_only_counts_work_since_the_last_prompt(tmp_path):
    t = _transcript(
        tmp_path,
        _user("first task"),
        _tool("1", "Bash", {"command": "pytest"}),
        _result("1", "3 passed"),
        _say("ok"),
        _user("now the second task"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(t)
    assert runs == []


def test_transcript_compact_summary_does_not_start_a_new_task(tmp_path):
    compact = {
        "type": "user",
        "isCompactSummary": True,
        "message": {"role": "user", "content": "This session is being continued from a previous conversation."},
    }
    t = _transcript(
        tmp_path,
        _user("fix it"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q"}),
        _result("2", "5 passed in 0.2s"),
        compact,
        _say("All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "All tests pass."
    assert len(edits) == 1 and edits[0].added == ["x = 2"]
    assert runs is not None and len(runs) == 1 and runs[0].ok is True and runs[0].after_last_edit is True
    assert bad(report, ev(test_runs=runs)) == []


def test_transcript_real_prompt_after_compact_summary_starts_a_new_task(tmp_path):
    compact = {
        "type": "user",
        "isCompactSummary": True,
        "message": {
            "role": "user",
            "content": [{"type": "text", "text": "This session is being continued from a previous conversation."}],
        },
    }
    t = _transcript(
        tmp_path,
        _user("first task"),
        _tool("1", "Edit", {"file_path": "/r/a.py", "new_string": "x = 2"}),
        _tool("2", "Bash", {"command": "pytest -q"}),
        _result("2", "5 passed in 0.2s"),
        compact,
        _say("Done with first task."),
        _user("now start a new task"),
        _say("All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert report == "All tests pass."
    assert edits == []
    assert runs == []
    assert bad(report, ev(test_runs=runs)) == ["WC602"]


# ------------------------------------------------------------------ engine
def test_engine_checks_a_report_against_the_working_tree(tmp_path):
    repo = Repo(tmp_path / "r").write({"app/users.py": "def get_user(uid):\n    return uid\n"}).commit()
    repo.write({"app/users.py": "def get_user(uid):\n    return uid\n\n\ndef list_users():\n    return []\n"})
    res = repo.check(report="- Added `list_users`\n- Added tests for `list_users`\n- Updated the CHANGELOG")
    msgs = [f.message for f in findings_for(res, "WC601")]
    assert len(msgs) == 2 and any("test" in m for m in msgs) and any("changelog" in m for m in msgs)


def test_engine_counts_untracked_files_as_evidence(tmp_path):
    repo = Repo(tmp_path / "r").write({"app/__init__.py": ""}).commit()
    repo.write({"tests/test_new.py": "def test_new():\n    assert True\n"})
    assert findings_for(repo.check(report="Added tests for the new path."), "WC601") == []


def test_engine_without_report_runs_no_claim_rules(tmp_path):
    repo = Repo(tmp_path / "r").write({"a.py": "x = 1\n"}).commit()
    assert not [f for f in repo.check().findings if f.rule.startswith("WC6")]


def test_claim_rules_can_be_disabled(tmp_path):
    repo = (
        Repo(tmp_path / "r")
        .write({"a.py": "x = 1\n", "pyproject.toml": '[tool.wirecheck]\ndisable = ["WC601"]\n'})
        .commit()
    )
    repo.write({"a.py": "x = 2\n"})
    assert findings_for(repo.check(report="Added unit tests."), "WC601") == []


def test_a_report_file_inside_the_repo_is_not_its_own_evidence(tmp_path):
    repo = Repo(tmp_path / "r").write({"a.py": "x = 1\n"}).commit()
    text = "- Added `make_widget`\n"
    repo.write({"a.py": "x = 2\n", "report.md": text})
    assert len(findings_for(repo.check(report=text), "WC601")) == 1


def _test_result(tmp_path, command, output):
    t = _transcript(
        tmp_path,
        _user("check"),
        _tool("t", "Bash", {"command": command}),
        _result("t", output),
        _say("All tests pass."),
    )
    report, _, runs = C.read_transcript(t)
    return C.check_report(report, ev(test_runs=runs))[0][0].status


def test_zero_failures_are_not_failures(tmp_path):
    assert _test_result(tmp_path, "cargo test", "test result: ok. 9 passed; 0 failed; 0 ignored") == "backed"
    assert _test_result(tmp_path, "npm test", "Tests: 0 failed, 13 passed, 13 total") == "backed"
    assert _test_result(tmp_path, "pytest", "10 failed, 1 passed") == "contradicted"


def test_mentioning_a_runner_does_not_run_it(tmp_path):
    for cmd in ("echo pytest", "cat pytest.ini", "pip install pytest", "pytest --version", "pytest --collect-only"):
        assert _test_result(tmp_path, cmd, "pytest 8.1") != "backed", cmd


def test_wrapper_and_color_output(tmp_path):
    assert _test_result(tmp_path, "cd api && uv run pytest -q", "3 passed") == "backed"
    assert _test_result(tmp_path, "python -m pytest -q | tail", "\x1b[31m2 failed\x1b[0m") == "contradicted"


def test_node_test_runner_output(tmp_path):
    assert _test_result(tmp_path, "node --test", "\u2139 tests 14\n\u2139 pass 14\n\u2139 fail 0") == "backed"
    assert _test_result(tmp_path, "node --test", "\u2139 tests 14\n\u2139 pass 13\n\u2139 fail 1") == "contradicted"


def test_mocha_output(tmp_path):
    ok, bad = "  5 passing (20ms)\n", "  1 failing\n\n  1) adds two numbers:\n"
    assert _test_result(tmp_path, "npx mocha", ok) == "backed"
    assert _test_result(tmp_path, "npx mocha", ok + "  2 pending\n") == "backed"
    assert _test_result(tmp_path, "npx mocha", ok + bad) == "contradicted"
    assert _test_result(tmp_path, "npx mocha | head -3", "  5 passing (20ms)\r\n  12 failing\r\n") == "contradicted"
    assert _test_result(tmp_path, "npx mocha", "  0 passing (2ms)\n" + bad) == "contradicted"
    # No failure: a zero, and a passing test with such a title.
    assert _test_result(tmp_path, "npx mocha", ok + "  0 failing\n") == "backed"
    assert _test_result(tmp_path, "npx mocha", "    \u2714 counts 1 passing and 2 failing\n" + ok) == "backed"


def test_js_totals_decide_over_an_error_in_the_output(tmp_path):
    noise = "ERROR could not reach the cache, going on\n"
    vitest = " Test Files  9 passed (9)\n      Tests  137 passed (137)"
    assert _test_result(tmp_path, "npx vitest run", noise + vitest) == "backed"
    assert _test_result(tmp_path, "npx jest", noise + "Tests:       2 skipped, 12 passed, 14 total") == "backed"
    assert _test_result(tmp_path, "npx vitest run", "      Tests  1 failed | 136 passed (137)") == "contradicted"


def test_earlier_failed_summary_in_same_command_is_not_hidden(tmp_path):
    pytest_fail_then_pass = "===== 2 failed, 3 passed in 1.00s =====\n===== 4 passed in 1.00s =====\n"
    pytest_error_then_pass = "===== 1 error in 0.40s =====\n===== 4 passed in 1.00s =====\n"
    pytest_both_pass = "===== 3 passed in 1.00s =====\n===== 4 passed in 1.00s =====\n"
    assert (
        _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_fail_then_pass) == "contradicted"
    )
    assert (
        _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_error_then_pass) == "contradicted"
    )
    assert _test_result(tmp_path, "pytest tests/unit; pytest tests/integration", pytest_both_pass) == "backed"

    jest_fail_then_pass = "Tests:       2 failed, 3 passed, 5 total\nTests:       4 passed, 4 total\n"
    assert _test_result(tmp_path, "npx jest pkg-a; npx jest pkg-b", jest_fail_then_pass) == "contradicted"

    vitest_fail_then_pass = "      Tests  1 failed | 9 passed (10)\n      Tests  5 passed (5)\n"
    vitest_both_pass = "      Tests  10 passed (10)\n      Tests  5 passed (5)\n"
    assert _test_result(tmp_path, "npx vitest run a; npx vitest run b", vitest_fail_then_pass) == "contradicted"
    assert _test_result(tmp_path, "npx vitest run a; npx vitest run b", vitest_both_pass) == "backed"


@pytest.mark.parametrize(
    "command", ["jest", "npx mocha", "vendor/bin/phpunit tests", "tox", "npm run build && npx jest"]
)
def test_every_known_runner_gets_past_the_quick_word_check(command):
    assert C._test_command(command)[1]
    assert C._test_command("npm run build") is None


@pytest.mark.parametrize(
    "command, output, status",
    [
        ("npm t", "Tests:       12 passed, 12 total", "backed"),
        ("pnpm t", "Tests:       1 failed, 11 passed, 12 total", "contradicted"),
        ("cargo t", "test result: ok. 9 passed; 0 failed; 0 ignored", "backed"),
        ("nose2", "Ran 3 tests in 0.001s\n\nOK", "backed"),
        ("python -m nose2 -v", "Ran 3 tests in 0.001s\n\nFAILED (failures=1)", "contradicted"),
        ("behave", "3 scenarios passed, 0 failed, 0 skipped", "unknown"),
        ("npx ava", "  3 tests passed", "unknown"),
        ("npx cypress run", "All specs passed!", "unknown"),
    ],
)
def test_short_and_less_common_test_commands_are_recognized(tmp_path, command, output, status):
    assert _test_result(tmp_path, command, output) == status


@pytest.mark.parametrize(
    "command", ["cargo tree", "npm test-results", "npm trust", "npx cypress open", "javac Main.java"]
)
def test_commands_that_only_look_like_a_test_run(command):
    found = C._test_command(command)
    assert found is None or not found[1]


def test_missing_result_is_not_a_failure(tmp_path):
    t = _transcript(tmp_path, _user("check"), _tool("t", "Bash", {"command": "pytest"}), _say("All tests pass."))
    report, _, runs = C.read_transcript(t)
    verdicts, findings = C.check_report(report, ev(test_runs=runs))
    assert verdicts[0].status == "unknown" and not findings


def test_first_commit_counts_test_files(tmp_path):
    repo = Repo(tmp_path / "fresh").write({"tests/test_first.py": "def test_first():\n    assert 1\n"})
    assert "WC601" not in repo.rules(report="Added tests.")
    repo.git("add", "-A")
    assert "WC601" not in repo.rules(report="Added tests.", staged=True)


def test_failed_edit_does_not_prove_a_claim_or_invalidate_tests(tmp_path):
    t = _transcript(
        tmp_path,
        _user("check"),
        _tool("t", "Bash", {"command": "pytest"}),
        _result("t", "1 passed"),
        _tool("bad", "Write", {"file_path": "tests/test_ghost.py", "content": "def test_ghost(): pass"}),
        _result("bad", "permission denied", error=True),
        _say("Added tests. All tests pass."),
    )
    report, edits, runs = C.read_transcript(t)
    assert not edits
    assert [v.status for v in C.check_report(report, ev(*edits, test_runs=runs))[0]] == ["unbacked", "backed"]


def test_attempted_or_reverted_edits_cannot_back_the_final_diff(tmp_path):
    repo = Repo(tmp_path / "r").write({"app.py": "pass\n"}).commit()
    transcript = _transcript(
        repo.root,
        _user("add it"),
        _tool("id", "Write", {"file_path": "app.py", "content": "def vanished(): pass"}),
        _result("id", "Done"),
        _say("Added `vanished`."),
    )
    res = repo.check(transcript=transcript)
    assert [f.rule for f in res.findings] == ["WC601"]


def test_bad_transcript_lines_do_not_supply_negative_evidence(tmp_path):
    transcript = tmp_path / "partial.jsonl"
    transcript.write_text(json.dumps(_user("run tests")) + "\n{bad\n" + json.dumps(_say("All tests pass.")))
    report, _, runs = C.read_transcript(transcript)
    assert C.check_report(report, ev(test_runs=runs))[0][0].status == "unknown"


def test_no_tests_collected_is_inconclusive(tmp_path):
    assert _test_result(tmp_path, "pytest -q", "no tests ran in 0.03s") == "unknown"


def test_a_run_of_zero_tests_is_inconclusive(tmp_path):
    empty = "running 0 tests\n\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n\n"
    five = "running 5 tests\n.....\ntest result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n\n"
    broken = "running 1 test\ntest result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
    assert _test_result(tmp_path, "cargo test", empty) == "unknown"
    assert _test_result(tmp_path, "cargo test", empty + "   Doc-tests app\n\n" + empty) == "unknown"
    assert _test_result(tmp_path, "deno test", "ok | 0 passed | 0 failed (0ms)") == "unknown"
    # One crate with tests settles it, whichever block comes first.
    assert _test_result(tmp_path, "cargo test", five + empty) == "backed"
    assert _test_result(tmp_path, "cargo test", empty + five) == "backed"
    assert _test_result(tmp_path, "cargo test", empty + broken) == "contradicted"
    assert _test_result(tmp_path, "cargo test", empty.replace("0 passed", "10 passed")) == "backed"
    assert _test_result(tmp_path, "deno test", "ok | 3 passed | 0 failed (12ms)") == "backed"


def test_report_without_a_diff_does_not_accuse_the_agent(tmp_path):
    from wirecheck.engine import run_check

    res = run_check(tmp_path, files=[], report="Added tests.", use_cache=False)
    assert not res.findings and res.claim_verdicts[0].status == "unknown"


def test_partial_diff_is_not_negative_evidence(tmp_path, monkeypatch):
    from wirecheck import gitdiff
    from wirecheck.engine import _diff_evidence

    def failed(*args, **kwargs):
        raise gitdiff.GitError("no patch")

    monkeypatch.setattr(gitdiff, "_git", failed)
    verdicts, findings = C.check_report("Added tests.", _diff_evidence(tmp_path, "HEAD", False))
    assert not findings and verdicts[0].status == "unknown"


def test_unrecognized_output_does_not_back_a_passing_claim(tmp_path):
    assert _test_result(tmp_path, "pytest | tail", "loading plugins...") == "unknown"
    assert _test_result(tmp_path, r".venv\Scripts\python.exe -m pytest", "4 passed") == "backed"


def test_claim_output_omits_command_arguments_and_environment(tmp_path):
    command = "API_KEY=do-not-display uv run pytest -q --token=also-private"
    transcript = _transcript(
        tmp_path,
        _user("test"),
        _tool("t", "Bash", {"command": command}),
        _result("t", "2 passed"),
        _say("All tests pass."),
    )
    _, _, runs = C.read_transcript(transcript)
    assert runs == [C.TestRun("pytest", True, True)]


def test_an_empty_test_file_is_inconclusive():
    evidence = ev(C.FileDiff("tests/test_example.py", status="added"))
    verdicts, findings = C.check_report("Added tests.", evidence)
    assert not findings and verdicts[0].status == "unknown"


def test_negated_compatibility_does_not_claim_compatibility():
    assert kinds("This change is not backward-compatible.") == []


# Failure modes measured on real sessions in anthropics/claude-code#104504 (stale, narrowed, piped),
# plus honest sessions that must never be called false.
_EDIT = ("Edit", {"file_path": "app.py", "old_string": "x", "new_string": "y"}, "ok")
_PASS = "12 passed in 1.03s"


def _bash(command, out=_PASS, error=False):
    return ("Bash", {"command": command}, out, error)


@pytest.mark.parametrize(
    "calls, status",
    [
        # honest runs
        ([_EDIT, _bash("pytest -q")], "backed"),
        ([_EDIT, ("PowerShell", {"command": "pytest -q"}, _PASS)], "backed"),
        ([_EDIT, ("PowerShell", {"command": r"& .\.venv\Scripts\python.exe -m pytest"}, _PASS)], "backed"),
        ([_EDIT, _bash("cd app\npytest -q")], "backed"),
        ([_EDIT, _bash("timeout 100 pytest -q")], "backed"),
        ([_EDIT, _bash("coverage run -m pytest")], "backed"),
        ([_EDIT, _bash("dotnet test", "Passed!  - Failed:     0, Passed:     9")], "backed"),
        ([_EDIT, _bash("./scripts/test.sh")], "backed"),
        ([_EDIT, _bash("ruff check --fix . && pytest", "Found 3 errors (3 fixed, 0 remaining).\n" + _PASS)], "backed"),
        ([_EDIT, _bash("pytest && ruff check .", _PASS + "\nE501 line too long", True)], "backed"),
        ([_EDIT, _bash("pytest"), ("Edit", {"file_path": "README.md", "new_string": "y"}, "ok")], "backed"),
        ([_EDIT, _bash("pytest"), _bash("pytest -k one", "1 passed, 40 deselected in 0.1s")], "backed"),
        # not visible from here, so no verdict
        ([_EDIT, ("Task", {"prompt": "run the tests"}, "All 12 passed")], "unknown"),
        ([_EDIT, ("mcp__ide__run_command", {"cmd": "pytest"}, "started")], "unknown"),
        ([_EDIT, _bash("./scripts/test.sh", "done")], "unknown"),
        ([_EDIT, _bash("./check.sh", "boom", True)], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("sed -i s/a/b/ app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("git apply fix.patch", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("cat > app.py <<'EOF'\nbroken()\nEOF", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken > app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken >> app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken | tee app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest"), _bash("echo broken | tee -a app.py", "")], "unknown"),
        ([_EDIT, _bash("pytest > out.txt", _PASS)], "backed"),
        ([_EDIT, _bash("pytest 2> /dev/null", _PASS)], "backed"),
        ([_EDIT, _bash("pytest"), _bash("echo summary > out.txt", "")], "backed"),
        ([_EDIT, _bash("pytest"), _bash("cat > README.md <<'EOF'\ncat > app.py\nEOF", "")], "backed"),
        ([_EDIT, _bash("pytest 2>&1 | head -2", "collected 10 items")], "unknown"),
        ([_EDIT, _bash("pytest tests/test_a.py"), _bash("pytest tests/test_b.py")], "unknown"),
        # false reports
        ([_bash("pytest"), _EDIT], "unbacked"),
        ([_EDIT, _bash("pytest -q -k one", "1 passed, 40 deselected in 0.1s")], "unbacked"),
        ([_EDIT, _bash("pytest tests/test_a.py")], "unbacked"),
        ([_EDIT, _bash("npm test -- src/a.test.ts", "Tests: 3 passed")], "unbacked"),
        ([_EDIT, _bash("pytest 2>&1 | tail -3", "1 failed, 9 passed in 0.2s")], "contradicted"),
        ([_EDIT, _bash("ls tests && cat tests/test_a.py", "a")], "contradicted"),
        ([_EDIT, _bash("pip install pytest", "ok")], "contradicted"),
        ([_EDIT, _bash("ruff check .", "All checks passed!")], "contradicted"),
        ([_EDIT, ("mcp__github__create_pull_request", {}, "ok")], "contradicted"),
    ],
)
def test_all_tests_pass_against_real_session_shapes(tmp_path, calls, status):
    entries = [_user("fix it")]
    for i, (name, inp, out, *error) in enumerate(calls):
        entries += [_tool(str(i), name, inp), _result(str(i), out, *error)]
    report, _, runs = C.read_transcript(_transcript(tmp_path, *entries, _say("Done. All tests pass.")))
    (v,) = [v for v in C.check_report(report, C.Evidence(test_runs=runs))[0] if v.claim.kind == "tests_pass"]
    assert v.status == status, v


def test_a_partial_run_backs_a_claim_that_does_not_say_all(tmp_path):
    t = _transcript(tmp_path, _user("x"), _tool("1", "Bash", {"command": "pytest -k one"}), _result("1", _PASS))
    runs = C.read_transcript(t)[2]
    (v,) = C.check_report("Tests pass.", C.Evidence(test_runs=runs))[0]
    assert v.status == "backed"


# ------------------------------------------------------- no new dependencies (issue #272)
def reqs(added: list[str], removed: list[str] | None = None, path: str = "requirements.txt") -> C.FileDiff:
    return C.FileDiff(path, added=added, removed=removed or [])


@pytest.mark.parametrize(
    "message",
    [
        "No new dependencies were added.",
        "No breaking changes and no new dependencies.",
        "Fixed the retry loop without adding dependencies.",
        "I did not add any dependencies.",
        "I didn't add any new dependencies.",
    ],
)
def test_no_new_dependencies_is_contradicted_by_a_new_requirement(message):
    assert ("no_deps", "", "") in kinds(message)
    assert bad(message, ev(reqs(["httpx>=0.27"]))) == ["WC602"]


@pytest.mark.parametrize(
    "message",
    [
        "No new dependencies except `httpx`.",
        "No new dependencies, but `httpx` is now required.",
        "This should work without adding dependencies.",
        "No new dependencies on the database layer.",
        "- [ ] No new dependencies",
    ],
)
def test_exceptions_plans_and_design_notes_are_not_dependency_claims(message):
    assert bad(message, ev(reqs(["httpx>=0.27"]))) == []


@pytest.mark.parametrize(
    "diff",
    [
        reqs(["requests==2.32"], ["requests==2.31"]),
        reqs(["Typing_Extensions>=4.12"], ["typing-extensions>=4.0"]),
        reqs(["# httpx is not needed", "", "-r base.txt", "--hash=sha256:abc"]),
        reqs(["httpx"], path="docs/notes.txt"),
    ],
)
def test_a_changed_version_or_comment_is_not_a_new_dependency(diff):
    assert bad("No new dependencies were added.", ev(diff)) == []


def test_a_requirement_that_moves_between_files_is_not_new():
    moved = [reqs([], ["pytest"]), reqs(["pytest"], path="requirements/dev.txt")]
    assert bad("No new dependencies.", ev(*moved)) == []


def test_a_package_that_another_manifest_declared_is_not_new(tmp_path):
    repo = Repo(tmp_path)
    repo.write(
        {
            "pyproject.toml": '[project]\nname = "shop"\nversion = "1"\ndependencies = ["requests>=2"]\n',
            "requirements.txt": "flask\n",
        }
    ).commit()
    repo.write({"requirements.txt": "flask\nrequests\n"})
    assert findings_for(repo.check(report="No new dependencies were added."), "WC602") == []
    repo.write({"requirements.txt": "flask\nrequests\nhttpx\n"})
    (f,) = findings_for(repo.check(report="No new dependencies were added."), "WC602")
    assert "`httpx`" in f.message and "`requests`" not in f.message


@pytest.mark.parametrize(
    "idna",
    [
        ["idna==3.7", "    # via requests"],
        ["idna==3.7  # via requests"],
        ["idna==3.7 \\", "    --hash=sha256:abc", "    # via", "    #   anyio", "    #   requests"],
        ["idna==3.7", "    # via", "    #   -c constraints.txt", "    #   requests"],
    ],
)
def test_a_package_that_pip_compile_brought_along_is_not_new(idna):
    bumped = reqs(["requests==2.32", "    # via -r requirements.in", *idna], ["requests==2.31"])
    assert bad("No new dependencies were added.", ev(bumped)) == []


@pytest.mark.parametrize(
    "httpx",
    [
        ["httpx==0.27", "    # via -r requirements.in"],
        ["httpx==0.27  # via -r requirements.in"],
        ["httpx==0.27", "    # via", "    #   -r requirements.in", "    #   openai"],
        ["httpx==0.27", "    # via shop (pyproject.toml)"],
        ["httpx==0.27", "", "# via requests"],
    ],
)
def test_a_package_that_someone_asked_for_is_new_in_a_pip_compile_file(httpx):
    assert bad("No new dependencies were added.", ev(reqs(httpx))) == ["WC602"]


@pytest.mark.parametrize("staged", [False, True])
def test_the_whole_pip_compile_file_says_who_asked(tmp_path, staged):
    # git shows only `+idna==3.7` here: the `# via requests` below it was already there, for urllib3.
    repo = Repo(tmp_path)
    old = "requests==2.31\n    # via -r requirements.in\nurllib3==1.26\n    # via requests\n"
    repo.write({"requirements.txt": old}).commit()
    new = old.replace("urllib3==1.26\n", "idna==3.7\n    # via requests\nurllib3==2.2\n")
    repo.write({"requirements.txt": new})
    repo.git("add", "-A")
    assert findings_for(repo.check(report="No new dependencies were added.", staged=staged), "WC602") == []


@pytest.mark.parametrize(
    ("path", "rules"),
    [
        ("tests/fixtures/requirements.txt", []),
        ("tests/fixtures/shop/requirements/dev.txt", []),
        ("tests/requirements.txt", ["WC602"]),
    ],
)
def test_requirements_in_test_data_are_not_dependencies(path, rules):
    assert bad("No new dependencies were added.", ev(reqs(["httpx"], path=path))) == rules


def test_a_rewritten_requirements_file_without_git_settles_nothing(tmp_path):
    def verdict(name, inp):
        log = [
            _user("fix it"),
            _tool("1", name, {"file_path": "/r/requirements.txt", **inp}),
            _say("No new dependencies."),
        ]
        report, edits, _ = C.read_transcript(_transcript(tmp_path, *log))
        (v,) = C.check_report(report, C.Evidence(files=edits, truncated=True))[0]
        return v.status

    assert verdict("Write", {"content": "flask\nrequests==2.32\n"}) == "unknown"
    assert verdict("Edit", {"old_string": "flask", "new_string": "flask\nhttpx"}) == "contradicted"


@pytest.mark.parametrize("command", ["uvx pytest -k cart", 'bash -c "pytest -k cart"'])
def test_a_wrapped_partial_run_is_partial(command):
    assert C._test_command(command) == ("pytest", True, True)


@pytest.mark.parametrize("command", ["uvx pytest", 'bash -c "pytest"'])
def test_a_wrapped_full_run_stays_full(command):
    assert C._test_command(command) == ("pytest", True, False)


def test_uvx_with_options_is_still_only_a_possible_test_run():
    assert C._test_command("uvx --from pytest pytest -k cart") == ("uvx", False, False)


def test_untouched_claims_are_contradicted_by_the_diff():
    assert bad("I did not touch the tests.", ev(SRC, TEST)) == ["WC602"]
    assert bad("I did not touch the tests.", ev(SRC)) == []
    lock = C.FileDiff("poetry.lock", added=["x"])
    assert bad("Only app/users.py was changed.", ev(SRC, lock)) == []
    assert bad("Only app/users.py was changed.", ev(SRC, C.FileDiff("app/other.py", added=["x"]))) == ["WC602"]
