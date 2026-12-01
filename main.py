import os
import sys

if "--trace" in sys.argv[1:]:
    os.environ["TRASPASO_TRACE"] = "1"
    sys.argv.remove("--trace")

from migration_app import run


if __name__ == "__main__":
    run()
