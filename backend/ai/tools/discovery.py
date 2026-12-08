"""Combined tool registry and MCP interface: local eager, MCP lazy.

Importing this module is cheap by design: local tools are introspected
once and nothing here imports mcp_tools at module level — the MCP tier
loads inside the functions that actually need it. The MCP half of the
registry is spliced in place by refresh_mcp_tools(), awaited from the
app lifespan at boot and from the MCP CRUD routes after mutations.
"""

from ...schemas import McpServerInfo
from .local_tools import ToolDict, TOOL_SCHEMAS, execute_local_tool


ORCHESTRATOR_BLACKLIST = {
    "WebFetch",
}

# Local half present from import. refresh_mcp_tools() mutates BOTH lists
# in place so import-time bindings in consumers stay valid.
ALL_TOOL_SCHEMAS = list(TOOL_SCHEMAS)
ORCHESTRATOR_TOOL_SCHEMAS = [
    s for s in ALL_TOOL_SCHEMAS
    if s['function']['name'] not in ORCHESTRATOR_BLACKLIST
]


async def refresh_mcp_tools() -> list[dict]:
    """Re-discover MCP servers from the DB and splice their schemas in place.

    Only the MCP half is refreshed — local tool schemas never change at
    runtime. Call once at boot and after MCP CRUD mutations. Returns
    per-server diagnostics so the UI can report failures:
      [{"name": ..., "status": "ok", "tools": [...]} |
       {"name": ..., "status": "error", "error": "..."}]
    """
    from .mcp_tools import _discover_mcp_tools_with_status, _load_mcps

    mcps = _load_mcps()
    new_schemas, diagnostics = await _discover_mcp_tools_with_status(mcps)
    ALL_TOOL_SCHEMAS[:] = [*TOOL_SCHEMAS, *new_schemas]
    ORCHESTRATOR_TOOL_SCHEMAS[:] = [
        s for s in ALL_TOOL_SCHEMAS
        if s['function']['name'] not in ORCHESTRATOR_BLACKLIST
    ]
    return diagnostics


async def test_mcp_server(mcp: McpServerInfo) -> dict:
    """Open one server's session and report its tools, or a readable error.

    Pure probe: no schemas are spliced and no live registry entry is
    created, so testing a disabled server has no side effects.
    """
    from .mcp_tools import _fetch_mcp_tools, _format_exception

    try:
        tools = await _fetch_mcp_tools(mcp)
        return {"ok": True, "tools": sorted(t["function"]["name"] for t in tools)}
    except Exception as exc:  # noqa: BLE001 - any transport error goes to the UI
        return {"ok": False, "error": _format_exception(exc)}


# ── Dispatch ───────────────────────────────────────────────────────────

async def execute_tool_call(id: int, name: str, arguments: str) -> tuple:
    """Execute a tool by name with JSON arguments string. Returns (id, name, result).
    Supports inline (fast pure), async, sync-to-thread, and MCP tools.
    """
    func = ToolDict.get(name)
    try:
        if func:
            return await execute_local_tool(id, name, func, arguments)
        elif (parts := name.split("_", 2)) and parts[0] == "mcp":
            from .mcp_tools import execute_mcp_tool
            return await execute_mcp_tool(id, parts[1], parts[2], arguments)
        else:
            print(f"[TOOL] {name} NOT FOUND in ToolDict")
            return id, name, f'Error: Tool {name} not found'

    except Exception as e:
        print(f"[TOOL] {name} → ERROR: {e}")
        return id, name, f"Execution Error: {str(e)}"
