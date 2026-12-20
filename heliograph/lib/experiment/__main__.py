import sys

if len(sys.argv) > 1 and sys.argv[1] == "ablate":
    from .ablate_cli import main

    sys.exit(main(sys.argv[2:]))

from .driver import main

sys.exit(main())
