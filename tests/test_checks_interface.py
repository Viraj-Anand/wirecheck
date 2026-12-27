"""Interface rules WC201–WC203."""

from textwrap import dedent

import pytest

from helpers_repo import Repo, findings_for

BASE = {
    "app/__init__.py": "",
    "app/users.py": """
        from dataclasses import dataclass


        def create_user(email, name=None, *, active=True):
            return {"email": email, "name": name, "active": active}


        def flexible(*args, **kwargs):
            return args, kwargs


        class Repo:
            def __init__(self, db):
                self.db = db

            def get(self, key, default=None):
                return self.db.get(key, default)

            @staticmethod
            def normalise(key):
                return key.lower()


        @dataclass
        class Point:
            x: int
            y: int = 0


        class Plain:
            pass
    """,
    "app/api.py": """
        from app.users import create_user, Repo, Point, Plain, flexible


        def register(email):
            return create_user(email, name="x")


        def fetch(repo: Repo, key):
            return repo.get(key)
    """,
}


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path).write(BASE).commit()


def _append(path: str, text: str) -> dict:
    return {path: dedent(BASE[path]) + "\n" + dedent(text)}


# WC201 ------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "call, problem",
    [
        ('create_user("a", role="admin")', "has no parameter `role`"),
        ("create_user()", "missing required argument `email`"),
        ('create_user("a", "b", "c")', "takes at most 2"),
        ("Repo(db=None, cache=1)", "has no parameter `cache`"),
        ("Repo()", "missing required argument `db`"),
        ("Point(x=1, z=2)", "has no field `z`"),
        ("Plain(1)", "takes no arguments"),
        ('Repo.normalise("A", "B")', "takes at most 1"),
    ],
)
def test_wc201_bad_calls(repo, call, problem):
    repo.write(_append("app/api.py", f"def new():\n    return {call}\n"))
    found = findings_for(repo.check(), "WC201")
    assert len(found) == 1 and problem in found[0].message, found
    assert "Signature:" in found[0].hint and "app/users.py" in found[0].hint


def test_wc201_method_call_on_typed_receiver(repo):
    repo.write(_append("app/api.py", "def again(repo: Repo):\n    return repo.get('k', 1, 2)\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert "Repo.get" in f.message and "takes at most 2" in f.message
    assert "(key, default=...)" in f.hint  # self is not shown to the caller


def test_wc201_keyword_typo_gets_suggestion(repo):
    repo.write(_append("app/api.py", "def again():\n    return create_user('a', nmae='x')\n"))
    (f,) = findings_for(repo.check(), "WC201")
    assert "`name`" in f.hint


@pytest.mark.parametrize(
    "call",
    [
        'create_user("a", name="b", active=False)',
        "flexible(1, 2, x=3)",
        "create_user(*args)",
        "create_user(**opts)",
        "Point(1, y=2)",
        'Repo.normalise("A")',
        "print(1, 2, sep='')",
    ],
)
def test_wc201_silent_for_valid_or_uncheckable_calls(repo, call):
    repo.write(_append("app/api.py", f"def new(args, opts):\n    return {call}\n"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_silent_for_decorated_function(repo):
    repo.write(
        {
            "app/tasks.py": """
                import functools


                def task(fn):
                    @functools.wraps(fn)
                    def wrapper(*a, **k):
                        return fn(*a, **k)
                    return wrapper


                @task
                def send(to):
                    return to


                def go():
                    return send("a", retries=3)
            """
        }
    )
    assert not findings_for(repo.check(), "WC201")


ATTRS_MODELS = """
    from dataclasses import dataclass

    import attr
    import attrs


    @attrs.define
    class Conn:
        _host: str
        port: int = 80


    @attr.s
    class Old:
        _host = attr.ib()
        port = attr.ib(default=80)


    @attrs.define
    class Aliased:
        _host: str = attrs.field(alias="address")


    @attrs.define
    class Unclear:
        _host: str = attrs.field(alias=ALIAS)


    @dataclass
    class Plain:
        _host: str
"""


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ('Conn(_host="db")', "has no field `_host`", "Did you mean `host`?"),
        ('Old(_host="db")', "has no field `_host`", "Old(host=..., port=...)"),
        ('Old(host="db", prot=1)', "has no field `prot`", "Did you mean `port`?"),
        ('Aliased(host="db")', "has no field `host`", "Aliased(address=...)"),
        ('Plain(host="db")', "has no field `host`", "Did you mean `_host`?"),
    ],
)
def test_wc201_attrs_init_names(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": ATTRS_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import Conn, Old, Aliased, Plain\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        'Conn(host="db", port=5432)',
        'Old(host="db", port=1)',
        'Aliased(address="db")',
        'Unclear(anything="db")',
        'Plain(_host="db")',
    ],
)
def test_wc201_attrs_init_names_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": ATTRS_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import Conn, Old, Aliased, Unclear, Plain\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


INIT_FALSE_MODELS = """
    import dataclasses
    from dataclasses import KW_ONLY, dataclass, field

    import attr
    import attrs


    @dataclass
    class User:
        name: str
        _: KW_ONLY
        age: int = 0
        hidden: int = field(init=False, default=0)


    @dataclass
    class Dotted:
        name: str
        _: dataclasses.KW_ONLY
        hidden: int = dataclasses.field(init=False, default=0)


    @dataclass
    class Unknown:
        hidden: int = field(init=FLAG, default=0)


    @attrs.define
    class Conn:
        host: str
        cache: dict = attrs.field(init=False, factory=dict)


    @attr.s
    class Old:
        host = attr.ib()
        cache = attr.ib(init=False, factory=dict)
"""


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ('User("a", hidden=4)', "has no field `hidden`", "User(name=..., *, age=...)"),
        ('User("a", agee=3)', "has no field `agee`", "User(name=..., *, age=...)"),
        ('Dotted("a", hidden=4)', "has no field `hidden`", "Dotted(name=...)"),
        ('Conn("db", cache={})', "has no field `cache`", "Conn(host=...)"),
        ('Old("db", cache={})', "has no field `cache`", "Old(host=...)"),
    ],
)
def test_wc201_init_false_and_kw_only(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": INIT_FALSE_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import User, Dotted, Conn, Old\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        'User("a", age=3)',
        'Dotted(name="a")',
        "Unknown(hidden=1)",
        'Conn(host="db")',
        'Old(host="db")',
    ],
)
def test_wc201_init_false_and_kw_only_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": INIT_FALSE_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import User, Dotted, Unknown, Conn, Old\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


POSITIONAL_MODELS = """
    from dataclasses import KW_ONLY, dataclass, field
    from typing import NamedTuple, TypedDict

    import attrs


    class Pt(NamedTuple):
        x: int
        y: int = 0


    @dataclass
    class User:
        name: str
        _: KW_ONLY
        age: int = 0
        nick: str = field(default="", kw_only=False)


    @dataclass(kw_only=True)
    class Opts:
        verbose: bool = False
        level: int = field(default=0, kw_only=False)


    @dataclass
    class Child(User):
        email: str = ""


    @attrs.define
    class Conn:
        host: str
        port: int = attrs.field(default=80, kw_only=True)


    @attrs.define(kw_only=True)
    class Strict:
        host: str


    @dataclass(kw_only=FLAG)
    class Maybe:
        a: int
        b: int = 0


    class Cfg(TypedDict, total=False):
        host: str
"""
POSITIONAL_NAMES = "Pt, User, Opts, Child, Conn, Strict, Maybe, Cfg"


@pytest.mark.parametrize(
    "call, problem, hint",
    [
        ("Pt(1, 2, 3)", "takes at most 2 positional argument(s) but 3 were given", "Pt(x=..., y=...)"),
        ('User("a", "n", 3)', "takes at most 2 positional", "User(name=..., nick=..., *, age=...)"),
        ("Opts(1, True)", "takes at most 1 positional", "Opts(level=..., *, verbose=...)"),
        ('Child("a", "n", "e", 4)', "takes at most 3 positional", "Child(name=..., nick=..., email=..., *, age=...)"),
        ('Conn("db", 80)', "takes at most 1 positional", "Conn(host=..., *, port=...)"),
    ],
)
def test_wc201_surplus_positionals(tmp_path, call, problem, hint):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": POSITIONAL_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import {POSITIONAL_NAMES}\n\n{call}\n"})
    (f,) = findings_for(repo.check(), "WC201")
    assert problem in f.message and hint in f.hint, f


@pytest.mark.parametrize(
    "call",
    [
        "Pt(1, 2)",
        'User("a", "n", age=3)',
        "Opts(1, verbose=True)",
        'Child("a", "n", "e", age=1)',
        'Conn("db", port=1)',
        'Strict("db")',  # attrs class-level kw_only: unknown, so every field counts as positional
        "Maybe(1, 2)",
        'Cfg({"host": "h"})',
        'Cfg(host="h")',
    ],
)
def test_wc201_surplus_positionals_silent(tmp_path, call):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/models.py": POSITIONAL_MODELS}).commit()
    repo.write({"app/use.py": f"from app.models import {POSITIONAL_NAMES}\n\n{call}\n"})
    assert not findings_for(repo.check(), "WC201")


# WC202 ------------------------------------------------------------------------------
def test_wc202_signature_change_breaks_existing_caller(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def create_user(email, name=None, *, active=True):", "def create_user(email, tenant, *, active=True):"
    )
    repo.write({"app/users.py": changed})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "app/api.py" and "create_user" in f.message
    assert "tenant" in f.hint


def test_wc202_compatible_change_is_silent(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def create_user(email, name=None, *, active=True):",
        "def create_user(email, name=None, *, active=True, tenant=None):",
    )
    repo.write({"app/users.py": changed})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_method_signature_change(repo):
    changed = dedent(BASE["app/users.py"]).replace(
        "def get(self, key, default=None):", "def get(self, key, *, default=None, strict):"
    )
    repo.write({"app/users.py": changed})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "app/api.py" and "strict" in f.message


# A property can be accessed as a value, but a converted method must not still be called.
@pytest.mark.parametrize("new_call", [False, True])
def test_wc202_method_converted_to_property(tmp_path, new_call):
    models = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\n\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": models, "use.py": caller if not new_call else ""}).commit()
    repo.write({"models.py": models.replace("    def total", "    @property\n    def total"), "use.py": caller})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "use.py" and f.line == 4
    assert "Cart.total" in f.message and "property" in f.message
    assert "models.py:3" in f.hint and "parentheses" in f.hint


@pytest.mark.parametrize("getter", ["return lambda: 1", "return self.callback"])
def test_wc202_callable_or_unknown_property_is_silent(tmp_path, getter):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": f"class Cart:\n    @property\n    def total(self):\n        {getter}\n"})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_callable_property_annotation_is_silent(tmp_path):
    before = "from typing import Callable\nclass Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write(
        {
            "models.py": "from typing import Callable\nclass Cart:\n    @property\n    def total(self) -> Callable[[], int]:\n        return lambda: 1\n"
        }
    )
    assert not findings_for(repo.check(), "WC202")


def test_wc202_existing_property_is_silent(tmp_path):
    models = "class Cart:\n    @property\n    def total(self):\n        return 1\n"
    repo = Repo(tmp_path).write({"models.py": models}).commit()
    repo.write({"use.py": "from models import Cart\ncart = Cart()\ncart.total()\n"})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_property_access_without_call_is_silent(tmp_path):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    repo = (
        Repo(tmp_path)
        .write({"models.py": before, "use.py": "from models import Cart\ncart = Cart()\ncart.total()\n"})
        .commit()
    )
    repo.write(
        {
            "models.py": before.replace("    def total", "    @property\n    def total"),
            "use.py": "from models import Cart\ncart = Cart()\ncart.total\n",
        }
    )
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("annotation", ["int", "str", "'int'"])
def test_wc202_annotated_non_callable_property(tmp_path, annotation):
    before = "class Cart:\n    def total(self):\n        return self.value\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("def total(self):", f"@property\n    def total(self) -> {annotation}:")})
    (f,) = findings_for(repo.check(), "WC202")
    assert f.path == "use.py" and "Cart.total" in f.message


def test_wc202_new_property_and_call_is_silent(tmp_path):
    repo = Repo(tmp_path).write({"models.py": "class Cart:\n    pass\n"}).commit()
    repo.write(
        {
            "models.py": "class Cart:\n    @property\n    def total(self):\n        return 1\n",
            "use.py": "from models import Cart\ncart = Cart()\ncart.total()\n",
        }
    )
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("override", [False, True])
def test_wc202_inherited_property_dispatch(tmp_path, override):
    child = (
        "class Child(Cart):\n    def total(self):\n        return 2\n" if override else "class Child(Cart):\n    pass\n"
    )
    models = "class Cart:\n    def total(self):\n        return 1\n\n" + child
    caller = "from models import Child\ncart = Child()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": models, "use.py": caller}).commit()
    repo.write({"models.py": models.replace("class Cart:\n    def", "class Cart:\n    @property\n    def", 1)})
    assert len(findings_for(repo.check(), "WC202")) == (0 if override else 1)


@pytest.mark.parametrize(
    "before",
    [
        "from external import Base\nclass Cart(Base):\n    def total(self):\n        return 1\n",
        "class Cart:\n    def __getattribute__(self, name):\n        return lambda: 1\n    def total(self):\n        return 1\n",
        "from external import property\nclass Cart:\n    def total(self):\n        return 1\n",
    ],
)
def test_wc202_uncertain_property_dispatch_is_silent(tmp_path, before):
    caller = "from models import Cart\ncart = Cart()\ncart.total()\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("    def total", "    @property\n    def total")})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_preexisting_invalid_call_is_silent(tmp_path):
    before = "class Cart:\n    def total(self):\n        return 1\n"
    caller = "from models import Cart\ncart = Cart()\ncart.total(1)\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": before.replace("    def total", "    @property\n    def total")})
    assert not findings_for(repo.check(), "WC202")


def _convert_property(
    tmp_path, reader, *, getter="return 3", after=None, extra="", current_read=None, method="def vat(self):"
):
    models = f"class Cart:\n    @property\n    def vat(self):\n        {getter}\n" + extra
    repo = Repo(tmp_path).write({"models.py": models, "use.py": reader}).commit()
    repo.write({"models.py": after or models.replace("    @property\n    def vat(self):", f"    {method}", 1)})
    if current_read is not None:
        repo.write({"use.py": current_read})
    return repo


@pytest.mark.parametrize("expr", ["cart.vat * 2", "2 + cart.vat", "-cart.vat", "cart.vat[0]"])
def test_wc202_property_becomes_method_in_unchanged_value_use(tmp_path, expr):
    reader = f"from models import Cart\ndef total(cart: Cart):\n    return {expr}\n"
    repo = _convert_property(tmp_path, reader, getter="return self.rate")
    (f,) = findings_for(repo.check(), "WC202")
    assert (f.path, f.line, f.symbol) == ("use.py", 3, "models.Cart.vat")
    assert "property" in f.message and "method" in f.message
    assert "Cart.vat()" in f.hint and "models.py:2" in f.hint


@pytest.mark.parametrize("stmt", ["value = cart.vat", "value: int = cart.vat", "return cart.vat"])
def test_wc202_property_known_value_forwarded(tmp_path, stmt):
    reader = f"from models import Cart\ndef total():\n    cart = Cart()\n    {stmt}\n"
    repo = _convert_property(tmp_path, reader, current_read=reader + "# unrelated edit\n")
    assert [f.line for f in findings_for(repo.check(), "WC202")] == [4]


def test_wc202_property_method_with_required_argument_has_accurate_hint(tmp_path):
    reader = "from models import Cart\ndef total(cart: Cart):\n    return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, method="def vat(self, country):")
    (f,) = findings_for(repo.check(), "WC202")
    assert "Cart.vat(country)" in f.hint


@pytest.mark.parametrize("override", [False, True])
def test_wc202_property_read_with_inheritance(tmp_path, override):
    child = "\nclass Child(Cart):\n" + ("    @property\n    def vat(self): return 2\n" if override else "    pass\n")
    reader = "from models import Child, Cart\ndef f(cart: Child): return cart.vat * 2\ndef g(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, extra=child)
    assert [f.line for f in findings_for(repo.check(), "WC202")] == ([] if override else [2, 3])


@pytest.mark.parametrize(
    ("reader", "getter"),
    [
        ("cart.vat()", "return 3"),
        ("cart.vat = 3", "return 3"),
        ("del cart.vat", "return 3"),
        ("cb = cart.vat", "return lambda: 3"),
        ("return cart.vat", "return self.unknown"),
        ("register(cart.vat)", "return lambda: 3"),
        ("return callable(cart.vat)", "return lambda: 3"),
        ("return Cart.vat", "return 3"),
        ("return '%s' % cart.vat", "return 3"),
        ("with pytest.raises(TypeError):\n        return cart.vat * 2", "return 3"),
    ],
)
def test_wc202_property_to_method_near_misses(tmp_path, reader, getter):
    use = f"from models import Cart\nimport pytest\ndef f(cart: Cart):\n    {reader}\n"
    repo = _convert_property(tmp_path, use, getter=getter)
    assert not findings_for(repo.check(), "WC202")


def test_wc202_changed_read_is_not_a_stranded_caller(tmp_path):
    old = "from models import Cart\ndef total(cart: Cart): return 0\n"
    repo = _convert_property(tmp_path, old, current_read=old.replace("return 0", "return cart.vat * 2"))
    assert not findings_for(repo.check(), "WC202")


def test_wc202_instance_read_not_class_descriptor(tmp_path):
    extra = "\n    def instance(this): return this.vat * 2\n    @classmethod\n    def desc(klass): return klass.vat\n"
    repo = _convert_property(tmp_path, "", extra=extra)
    found = findings_for(repo.check(), "WC202")
    assert [(f.path, f.line) for f in found] == [("models.py", 5)]


@pytest.mark.parametrize("method", ["@replaced\n    def vat(self):", "@property\n    def vat(self):"])
def test_wc202_no_proven_method_conversion(tmp_path, method):
    reader = "from models import Cart\ndef total(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader, method=method)
    assert not findings_for(repo.check(), "WC202")


def test_wc202_property_method_cache_parity(tmp_path):
    reader = "from models import Cart\ndef total(cart: Cart): return cart.vat * 2\n"
    repo = _convert_property(tmp_path, reader)
    expected = findings_for(repo.check(), "WC202")
    assert len(expected) == 1
    assert findings_for(repo.check(use_cache=True), "WC202") == expected
    assert findings_for(repo.check(use_cache=True), "WC202") == expected


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("cart\n        .vat()", "cart\n        .vat"),
        ("cart\n        .other", "cart\n        .vat"),
        ("cart.vat\n        is None", "cart.vat\n        * 2"),
    ],
)
def test_wc202_property_use_edited_on_a_continuation_line(tmp_path, before, after):
    reader = f"from models import Cart\ndef f(cart: Cart):\n    return (\n        {before}\n    )\n"
    repo = _convert_property(tmp_path, reader, current_read=reader.replace(before, after))
    assert not findings_for(repo.check(), "WC202")


def test_wc202_old_broken_getter_is_not_a_regression(tmp_path):
    reader = "from models import Cart\ndef f(cart: Cart): return cart.vat * 2\n"
    before = "class Cart:\n    @property\n    def vat(self, required): return 3\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": reader}).commit()
    repo.write({"models.py": before.replace("    @property\n", "")})
    assert not findings_for(repo.check(), "WC202")


def test_wc202_removed_child_override_does_not_strand_a_callback(tmp_path):
    reader = "from models import Child\ndef f(child: Child): return child.vat\n"
    before = (
        "class Cart:\n    @property\n    def vat(self): return 3\nclass Child(Cart):\n    def vat(self): return 4\n"
    )
    repo = Repo(tmp_path).write({"models.py": before, "use.py": reader}).commit()
    repo.write({"models.py": before.replace("    @property\n", "").replace("    def vat(self): return 4", "    pass")})
    assert not findings_for(repo.check(), "WC202")


@pytest.mark.parametrize("rebind", ["annotation", "import"])
def test_wc202_changed_receiver_does_not_strand_a_callback(tmp_path, rebind):
    reader = (
        "from models import Other as T\ndef f(cart: T):\n    return cart.vat\n"
        if rebind == "import"
        else "from models import Other, Cart\ndef f(cart: Other):\n    return cart.vat\n"
    )
    current = reader.replace("Other as T", "Cart as T").replace("cart: Other", "cart: Cart")
    repo = _convert_property(
        tmp_path, reader, extra="\nclass Other:\n    def vat(self): return 3\n", current_read=current
    )
    assert not findings_for(repo.check(), "WC202")


# Two parameters change places: the old call still fits, but its arguments go to the wrong names.
def _swap(tmp_path, before, after, call):
    name = before.split()[1].split("(")[0].rstrip(":")
    caller = f"from models import {name}\n\n{call}\n"
    repo = Repo(tmp_path).write({"models.py": before, "use.py": caller}).commit()
    repo.write({"models.py": after})
    return findings_for(repo.check(), "WC202")


@pytest.mark.parametrize(
    "before, after, call",
    [
        ("def move(dst, src): ...\n", "def move(src, dst): ...\n", 'move("a", "b")'),
        ("def move(dst, src): ...\n", "def move(src, dst, force=False): ...\n", 'move("a", "b")'),
        ("def move(a=0, b=0, c=0): ...\n", "def move(c=0, a=0, b=0): ...\n", "move(1, 2)"),
        ("def move(a, b, c): ...\n", "def move(c, b, a): ...\n", "move(1, 2, 3)"),
        (
            "class Disk:\n    def move(self, dst, src): ...\n",
            "class Disk:\n    def move(self, src, dst): ...\n",
            'disk = Disk()\ndisk.move("a", "b")',
        ),
        (
            "class Move:\n    def __init__(self, dst, src): ...\n",
            "class Move:\n    def __init__(self, src, dst): ...\n",
            'Move("a", "b")',
        ),
    ],
)
def test_wc202_swapped_parameters(tmp_path, before, after, call):
    (f,) = _swap(tmp_path, before, after, call)
    assert f.path == "use.py" and f.severity == "warning"
    assert "old order" in f.message and "by keyword" in f.hint


def test_wc202_swapped_positional_only_parameters(tmp_path):
    (f,) = _swap(tmp_path, "def move(dst, src, /): ...\n", "def move(src, dst, /): ...\n", "move(1, 2)")
    assert "Reorder the arguments" in f.hint and "keyword" not in f.hint


@pytest.mark.parametrize(
    "before, after, call",
    [
        # Calls with keywords are fine, and so is one positional argument that moved.
        ("def move(dst, src): ...\n", "def move(src, dst): ...\n", 'move(src="b", dst="a")'),
        ("def move(x, dst, src): ...\n", "def move(x, src, dst): ...\n", "move(1)"),
        # The moved parameters are not passed.
        ("def move(a, b=0, c=0): ...\n", "def move(a, c=0, b=0): ...\n", "move(1)"),
        # A rename is not a swap, and neither is a parameter added or removed.
        ("def move(dst, src): ...\n", "def move(target, source): ...\n", "move(1, 2)"),
        ("def move(a, b): ...\n", "def move(x, a, b=0): ...\n", "move(1, 2)"),
        ("def move(a, b, c=0): ...\n", "def move(b, c=0): ...\n", "move(1, 2)"),
        ("def move(*, dst, src): ...\n", "def move(*, src, dst): ...\n", "move(dst=1, src=2)"),
    ],
)
def test_wc202_reordered_parameters_near_misses(tmp_path, before, after, call):
    assert not _swap(tmp_path, before, after, call)


@pytest.mark.parametrize("fixed", ['move(\n    "b",\n    "a",\n)', 'move(\n    "a",\n    "b",\n)'])
def test_wc202_swapped_parameters_multiline_call(tmp_path, fixed):
    """A call whose arguments were edited with the signature is not an old call, even if `move(` was not."""
    old = 'from models import move\n\nmove(\n    "a",\n    "b",\n)\n'
    repo = Repo(tmp_path).write({"models.py": "def move(dst, src): ...\n", "use.py": old}).commit()
    repo.write({"models.py": "def move(src, dst): ...\n", "use.py": f"from models import move\n\n{fixed}\n"})
    assert len(findings_for(repo.check(), "WC202")) == (0 if '"b",\n    "a"' in fixed else 1)


# WC203 ------------------------------------------------------------------------------
def test_wc203_renamed_function_still_imported(repo):
    changed = dedent(BASE["app/users.py"]).replace("def create_user(", "def make_user(")
    repo.write({"app/users.py": changed})
    found = findings_for(repo.check(), "WC203")
    assert found and all(f.path == "app/api.py" for f in found)
    assert any("renamed to `make_user`" in f.message for f in found)


def test_wc203_deleted_module_still_imported(repo):
    repo.write({"app/extra.py": "VALUE = 1\n", "app/use.py": "from app.extra import VALUE\n"}).commit("extra")
    repo.delete("app/extra.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "app/use.py" and "deletes" in f.message


def test_wc203_silent_when_callers_updated(repo):
    users = dedent(BASE["app/users.py"]).replace("def create_user(", "def make_user(")
    api = dedent(BASE["app/api.py"]).replace("create_user", "make_user")
    repo.write({"app/users.py": users, "app/api.py": api})
    assert not findings_for(repo.check(), "WC203")


STORE = """
    from app.disk import sync

    __all__ = [
        "load",
        "save",
        "sync",
    ]

    def load():
        return 1

    def save(value):
        return value
    """
WITHOUT_SAVE = dedent(STORE).replace("def save(value):\n    return value\n", "")


@pytest.mark.parametrize(
    ("changed", "line", "message", "hint"),
    [
        (WITHOUT_SAVE, 5, "lists `save`, which this change removes", "Take `save` out"),
        (
            dedent(STORE).replace("def save(", "def store("),
            5,
            "lists `save`, which this change renamed to `store`",
            "List `store` instead",
        ),
        (dedent(STORE).replace("from app.disk import sync\n", ""), 4, "lists `sync`", "Take `sync` out"),
        # The edit touches the line of `__all__` itself.
        (
            '__all__ = ["load", "save", "new"]\ndef load():\n    return 1\ndef new():\n    return 2\n',
            1,
            "lists `save`",
            "",
        ),
    ],
)
def test_wc203_removed_name_still_in_dunder_all(tmp_path, changed, line, message, hint):
    disk = "def sync():\n    return 0\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/disk.py": disk, "app/store.py": STORE}).commit()
    repo.write({"app/store.py": changed})
    (f,) = findings_for(repo.check(), "WC203")
    assert (f.path, f.line) == ("app/store.py", line)
    assert message in f.message and hint in f.hint and "from app.store import *" in f.hint


@pytest.mark.parametrize(
    "changed",
    [
        WITHOUT_SAVE.replace('    "save",\n', ""),
        WITHOUT_SAVE + "\ndef __getattr__(name):\n    return name\n",
        WITHOUT_SAVE + "\nimport lazy\n__getattr__, __dir__, _ = lazy.attach(__name__)\n",
        WITHOUT_SAVE + "\nfrom app.disk import *\n",
        WITHOUT_SAVE + "\nfrom app.disk import sync as save\n",
        WITHOUT_SAVE + "\nfrom app import disk\n__all__ += disk.__all__\n",
        WITHOUT_SAVE + "\ntry:\n    from fast import save\nexcept ImportError:\n    save = None\n",
        WITHOUT_SAVE + '\n__all__.remove("save")\n',
        WITHOUT_SAVE + '\nglobals()["save"] = load\n',
    ],
    ids=[
        "updated",
        "getattr",
        "lazy-getattr",
        "star-import",
        "imported",
        "built-from-another-module",
        "try",
        "remove",
        "globals",
    ],
)
def test_wc203_dunder_all_that_still_holds_or_cannot_be_known(tmp_path, changed):
    disk = "__all__ = ['sync']\ndef sync():\n    return 0\n"
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/disk.py": disk, "app/store.py": STORE}).commit()
    repo.write({"app/store.py": changed})
    assert not findings_for(repo.check(), "WC203")


def test_wc203_name_missing_from_dunder_all_before_the_change_is_not_reported(tmp_path):
    repo = Repo(tmp_path).write({"app/__init__.py": "", "app/store.py": WITHOUT_SAVE.split("\n", 2)[2]}).commit()
    repo.write({"app/store.py": WITHOUT_SAVE.split("\n", 2)[2] + "\ndef other():\n    return 3\n"})
    assert not findings_for(repo.check(), "WC203")


def test_deleted_module_hint_names_the_new_module_that_defines_the_name(tmp_path):
    repo = (
        Repo(tmp_path)
        .write(
            {
                "app/__init__.py": "from app import b\n",
                "app/a.py": "def f(x):\n    return x\n",
                "app/b.py": "from app.a import f\nprint(f(1))\n",
            }
        )
        .commit()
    )
    repo.delete("app/a.py").write({"app/c.py": "def f(x):\n    y = x\n    return y\n"})
    (hit,) = [f for f in findings_for(repo.check(), "WC203") if f.path == "app/b.py"]
    assert "deletes" in hit.message and "from app.c import f" in hit.hint


# WC201: dataclasses.replace / _replace ----------------------------------------------
def _replace_use(imports: str, body: str) -> dict:
    return _append("app/api.py", f"{imports}\n\n\ndef bump(p: Point):\n    return {body}\n")


def test_wc201_replace_with_unknown_field_is_flagged(repo):
    repo.write(_replace_use("from dataclasses import replace", "replace(p, z=1)"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `z`" in hit.message and "replace" in hit.message


def test_wc201_replace_through_module_alias_is_flagged(repo):
    repo.write(_replace_use("import dataclasses as dc", "dc.replace(p, z=1)"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `z`" in hit.message


def test_wc201_replace_with_valid_field_is_silent(repo):
    repo.write(_replace_use("from dataclasses import replace", "replace(p, y=1)"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_replace_on_unknown_type_is_silent(repo):
    repo.write(_append("app/api.py", "from dataclasses import replace\n\n\ndef bump(p):\n    return replace(p, z=1)\n"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_replace_that_is_not_dataclasses_replace_is_silent(repo):
    other = "def replace(obj, **kw):\n    return obj\n"
    repo.write(_replace_use(other, "replace(p, z=1)"))
    assert not findings_for(repo.check(), "WC201")


def test_wc201_namedtuple_replace_with_unknown_field_is_flagged(repo):
    extra = "from typing import NamedTuple\n\n\nclass Pair(NamedTuple):\n    a: int\n    b: int\n"
    body = "def swap(p: Pair):\n    return p._replace(c=1)\n"
    repo.write(_append("app/api.py", f"{extra}\n\n{body}"))
    (hit,) = findings_for(repo.check(), "WC201")
    assert "no field `c`" in hit.message and "_replace" in hit.message


@pytest.mark.parametrize(
    "body",
    [
        "def f(p: Own):\n    return p._replace(b=2)\n",
        "def f(p: Point):\n    if isinstance(p, Point3):\n        return replace(p, z=2)\n    return p\n",
        "def f(p: Point):\n    def replace(o, **kw):\n        return o\n\n    return replace(p, z=2)\n",
        "def f(p: Point, replace):\n    return replace(p, xx=2)\n",
    ],
    ids=["own-method", "subclass-field", "local-function", "parameter"],
)
def test_wc201_correct_replace_calls_are_silent(repo, body):
    classes = (
        "from dataclasses import dataclass, replace\n\n\n"
        "@dataclass\nclass Point3(Point):\n    z: int = 0\n\n\n"
        "@dataclass\nclass Own:\n    a: int\n\n    def _replace(self, **kw):\n        return self\n\n\n"
    )
    repo.write(_append("app/api.py", classes + body))
    assert not findings_for(repo.check(), "WC201")


def test_wc203_deleted_module_still_started_by_config(repo):
    repo.write({
        "app/worker.py": "VALUE = 1\n",
        "Dockerfile": '# python -m app.worker\nFROM python\nCMD ["python", "-m", "app.worker"]\n',
    }).commit("worker")
    repo.delete("app/worker.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == "Dockerfile" and f.line == 3 and "app/worker.py" in f.message


def test_wc203_deleted_script_still_run_by_workflow(repo):
    repo.write({
        "scripts/release.py": "print(1)\n",
        ".github/workflows/release.yml": "jobs:\n  r:\n    steps:\n      - run: python scripts/release.py\n",
    }).commit("release")
    repo.delete("scripts/release.py")
    (f,) = findings_for(repo.check(), "WC203")
    assert f.path == ".github/workflows/release.yml" and f.line == 4
