"""python -m terrashield_routing setup [--force]"""

import sys

from .prepare import setup

if __name__ == "__main__":
    if sys.argv[1:2] != ["setup"]:
        sys.exit("usage: python -m terrashield_routing setup [--force]")
    force = "--force" in sys.argv
    for key, status in setup(roads=force, sensitive=force, mock=force).items():
        print(f"{key}: {status}")
