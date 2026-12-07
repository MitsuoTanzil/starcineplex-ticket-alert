"""CLI entrypoint for Star Cineplex ticket alert monitor."""

import sys

from starcineplex_alert.monitor import main

if __name__ == "__main__":
    sys.exit(main())
