"""Allow `python -m ms_teams` execution."""

import sys

from .cli import main

if __name__ == "__main__":
    main(sys.argv[1:])
