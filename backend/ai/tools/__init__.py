"""Tool surface for the AI agent: local registry eager, MCP lazy.

Two tiers, mirroring the stt provider discipline:
- LOCAL tools: modules registered explicitly in local_tools
  (LOCAL_TOOL_MODULES) and introspected once at import — ToolDict and the
  local schemas exist from the moment this package loads.
- MCP tools: user-configured servers discovered over the network. All
  MCP access flows through .discovery (refresh, probe, dispatch), which
  imports the MCP tier inside those functions — so importing this
  package never opens an MCP session or runs a tool query.

Dispatch capabilities per tool type live next to their tiers:
inline pure calls, async calls, sync-to-thread, and remote MCP calls.

.discovery is internal state kept as a separate module so the pytest
bootstrap can stub it in sys.modules (see tests/conftest.py); consumers
import everything from THIS package.
"""

from .discovery import (
    ALL_TOOL_SCHEMAS,
    ORCHESTRATOR_TOOL_SCHEMAS,
    execute_tool_call,
    refresh_mcp_tools,
    test_mcp_server,
)

__all__ = [
    "ALL_TOOL_SCHEMAS",
    "ORCHESTRATOR_TOOL_SCHEMAS",
    "execute_tool_call",
    "refresh_mcp_tools",
    "test_mcp_server",
]
