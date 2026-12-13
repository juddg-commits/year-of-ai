"""python -m mcp_fleet: the same as the mcp-fleet command."""

import sys

from .server import main

sys.exit(main())
