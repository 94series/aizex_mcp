"""Stdio entry point for MCP server - used by Roo/Claude Desktop."""
import asyncio
from src.mcp_server.server import mcp

if __name__ == "__main__":
    mcp.run(transport="stdio")