"""The entry point an MCPB host runs: agami-core's stdio MCP server, from the pinned package.

The bundle carries no server code of its own. Its generated pyproject.toml pins agami-core to the
release the bundle was built from, so this file only hands over to that package's command.
"""

import sys

from mcp_harness import main

sys.exit(main())
