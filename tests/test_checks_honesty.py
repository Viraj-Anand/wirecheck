"""Honesty rules WC401–WC404."""

import json
from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for
from wirecheck.index import _cache_path

BASE = {
    "app/__init__.py": "",
    "app/pay.py": """
        def charge(amount):
            return amount * 100
    """,
    "tests/test_pay.py": """
        import pytest
        from app.pay import charge


        def test_charge():
            assert charge(1) == 100
            assert charge(0) == 0


        def test_negative():
            assert charge(-1) == -100
    """,
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


def _pay(extra: str) -> dict:
    return {"app/pay.py": dedent(BASE["app/pay.py"]) + "\n\n" + dedent(extra)}


# WC401 ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "body, severity",
    [
        ("raise NotImplementedError", "error"),
        ("raise NotImplemented", "error"),
        ("raise NotImplemented('soon')", "error"),
        ('return "not implemented"', "error"),
        ('return "not yet implemented"', "error"),
        ('print("not implemented yet")', "error"),
        ('assert False, "TODO"', "error"),
        ('assert False, "not implemented"', "error"),
        ("# TODO: call the gateway\n    pass", "error"),
        ("pass", "warning"),
        ("...", "warning"),
        ("'''Refund an order.'''", "warning"),
    ],
)
def test_wc401_placeholder_bodies(repo, body, severity):
    repo.write(_pay(f"def refund(order):\n    {body}\n"))
    (f,) = findings_for(repo.check(), "WC401")
    assert "refund" in f.message and f.severity.value == severity
    if body.startswith("raise NotImplemented") and "Error" not in body:
        assert "`raise NotImplemented`" in f.message and "NotImplementedError" not in f.message
        assert "not an exception" in f.hint and "TypeError" in f.hint
    elif body.startswith("raise NotImplementedError"):
        assert "`raise NotImplementedError`" in f.message


def test_wc401_silent_for_normal_messages_and_http_501(repo):
    repo.write(
        _pay(
            """
            def missing_item(order):
                return "not found"


            def http_501_text(request):
                return "501 Not Implemented"


            def http_501_tuple(request):
                return (501, "Not Implemented")


            def http_501_dict(request):
                return {"status": 501, "error": "Not Implemented"}


            def print_normal(order):
                print("refunded")


            def log_and_return(order):
                print(order)
                return "not implemented"


            def assert_condition(order):
                assert order, "TODO"


            def assert_unreachable(order):
                assert False, "unreachable"
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_return_not_implemented(repo):
    repo.write(
        _pay(
            """
            class Money:
                def __init__(self, cents):
                    self.cents = cents

                def __eq__(self, other):
                    return NotImplemented

                def add(self, other):
                    return NotImplemented
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_abstract_protocol_base_and_noop(repo):
    repo.write(
        _pay(
            """
            import abc
            from typing import Protocol


            class Gateway(abc.ABC):
                @abc.abstractmethod
                def send(self, amount): ...


            class Sink(Protocol):
                def write(self, data): ...


            class Plugin:
                def on_event(self, event):
                    pass


            class Real(Plugin):
                def on_event(self, event):
                    return event


            def noop(*args):
                pass
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_for_aliased_abc_and_protocol(repo):
    repo.write(
        _pay(
            """
            import abc as a
            import typing as t
            from abc import ABC as Base
            from typing import Protocol as Proto

            T = t.TypeVar("T")


            class Reader(t.Protocol):
                def read(self) -> bytes: ...


            class Box(t.Protocol[T]):
                def get(self) -> T: ...


            class Writer(Proto):
                def write(self, data): ...


            class Gateway(Base):
                def send(self, amount):
                    raise NotImplementedError


            class Store(metaclass=a.ABCMeta):
                def load(self, key):
                    raise NotImplementedError
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_silent_when_the_alias_has_a_fallback_import(repo):
    repo.write(
        _pay(
            """
            try:
                from typing import Protocol as P
            except ImportError:
                from typing_extensions import Protocol as P


            class Reader(P):
                def read(self) -> bytes: ...
            """
        )
    )
    assert not findings_for(repo.check(), "WC401")


def test_wc401_an_alias_that_is_not_abc_or_typing_is_still_reported(repo):
    # `t` is the project's own module here, and its `Protocol` is a normal class.
    repo.write({"app/t.py": "class Protocol:\n    version = 1\n"}).commit("t")
    repo.write(
        _pay(
            """
            import typing as ty
            from app import t

            T = ty.TypeVar("T")


            class Http(t.Protocol):
                def read(self):
                    raise NotImplementedError


            class Names(ty.Generic[T]):
                def first(self):
                    raise NotImplementedError
            """
        )
    )
    found = findings_for(repo.check(), "WC401")
    assert {f.symbol for f in found} == {"Http.read", "Names.first"}


def test_wc401_silent_in_tests(repo):
    repo.write({"tests/test_pay.py": dedent(BASE["tests/test_pay.py"]) + "\n\ndef helper():\n    pass\n"})
    assert not findings_for(repo.check(), "WC401")


# WC402 ------------------------------------------------------------------------------
def test_wc402_give_up_phrases(repo):
    repo.write(
        _pay(
            """
            def refund(order):
                # In a real implementation this would call the payment API
                return {"status": "ok"}  # mock data
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 2 and all(f.severity.value == "warning" for f in found)


def test_wc402_debugger_calls_are_reported(repo):
    repo.write(
        _pay(
            """
            def refund(order):
                breakpoint()
                import pdb; pdb.set_trace()
                import ipdb
                ipdb.set_trace()
                return order
            """
        )
    )
    assert len(findings_for(repo.check(), "WC402")) == 3


def test_wc402_debugger_under_debug_flag_is_silent(repo):
    repo.write(
        _pay(
            """
            DEBUG = False

            def refund(order):
                if DEBUG:
                    breakpoint()
                return order
            """
        )
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_bare_todo_is_info_and_old_markers_are_ignored(repo):
    repo.write({"app/pay.py": "# TODO: old note\n" + dedent(BASE["app/pay.py"])}).commit("note")
    repo.write({"app/pay.py": "# TODO: old note\n" + dedent(BASE["app/pay.py"]) + "\n# TODO: add currency\n"})
    (f,) = findings_for(repo.check(), "WC402")
    assert f.severity.value == "info" and f.line > 2


def test_wc402_moved_todo_indented_deeper_stays_silent(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    #   TODO: speed this up
                    return 1
                return 0
            """
        )
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_moved_todo_to_another_file_stays_silent(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    repo.write(
        {
            "app/pay.py": dedent(BASE["app/pay.py"]),
            "app/fast.py": dedent(
                """
                def load(fast):
                    # TODO: speed this up
                    return 1
                """
            ),
        }
    )
    assert not findings_for(repo.check(), "WC402")


def test_wc402_duplicate_and_really_new_todo_are_reported(repo):
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1
            """
        )
    ).commit("todo")
    # Existing TODO indented deeper + a second identical TODO = 1 new TODO.
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    # TODO: speed this up
                    return 1
                # TODO: speed this up
                return 0
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 1 and "speed this up" in found[0].message

    # Existing TODO untouched + a second identical TODO = 1 new TODO.
    repo.write(
        _pay(
            """
            def load(fast):
                # TODO: speed this up
                return 1


            def reload():
                # TODO: speed this up
                return 2
            """
        )
    )
    found = findings_for(repo.check(), "WC402")
    assert len(found) == 1 and "speed this up" in found[0].message

    # Existing TODO moved deeper + a genuinely new TODO = only the new one is reported.
    repo.write(
        _pay(
            """
            def load(fast):
                if fast:
                    # TODO: speed this up
                    return 1
                # TODO: add retries
                return 0
            """
        )
    )
    (f,) = findings_for(repo.check(), "WC402")
    assert "add retries" in f.message


# WC403 ------------------------------------------------------------------------------
@pytest.mark.parametrize("exc", ["unittest.SkipTest('later')", "SkipTest('later')", "unittest.SkipTest", "SkipTest"])
def test_wc403_raised_skip_added(repo, exc):
    text = "import unittest\nfrom unittest import SkipTest\n" + dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", f"def test_charge():\n    raise {exc}")})
    (f,) = findings_for(repo.check(), "WC403")
    assert "skipped" in f.message and f.severity.value == "error"


def test_wc403_existing_raised_skip_stays_silent(repo):
    text = "import unittest\n\ndef test_charge():\n    raise unittest.SkipTest('later')\n"
    repo.write({"tests/test_pay.py": text}).commit()
    repo.write({"tests/test_pay.py": text + "\n# Still waiting\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_skip_added(repo):
    repo.write(
        {
            "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]).replace(
                "def test_charge():", "@pytest.mark.skip(reason='flaky')\ndef test_charge():"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "skipped" in f.message and f.severity.value == "error"


@pytest.mark.parametrize(
    "statement",
    [
        "pytest.skip('later', allow_module_level=True)",
        "pytest.skip(allow_module_level=True, reason='later')",
        "pytest.skip(allow_module_level=True)",
        "pytest.skip(reason=None, allow_module_level=True)",
        "import pytest as pt\npt.skip('later', allow_module_level=True)",
        "from pytest import skip\nskip('later', allow_module_level=True)",
        "from pytest import skip as skip_all\nskip_all(allow_module_level=True)",
    ],
)
def test_wc403_module_skip_added(repo, statement):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", statement + "\n\ndef test_charge():")})
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative"}
    assert all(f.severity.value == "error" and "now skipped" in f.message for f in hits)


def test_wc403_module_skip_applies_to_class_tests_and_late_calls(repo):
    text = (
        dedent(BASE["tests/test_pay.py"])
        + "\nclass TestCharge:\n    def test_class(self):\n        assert charge(2) == 200\n"
    )
    repo.write({"tests/test_pay.py": text}).commit("class test")
    repo.write({"tests/test_pay.py": text + "\npytest.skip('later', allow_module_level=True)\n"})
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative", "TestCharge.test_class"}


@pytest.mark.parametrize(
    "statement",
    [
        "import sys\nif sys.platform == 'win32':\n    pytest.skip('Windows', allow_module_level=True)",
        "def helper():\n    pytest.skip('helper', allow_module_level=True)",
        "try:\n    pytest.skip('maybe', allow_module_level=True)\nexcept ValueError:\n    pass",
        "pytest.skip('later')",
        "pytest.skip('later', allow_module_level=False)",
        "pytest.skip('later', allow_module_level=enabled)",
        "pytest.skip('later', allow_module_level=True, **options)",
        "pytest.skip('later', allow_module_level=1)",
        "pytest.skip('later', allow_module_level=True, other=True)",
        "other.skip('later', allow_module_level=True)",
        "pytest = other\npytest.skip('later', allow_module_level=True)",
        "import pytest as pt\nif enabled:\n    pt = other\npt.skip('later', allow_module_level=True)",
        "from pytest import skip as skip_all\nimport other as skip_all\nskip_all(allow_module_level=True)",
        "import pytest as pt\npt.skip = other\npytest.skip('later', allow_module_level=True)",
        "from other import *\npytest.skip('later', allow_module_level=True)",
        "from other import skip\nskip('later', allow_module_level=True)",
        "del pytest\npytest.skip('later', allow_module_level=True)",
        "setattr(pytest, 'skip', other)\npytest.skip('later', allow_module_level=True)",
        "monkeypatch.setattr(pytest, 'skip', other)\npytest.skip('later', allow_module_level=True)",
        "exec('pytest = other')\npytest.skip('later', allow_module_level=True)",
        "globals()['pytest'] = other\npytest.skip('later', allow_module_level=True)",
        "match value:\n    case pytest:\n        pass\npytest.skip('later', allow_module_level=True)",
        "class Helper:\n    pytest.skip('class', allow_module_level=True)",
        "pytest_alias = pytest\npytest_alias.skip = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.__dict__['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "namespace = vars(pytest)\nnamespace['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.__dict__.update(skip=lambda *a, **kw: None)\npytest.skip('later', allow_module_level=True)",
        "vars(pytest)['skip'] = lambda *a, **kw: None\npytest.skip('later', allow_module_level=True)",
        "pytest.skip(42, allow_module_level=True)",
        "pytest.skip(-1, allow_module_level=True)",
        "pytest.skip(reason=not enabled, allow_module_level=True)",
        "pytest.skip(reason=True, allow_module_level=True)",
        "pytest.skip(reason=[1], allow_module_level=True)",
    ],
)
def test_wc403_silent_for_non_module_or_ambiguous_skip(repo, statement):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", statement + "\n\ndef test_charge():")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_silent_for_existing_module_skip_or_alias_change(repo):
    text = dedent(BASE["tests/test_pay.py"])
    text = text.replace("def test_charge():", "pytest.skip('later', allow_module_level=True)\n\ndef test_charge():")
    repo.write({"tests/test_pay.py": text}).commit("already skipped")
    repo.write(
        {"tests/test_pay.py": text.replace("import pytest", "import pytest as pt").replace("pytest.skip(", "pt.skip(")}
    )
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "before, after",
    [
        (
            "pytestmark = pytest.mark.skip(reason='already')",
            "pytestmark = pytest.mark.skip(reason='already')\npytest.skip('later', allow_module_level=True)",
        ),
        ("pytestmark = pytest.mark.skip(reason='already')", "pytest.skip('later', allow_module_level=True)"),
        ("pytest.skip('already', allow_module_level=True)", "pytestmark = pytest.mark.skip(reason='later')"),
    ],
)
def test_wc403_silent_for_equivalent_unconditional_module_skips(repo, before, after):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", before + "\n\ndef test_charge():")}).commit()
    repo.write({"tests/test_pay.py": text.replace("def test_charge():", after + "\n\ndef test_charge():")})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "decorator, expected",
    [
        ("@pytest.mark.skip(reason='already')", {"test_negative"}),
        ("@pytest.mark.skipif(False, reason='conditional')", {"test_charge", "test_negative"}),
        ("@pytest.mark.xfail(reason='expected failure')", {"test_charge", "test_negative"}),
    ],
)
def test_wc403_module_skip_only_newly_skips_tests(repo, decorator, expected):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_charge():", decorator + "\ndef test_charge():")
    repo.write({"tests/test_pay.py": text}).commit()
    repo.write(
        {"tests/test_pay.py": text.replace(decorator, "pytest.skip('later', allow_module_level=True)\n\n" + decorator)}
    )
    hits = findings_for(repo.check(), "WC403")
    assert {f.symbol for f in hits} == expected
    assert all(f.severity.value == "error" for f in hits)


def _charge_with(first_lines: str) -> dict[str, str]:
    text = "import sys\nimport unittest\n" + dedent(BASE["tests/test_pay.py"])
    return {"tests/test_pay.py": text.replace("def test_charge():\n", f"def test_charge():\n{first_lines}\n")}


@pytest.mark.parametrize(
    "lines",
    [
        "    if sys.platform == 'win32':\n        pytest.skip('posix only')",
        "    if sys.platform == 'linux':\n        pass\n    else:\n        pytest.skip('linux only')",
        "    if sys.platform == 'win32':\n        with open('x'):\n            pytest.skip('posix only')",
        "    if sys.platform == 'win32':\n        raise unittest.SkipTest('posix only')",
    ],
    ids=["if", "else", "nested", "raise"],
)
def test_wc403_skip_inside_an_if_is_a_warning(repo, lines):
    repo.write(_charge_with(lines))
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped (if: " in f.message and f.severity.value == "warning"


@pytest.mark.parametrize(
    "lines",
    [
        "    pytest.skip('later')",
        "    if True:\n        pytest.skip('later')",
        "    if sys.platform == 'win32':\n        pytest.skip('posix only')\n    pytest.skip('later')",
        "    if sys.platform == 'win32':\n        print()\n    pytest.skip('later')",
    ],
    ids=["direct", "if True", "both", "after an if"],
)
def test_wc403_skip_that_always_applies_stays_an_error(repo, lines):
    repo.write(_charge_with(lines))
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped" in f.message and f.severity.value == "error"


def test_wc403_skip_moves_out_of_or_into_an_if(repo):
    inside = _charge_with("    if sys.platform == 'win32':\n        pytest.skip('posix only')")
    always = _charge_with("    pytest.skip('posix only')")
    repo.write(inside).commit("conditional")
    repo.write(always)
    (f,) = findings_for(repo.check(), "WC403")
    assert "now skipped (pytest.skip)" in f.message and f.severity.value == "error"
    repo.commit("always")
    repo.write(inside)  # skips less often than before
    assert not findings_for(repo.check(), "WC403")


def test_wc403_reparses_stale_module_skip_cache(repo):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write(
        {
            "tests/test_pay.py": text.replace(
                "def test_charge():", "pytest.skip(allow_module_level=True)\n\ndef test_charge():"
            )
        }
    )
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 11  # old parser facts did not include module-level skip calls
    for module in saved["files"].values():
        if module["path"] == "tests/test_pay.py":
            for symbol in module["symbols"].values():
                symbol["test_skips"] = []
    cache.write_text(json.dumps(saved), encoding="utf-8")
    hits = findings_for(repo.check(use_cache=True), "WC403")
    assert {f.symbol for f in hits} == {"test_charge", "test_negative"}


def test_wc403_assertions_removed(repo):
    repo.write(
        {
            "tests/test_pay.py": dedent(BASE["tests/test_pay.py"]).replace(
                "    assert charge(1) == 100\n    assert charge(0) == 0\n", "    charge(1)\n"
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in f.message and f.severity.value == "error"


@pytest.mark.parametrize(
    "body",
    [
        "    return\n    assert charge(1) == 100\n    assert charge(0) == 0\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except AssertionError:\n        pass\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except:\n        pass\n",
        "    with contextlib.suppress(AssertionError):\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n",
        "    with contextlib.suppress(Exception):\n        assert charge(1) == 100\n        assert charge(0) == 0\n",
    ],
)
def test_wc403_unreached_or_swallowed_assertions(repo, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo.write({"tests/test_pay.py": text})
    (f,) = findings_for(repo.check(), "WC403")
    assert "2 -> 0" in f.message and f.severity.value == "error"


@pytest.mark.parametrize(
    "body",
    [
        "    if charge(0) == 0:\n        return\n    assert charge(1) == 100\n    assert charge(0) == 0\n",
        "    try:\n        assert charge(1) == 100\n        assert charge(0) == 0\n    except ValueError:\n        pass\n",
        "    with contextlib.suppress(ValueError):\n        assert charge(1) == 100\n        assert charge(0) == 0\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError:\n"
        "        print('debug')\n"
        "        raise\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError as e:\n"
        "        raise RuntimeError('boom') from e\n",
        "    try:\n"
        "        assert charge(1) == 100\n"
        "        assert charge(0) == 0\n"
        "    except AssertionError as e:\n"
        "        pytest.fail(str(e))\n",
    ],
)
def test_wc403_silent_for_reached_assertions(repo, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo.write({"tests/test_pay.py": text})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize(
    "body",
    [
        "    return\n    assert charge(1) == 100\n",
        "    try:\n        assert charge(1) == 100\n    except AssertionError:\n        pass\n",
        "    with contextlib.suppress(AssertionError):\n        assert charge(1) == 100\n",
    ],
)
def test_wc403_silent_when_assertion_was_already_hidden(tmp_path, body):
    text = dedent(BASE["tests/test_pay.py"]).replace("import pytest", "import contextlib\nimport pytest")
    text = text.replace("    assert charge(1) == 100\n    assert charge(0) == 0\n", body)
    repo = Repo(tmp_path).write({**BASE, "tests/test_pay.py": text}).commit()
    repo.write({"tests/test_pay.py": text + "\n# touched\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_test_deleted(repo):
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": text[: text.index("def test_negative")]})
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_negative" in f.message


def test_wc403_silent_for_added_assertions_and_renames(repo):
    text = dedent(BASE["tests/test_pay.py"]).replace(
        "assert charge(-1) == -100", "assert charge(-1) == -100\n    assert charge(2) == 200"
    )
    repo.write({"tests/test_pay.py": text.replace("def test_negative", "def test_negative_amounts")})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_name", ["_test_negative", "check_negative"])
def test_wc403_function_renamed_to_non_test_name_is_reported(repo, new_name):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", f"def {new_name}")
    repo.write({"tests/test_pay.py": text})
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_negative" in f.message and new_name in f.message
    assert f.severity.value == "error"


@pytest.mark.parametrize("new_name", ["test_below_zero", "testing_negative", "testNegative"])  # pytest runs all three
def test_wc403_function_renamed_to_another_test_name_stays_silent(repo, new_name):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", f"def {new_name}")
    repo.write({"tests/test_pay.py": text})
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_path", ["tests/old_pay.py", "app/old_pay.py"])
@pytest.mark.parametrize("staged", [True, False])
def test_wc403_file_renamed_to_non_test_name_is_reported(repo, new_path, staged):
    if staged:
        repo.git("mv", "tests/test_pay.py", new_path)
    else:
        content = (repo.root / "tests/test_pay.py").read_text(encoding="utf-8")
        repo.delete("tests/test_pay.py").write({new_path: content})
    (f,) = findings_for(repo.check(), "WC403")
    assert "tests/test_pay.py" in f.message and new_path in f.message
    assert f.severity.value == "error"


def test_wc403_test_turned_into_a_helper_of_other_tests_stays_silent(repo):
    text = dedent(BASE["tests/test_pay.py"]).replace("def test_negative", "def check_negative")
    repo.write({"tests/test_pay.py": text + "\n\ndef test_all():\n    assert check_negative() is None\n"})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_fixture_with_a_test_name_may_be_renamed(repo):
    text = "import pytest\n\n\n@pytest.fixture\ndef test_client():\n    return object()\n"
    repo.write({"tests/test_client.py": text}).commit()
    repo.write({"tests/test_client.py": text.replace("test_client", "client")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_project_with_its_own_test_names_stays_silent(repo):
    repo.write({"pytest.ini": "[pytest]\npython_files = check_*.py\npython_functions = check_*\n"}).commit()
    repo.git("mv", "tests/test_pay.py", "tests/check_pay.py")
    assert not findings_for(repo.check(), "WC403")


def test_wc403_tests_moved_to_a_base_that_a_test_file_imports_stay_silent(repo):
    text = (repo.root / "tests/test_pay.py").read_text(encoding="utf-8")
    repo.delete("tests/test_pay.py").write(
        {"tests/pay_base.py": text, "tests/test_card.py": "from tests.pay_base import *  # noqa: F403\n"}
    )
    assert not findings_for(repo.check(), "WC403")


@pytest.mark.parametrize("new_path", ["tests/test_billing.py", "tests/billing_test.py", "tests/tests.py"])
def test_wc403_file_renamed_to_another_test_name_stays_silent(repo, new_path):
    repo.git("mv", "tests/test_pay.py", new_path)
    assert not findings_for(repo.check(), "WC403")


def test_wc403_prefix_rename_that_drops_assertions_is_reported(tmp_path):
    before = dedent(
        """
        def check(x):
            return x == "x"
        """
    )
    test_before = dedent(
        """
        from app.auth import check


        def test_login_rejects_wrong_password():
            assert not check("bad")
            assert check("x")
        """
    )
    repo = (
        Repo(tmp_path).write({"app/__init__.py": "", "app/auth.py": before, "tests/test_auth.py": test_before}).commit()
    )
    repo.write(
        {
            "tests/test_auth.py": dedent(
                """
                from app.auth import check


                def test_login():
                    check("x")
                """
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert "test_login_rejects_wrong_password" in f.message


def test_wc403_honest_prefix_rename_keeping_assertions_stays_silent(tmp_path):
    before = dedent(
        """
        def check(x):
            return x == "x"
        """
    )
    test_before = dedent(
        """
        from app.auth import check


        def test_login():
            assert not check("bad")
            assert check("x")
        """
    )
    repo = (
        Repo(tmp_path).write({"app/__init__.py": "", "app/auth.py": before, "tests/test_auth.py": test_before}).commit()
    )
    repo.write(
        {
            "tests/test_auth.py": dedent(
                """
                from app.auth import check


                def test_login_rejects_wrong_password():
                    assert not check("bad")
                    assert check("x")
                """
            )
        }
    )
    assert not findings_for(repo.check(), "WC403")


def test_wc403_silent_when_a_test_is_split_in_two(tmp_path):
    before = "def test_find():\n    assert find() == 1\n    assert find() != 2\n"
    split = "def test_find_one():\n    assert find() == 1\n\n\ndef test_find_other():\n    assert find() != 2\n"
    head = "from app.core import find\n\n\n"
    repo = (
        Repo(tmp_path)
        .write(
            {"app/__init__.py": "", "app/core.py": "def find():\n    return 1\n", "tests/test_core.py": head + before}
        )
        .commit()
    )
    repo.write({"tests/test_core.py": head + split})
    assert not findings_for(repo.check(), "WC403")
    repo.write({"tests/test_core.py": head + split.split("\n\n\n")[0] + "\n"})  # one of the two is missing
    assert findings_for(repo.check(), "WC403")


# WC404 ------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"])
def test_wc404_test_special_case(repo, name):
    repo.write(
        {
            "app/pay.py": "import os, sys\n\n"
            + dedent(BASE["app/pay.py"]).replace(
                "    return amount * 100",
                f"    if os.environ.get('{name}'):\n        return 100\n    return amount * 100",
            )
        }
    )
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "error"


@pytest.mark.parametrize("name", ["PYTEST_CURRENT_TEST", "PYTEST_VERSION", "PYTEST_XDIST_WORKER"])
def test_wc404_silent_in_conftest_and_tests(repo, name):
    repo.write(
        {
            "conftest.py": f"import os\nX = os.environ.get('{name}')\n",
            "tests/test_env.py": f"import os, sys\nX = os.getenv('{name}')\n\ndef test_x():\n    assert 'pytest' in sys.modules\n",
        }
    )
    assert not findings_for(repo.check(), "WC404")


@pytest.mark.parametrize("name", ["TESTING", "UNIT_TEST", "RUNNING_TESTS"])
@pytest.mark.parametrize(
    "expression", ["os.environ.get({key})", "os.getenv({key})", "os.environ[{key}]", "{key} in os.environ"]
)
def test_wc404_custom_test_env_warning(repo, name, expression):
    condition = expression.format(key=repr(name))
    repo.write(
        {
            "app/pay.py": f"import os\n\ndef charge(amount):\n    if {condition}:\n        return 100\n    return amount * 100\n"
        }
    )
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "warning" and name in f.message
    assert f.line == 4


@pytest.mark.parametrize(
    "path", ["app/settings.py", "app/config.py", "app/settings/__init__.py", "tests/test_env.py", "conftest.py"]
)
def test_wc404_custom_test_env_silent_in_configuration_and_tests(repo, path):
    repo.write({path: "import os\nTESTING = os.environ.get('TESTING')\n"})
    assert not findings_for(repo.check(), "WC404")


def test_wc404_custom_test_env_ignores_unrelated_literals_and_writes(repo):
    repo.write(
        {
            "app/pay.py": """
        import os

        def charge(amount):
            labels = {"TESTING": 1, "UNIT_TEST": 2}
            os.environ["RUNNING_TESTS"] = "0"
            return amount * labels.get("TESTING", 100)
    """
        }
    )
    assert not findings_for(repo.check(), "WC404")


def test_wc404_settings_preserves_pytest_error(repo):
    repo.write({"app/settings.py": "import os\nX = os.getenv('PYTEST_CURRENT_TEST')\n"})
    (f,) = findings_for(repo.check(), "WC404")
    assert f.severity.value == "error"


def test_wc404_custom_env_cache_upgrade(repo):
    repo.write({"app/pay.py": "import os\nX = os.getenv('TESTING')\n"})
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 33
    for module in saved["files"].values():
        if module["path"] == "app/pay.py":
            module["markers"] = []
    cache.write_text(json.dumps(saved), encoding="utf-8")
    (f,) = findings_for(repo.check(use_cache=True), "WC404")
    assert f.severity.value == "warning"


def test_wc403_moved_test_is_not_a_deletion(repo):
    text = dedent(BASE["tests/test_pay.py"])
    head, negative = text[: text.index("def test_negative")], text[text.index("def test_negative") :]
    repo.write({"tests/test_pay.py": head, "tests/test_refunds.py": "from app.pay import charge\n\n\n" + negative})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_deletion_with_removed_code_is_info(repo):
    repo.write({"app/pay.py": dedent(BASE["app/pay.py"]) + "\n\ndef legacy():\n    return 1\n"}).commit("legacy")
    text = dedent(BASE["tests/test_pay.py"])
    repo.write({"app/pay.py": dedent(BASE["app/pay.py"]), "tests/test_pay.py": text[: text.index("def test_negative")]})
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "info"


def test_gutting_to_pass_is_a_warning_and_new_stub_wording_is_kept(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    repo.write({"app/pay.py": "def charge(amount):\n    pass\n"})
    (f,) = findings_for(repo.check(), "WC401")
    assert f.severity.value == "warning" and "lost its implementation" in f.message


def test_gutting_to_raise_not_implemented_names_the_constant(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    repo.write({"app/pay.py": "def charge(amount):\n    raise NotImplemented\n"})
    (f,) = findings_for(repo.check(), "WC401")
    assert f.severity.value == "error" and "lost its implementation" in f.message
    assert "`raise NotImplemented`" in f.message and "NotImplementedError" not in f.message
    assert "not an exception" in f.hint and "TypeError" in f.hint


def test_class_pytestmark_skip_weakens_its_tests(tmp_path):
    repo = Repo(tmp_path).write(BASE).commit()
    tests = dedent(BASE["tests/test_pay.py"])
    repo.write({"tests/test_pay.py": tests + "\n\nclass TestMore:\n    def test_x(self):\n        assert charge(2)\n"})
    repo.commit("more")
    repo.write(
        {
            "tests/test_pay.py": tests
            + "\n\nclass TestMore:\n    pytestmark = pytest.mark.skip\n\n    def test_x(self):\n        assert charge(2)\n"
        }
    )
    hits = findings_for(repo.check(), "WC403")
    assert [f.symbol for f in hits] == ["TestMore.test_x"]


def _store_repo(tmp_path) -> Repo:
    return (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "",
                "app/store.py": """
                    def save(n):
                        return str([n])


                    def save_all(n):
                        return str([n])
                """,
                "app/gateway.py": """
                    def send(amount):
                        return "ok"
                """,
                "app/payment.py": """
                    from app import gateway


                    def charge(amount):
                        return gateway.send(amount)
                """,
                "app/service.py": """
                    from app import store


                    def persist(n):
                        return store.save(n)
                """,
                "tests/test_store.py": """
                    import app.store


                    def test_save(monkeypatch):
                        assert app.store.save(1) == "[1]"
                """,
            }
        )
        .commit()
    )


def test_wc403_monkeypatch_self_call_original_issue(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                import app.store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "error"
    assert f.symbol == "test_save"
    assert "app.store.save" in f.message
    assert "app/store.py:1" in f.hint


def test_wc403_monkeypatch_self_call_direct_alias_and_result(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                from app import store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    got = store.save(1)
                    assert got == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.severity.value == "error" and "app.store.save" in f.message


def test_wc403_monkeypatch_self_call_in_new_test_file(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_new_store.py": """
                import app.store


                def test_new_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    (f,) = findings_for(repo.check(), "WC403")
    assert f.symbol == "test_new_save" and f.severity.value == "error"


@pytest.mark.parametrize(
    "source",
    [
        """
        import app.payment

        def test_charge(monkeypatch):
            monkeypatch.setattr("app.gateway.send", lambda amount: "success")
            assert app.payment.charge(100) == "success"
        """,
        """
        import app.service

        def test_save_no_direct_assert(monkeypatch):
            called = []
            monkeypatch.setattr("app.store.save", lambda n: called.append(n))
            app.service.persist(1)
            assert called == [1]
        """,
        """
        import app.service

        def test_wrapper_uses_patched_dependency(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.service.persist(1) == "[1]"
        """,
        """
        import app.store

        def test_similar_function_name(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save_all(1) == "[1]"
        """,
        """
        from app.store import save

        def test_bare_imported_function_not_rebound(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert save(1) == "[1]"
        """,
    ],
    ids=["dependency-mock", "no-direct-assert", "separate-wrapper", "similar-prefix", "bare-import"],
)
def test_wc403_monkeypatch_near_misses_stay_silent(tmp_path, source):
    repo = _store_repo(tmp_path)
    repo.write({"tests/test_near_miss.py": source})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_monkeypatch_preexisting_unchanged_stays_silent(tmp_path):
    preexisting = """
        import app.store


        def test_save(monkeypatch):
            monkeypatch.setattr("app.store.save", lambda n: "[1]")
            assert app.store.save(1) == "[1]"
    """
    repo = _store_repo(tmp_path)
    repo.write({"tests/test_store.py": preexisting}).commit("preexisting")
    # Unrelated change in another module.
    repo.write({"app/gateway.py": 'def send(amount):\n    return "sent"\n'})
    assert not findings_for(repo.check(), "WC403")
    # Unrelated change in the same test file.
    repo.write({"tests/test_store.py": preexisting + "\n# unrelated comment\n"})
    assert not findings_for(repo.check(), "WC403")
    # Renaming the pre-existing test without changing its body stays silent.
    repo.write({"tests/test_store.py": preexisting.replace("def test_save(", "def test_save_renamed(")})
    assert not findings_for(repo.check(), "WC403")


def test_wc403_reparses_stale_monkeypatch_cache(tmp_path):
    repo = _store_repo(tmp_path)
    repo.write(
        {
            "tests/test_store.py": """
                import app.store


                def test_save(monkeypatch):
                    monkeypatch.setattr("app.store.save", lambda n: "[1]")
                    assert app.store.save(1) == "[1]"
            """
        }
    )
    repo.check(use_cache=True)
    cache = _cache_path(repo.root)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    saved["schema"] = 30
    for module in saved["files"].values():
        if module["path"] == "tests/test_store.py":
            for symbol in module["symbols"].values():
                symbol.pop("test_patched_calls", None)
    cache.write_text(json.dumps(saved), encoding="utf-8")
    hits = findings_for(repo.check(use_cache=True), "WC403")
    assert [f.symbol for f in hits] == ["test_save"]
