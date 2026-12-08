"""Pytest bootstrap: stub the tools registry before any test imports it.

The real registry pulls the DB/model chain at import (backend.models runs
create_all on import) and its refresh reaches Postgres and MCP servers.
Tests import voice.agent and the routers transitively, so a pre-seeded
stub keeps collection hermetic: schemas are empty lists and dispatch
raises instead of touching real infrastructure.
"""

import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _discovery_unavailable(*_args, **_kwargs):
    raise RuntimeError("MCP discovery is stubbed out in tests")


def _seed_discovery_stub() -> None:
    if "backend.ai.tools.discovery" in sys.modules:
        return
    stub = types.ModuleType("backend.ai.tools.discovery")
    stub.ALL_TOOL_SCHEMAS = []
    stub.ORCHESTRATOR_TOOL_SCHEMAS = []
    stub.execute_tool_call = _discovery_unavailable
    stub.refresh_mcp_tools = _discovery_unavailable
    stub.test_mcp_server = _discovery_unavailable
    sys.modules["backend.ai.tools.discovery"] = stub


_seed_discovery_stub()
