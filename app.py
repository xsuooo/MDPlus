"""Launch the MDPlus native Qt Widgets desktop editor."""

import sys
import traceback

from mdplus_native.app import main


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:
        if sys.stderr:
            traceback.print_exc(file=sys.stderr)
        raise SystemExit(1)
