from typing import Any, Callable, Generic, TypeVar

T = TypeVar("T")


class default_property(Generic[T]):
    """A property that gives way to a value of the same name on the instance.

    A subclass outside this package can have used the name before the package did.
    """

    def __init__(self, getter: Callable[[Any], T]) -> None:
        self._getter = getter
        self.__doc__ = getter.__doc__

    # Without __set__, Python looks at the instance first.
    def __get__(self, instance: Any, owner: Any = None) -> T:
        return self if instance is None else self._getter(instance)  # type: ignore[return-value]
