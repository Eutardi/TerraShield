"""python -m terrashield_routing setup [--force]     create missing data (roads, sensitive sites, mock data)
python -m terrashield_routing serve [--port 8000]  web app (index.html) + routing API on localhost"""

import sys

USAGE = __doc__

if __name__ == "__main__":
    cmd = sys.argv[1:2]
    if cmd == ["setup"]:
        from .prepare import setup

        force = "--force" in sys.argv
        for key, status in setup(roads=force, sensitive=force, mock=force).items():
            print(f"{key}: {status}")
    elif cmd == ["serve"]:
        from .server import main

        main(sys.argv[2:])
    else:
        sys.exit("usage:\n  " + USAGE.replace("\n", "\n  "))
