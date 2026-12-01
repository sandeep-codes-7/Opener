"""Standalone FastMCP HTTP server entrypoint (compatibility wrapper for opener.tools.server)."""

from opener.tools.server import main, mcp

__all__ = ["mcp", "main"]

if __name__ == "__main__":
    main()
