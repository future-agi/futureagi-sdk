"""Module entry point for `python -m fi._cli`."""

import sys

from .main import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
