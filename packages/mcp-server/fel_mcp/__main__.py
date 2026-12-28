"""Launch the read-only MCP server on stdin and stdout."""

import asyncio

from fel_mcp.runtime import stdio


def main() -> None:
    asyncio.run(stdio())


if __name__ == "__main__":
    main()
