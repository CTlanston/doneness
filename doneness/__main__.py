"""Entry point for ``python -m doneness``."""

import sys

from doneness.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
