"""Unit testing for get_defining_class in cmd2/utils.py module."""

import functools

import cmd2.utils as cu


class ParentClass:
    def func_with_overrides(self) -> None:
        pass

    def parent_only_func(self, param1, param2) -> None:
        pass


class ChildClass(ParentClass):
    def func_with_overrides(self) -> None:
        super().func_with_overrides()

    def child_function(self) -> None:
        pass

    def lambda1() -> int:
        return 1

    def lambda2() -> int:
        return 2

    @classmethod
    def class_method(cls) -> None:
        pass

    @staticmethod
    def static_meth() -> None:
        pass


def func_not_in_class() -> None:
    pass


def test_get_defining_class() -> None:
    parent_instance = ParentClass()
    child_instance = ChildClass()

    # validate unbound class functions
    assert cu.get_defining_class(ParentClass.func_with_overrides) is ParentClass
    assert cu.get_defining_class(ParentClass.parent_only_func) is ParentClass
    assert cu.get_defining_class(ChildClass.func_with_overrides) is ChildClass
    assert cu.get_defining_class(ChildClass.parent_only_func) is ParentClass
    assert cu.get_defining_class(ChildClass.child_function) is ChildClass
    assert cu.get_defining_class(ChildClass.class_method) is ChildClass
    assert cu.get_defining_class(ChildClass.static_meth) is ChildClass

    # validate bound class methods
    assert cu.get_defining_class(parent_instance.func_with_overrides) is ParentClass
    assert cu.get_defining_class(parent_instance.parent_only_func) is ParentClass
    assert cu.get_defining_class(child_instance.func_with_overrides) is ChildClass
    assert cu.get_defining_class(child_instance.parent_only_func) is ParentClass
    assert cu.get_defining_class(child_instance.child_function) is ChildClass
    assert cu.get_defining_class(child_instance.class_method) is ChildClass
    assert cu.get_defining_class(child_instance.static_meth) is ChildClass

    # bare functions resolve to nothing
    assert cu.get_defining_class(func_not_in_class) is None

    # lambdas and nested lambdas
    assert cu.get_defining_class(ChildClass.lambda1) is ChildClass
    assert cu.get_defining_class(ChildClass.lambda2) is ChildClass
    assert cu.get_defining_class(ChildClass().lambda1) is ChildClass
    assert cu.get_defining_class(ChildClass().lambda2) is ChildClass

    # partials
    partial_unbound = functools.partial(ParentClass.parent_only_func, 1)
    nested_partial_unbound = functools.partial(partial_unbound, 2)
    assert cu.get_defining_class(partial_unbound) is ParentClass
    assert cu.get_defining_class(nested_partial_unbound) is ParentClass

    partial_bound = functools.partial(parent_instance.parent_only_func, 1)
    nested_partial_bound = functools.partial(partial_bound, 2)
    assert cu.get_defining_class(partial_bound) is ParentClass
    assert cu.get_defining_class(nested_partial_bound) is ParentClass


module_level_lambda = lambda cmd: ["alpha", "beta"]  # noqa: E731


def test_get_defining_class_module_level_lambda() -> None:
    # A module-level lambda's __qualname__ is "<lambda>", which isn't an attribute of its module
    assert cu.get_defining_class(module_level_lambda) is None
    assert cu.get_defining_class(functools.partial(module_level_lambda)) is None


class Outer:
    class Inner(ParentClass):
        def method(self) -> None:
            pass

        @staticmethod
        def make_choices():
            return lambda app: app.get_all_commands()

        static_choices = staticmethod(make_choices())
        class_choices = classmethod(make_choices())
        partial_choices = functools.partial(make_choices())


def test_get_defining_class_nested_class() -> None:
    assert cu.get_defining_class(Outer.Inner.method) is Outer.Inner
    assert cu.get_defining_class(functools.partial(Outer.Inner.method)) is Outer.Inner
    assert cu.get_defining_class(Outer.Inner.parent_only_func) is ParentClass


def test_get_defining_class_factory_callback() -> None:
    assert cu.get_defining_class(Outer.Inner.make_choices()) is None
    assert cu.get_defining_class(Outer.Inner.static_choices) is Outer.Inner
    assert cu.get_defining_class(Outer.Inner.class_choices) is Outer.Inner
    assert cu.get_defining_class(Outer.Inner.partial_choices) is Outer.Inner
    assert cu.get_defining_class(Outer.Inner.partial_choices.func) is None
    assert cu.get_defining_class(functools.partial(Outer.Inner.partial_choices.func, "other")) is None


def test_get_defining_class_nested_class_in_unknown_module(monkeypatch) -> None:
    monkeypatch.setattr(Outer.Inner.method, "__module__", "missing_cmd2_test_module")
    assert cu.get_defining_class(Outer.Inner.method) is None


def test_factory_lookup_through_unhashable_diamond() -> None:
    class UnhashableMeta(type):
        __hash__ = None

    class Left(Outer.Inner):
        pass

    class Right(Outer.Inner):
        pass

    class Diamond(Left, Right, metaclass=UnhashableMeta):
        choices = Outer.Inner.make_choices()

    assert cu.get_defining_class(Diamond.choices) is Diamond
    assert cu.get_defining_class(Outer.Inner.make_choices()) is None


def test_factory_lookup_without_receiver_requires_unique_owner() -> None:
    choices = Outer.Inner.make_choices()

    class First(Outer.Inner):
        provider = choices

    class Second(Outer.Inner):
        provider = choices

    assert cu.get_defining_class(First.provider) is None
    assert cu.get_defining_class(Second.provider) is None


def test_installed_partial_has_its_own_owner() -> None:
    callback = Outer.Inner.make_choices()

    class Raw(Outer.Inner):
        choices = callback

    class Wrapped(Outer.Inner):
        choices = functools.partial(callback)

    assert cu.get_defining_class(Raw.choices) is Raw
    assert cu.get_defining_class(Wrapped.choices) is Wrapped
    assert cu.get_defining_class(functools.partial(Raw.choices)) is Raw


def test_get_defining_class_descriptor_fallback() -> None:
    assert cu.get_defining_class(str.join) is str
