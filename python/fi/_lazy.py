"""Load the public names of a package on first use."""

import importlib
import sys
from typing import Any, Callable, Dict, List, Sequence, Tuple


def lazy_names(
    package: str, exports: Dict[str, Sequence[str]]
) -> Tuple[Callable[[str], Any], Callable[[], List[str]]]:
    """Return `__getattr__` and `__dir__` for the `__init__.py` of `package`.

    `exports` maps the full name of a module to the names that `package` takes from it. The
    modules of `package` itself are names too.

    The package must not import its own modules. Python holds the import lock of a package until
    its `__init__.py` ends, and another thread that imports one of these modules by its full name
    meanwhile can get `_DeadlockError`.
    """
    modules = {
        module.rpartition(".")[2]: module for module in exports if module.startswith(f"{package}.")
    }
    sources = {name: module for module, names in exports.items() for name in names}

    def __getattr__(name: str) -> Any:
        if name in modules:
            return importlib.import_module(modules[name])
        if name in sources:
            return getattr(importlib.import_module(sources[name]), name)
        raise AttributeError(f"module {package!r} has no attribute {name!r}")

    def __dir__() -> List[str]:
        helpers = {"TYPE_CHECKING", "lazy_names"}
        return sorted({*vars(sys.modules[package]), *modules, *sources} - helpers)

    return __getattr__, __dir__


def _imports_for_compilers() -> None:
    """Never called: names the modules of all `lazy_names` calls for tools like Nuitka.

    Such a tool puts only the modules of import statements into the program that it builds. It
    skips `TYPE_CHECKING` blocks and does not see the names given to `import_module`.
    """
    import fi.annotations.annotation
    import fi.annotations.types
    import fi.api.auth
    import fi.api.types
    import fi.datasets.dataset
    import fi.datasets.types
    import fi.kb.client
    import fi.kb.types
    import fi.prompt._tracing
    import fi.prompt.cache
    import fi.prompt.client
    import fi.prompt.label_management
    import fi.prompt.types
    import fi.queues.client
    import fi.queues.types  # noqa: F401
