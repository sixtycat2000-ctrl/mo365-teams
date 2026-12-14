"""Allow `python -m mo365_teams` execution."""

import sys

from .cli import main

if __name__ == "__main__":
    main(sys.argv[1:])
