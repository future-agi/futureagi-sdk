"""Entry point of the `futureagi-py` command. `futureagi` is the command of the npm package @future-agi/cli."""

from __future__ import annotations

import argparse
import sys
from typing import Optional, Sequence

if __package__ in (None, ""):
    import pathlib

    _pkg_root = str(pathlib.Path(__file__).resolve().parents[2])
    if _pkg_root not in sys.path:
        sys.path.insert(0, _pkg_root)
    import fi
    from fi._cli import evals as evals_cmd
    from fi._cli import experiments as experiments_cmd
    from fi._cli import sandbox as sandbox_cmd
else:
    import fi

    from . import evals as evals_cmd
    from . import experiments as experiments_cmd
    from . import sandbox as sandbox_cmd


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="futureagi-py",
        description=(
            "Future AGI platform command-line interface. Targets the Future AGI "
            "platform (FI_BASE_URL) using a personal API key (FI_API_KEY and "
            "FI_SECRET_KEY), distinct from Omega local or server runtime workflows."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {fi.__version__}")
    # Not "command": `sandbox exec` has an argument of that name, and Python 3.9.8 keeps only the outer value.
    subparsers = parser.add_subparsers(dest="command_group", metavar="COMMAND")
    sandbox_cmd.register(subparsers)
    evals_cmd.register(subparsers)
    experiments_cmd.register(subparsers)
    _show_help_without_an_action(parser)
    return parser


def _show_help_without_an_action(parser: argparse.ArgumentParser) -> None:
    """Give every command group, such as `futureagi-py sandbox`, its own help."""
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for group in action.choices.values():
            if group._subparsers is not None:
                group.set_defaults(handler=lambda _args, group=group: group.print_help() or 0)
                _show_help_without_an_action(group)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 0
    try:
        return int(handler(args))
    except Exception as exc:
        from fi.platform._errors import FutureAGIError
        if isinstance(exc, (FutureAGIError, ValueError)):
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        raise


if __name__ == "__main__":
    raise SystemExit(main())
