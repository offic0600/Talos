"""Talos must import hermes-agent MCP modules via paths that exist in the live checkout.

Regression (2026-12-05): hermes-agent auto-updated overnight (01:39) and moved
``tools.mcp_oauth_manager`` → ``tools/mcp.oauth_manager`` / ``tools.mcp_oauth``
→ ``tools.mcp.oauth``. Talos's inline imports kept the old paths; the scheduler
could no longer build its Flow client (``No module named 'tools.mcp_oauth_manager'``)
and every Flow-dependent step degraded silently.

Two guards:
  1. Source consistency — talos/flow must not reference the dead old paths.
  2. Live contract — the module paths Talos uses must import against the real
     hermes-agent checkout (HERMES_AGENT_DIR), and the functions Talos calls
     must exist on them. Catches the next upstream move in CI, not in prod.
"""

import importlib
import os
import sys
from pathlib import Path

TALOS_ROOT = Path(__file__).resolve().parent.parent
FLOW_DIR = TALOS_ROOT / "talos" / "flow"

# (module path, attribute names Talos calls)
HERMES_CONTRACT = {
    "tools.mcp.oauth_manager": {"get_manager"},
    "tools.mcp.oauth": {"acquire_refresh_fence", "release_refresh_fence"},
}

DEAD_PATHS = ("tools.mcp_oauth_manager", "tools.mcp_oauth_provider")


def test_no_dead_hermes_import_paths():
    """Guard 1: talos/flow must import the post-refactor module paths only."""
    offenders = []
    for py in sorted(FLOW_DIR.glob("*.py")):
        text = py.read_text()
        for dead in DEAD_PATHS:
            if f"from {dead} import" in text or f"import {dead}" in text:
                offenders.append(f"{py.relative_to(TALOS_ROOT)} references {dead}")
    assert not offenders, (
        "talos/flow references hermes module paths removed by the 2026-12-05 "
        f"upstream refactor: {offenders}"
    )


def test_hermes_modules_import_live():
    """Guard 2: the module paths Talos uses resolve in the live hermes-agent."""
    agent_dir = os.environ.get("HERMES_AGENT_DIR") or os.path.expanduser(
        "~/.hermes/hermes-agent"
    )
    assert Path(agent_dir).is_dir(), f"hermes-agent checkout missing: {agent_dir}"
    if agent_dir not in sys.path:
        sys.path.insert(0, agent_dir)

    for module_path, attrs in HERMES_CONTRACT.items():
        mod = importlib.import_module(module_path)
        missing = [a for a in attrs if not hasattr(mod, a)]
        assert not missing, f"{module_path} is missing: {missing}"
