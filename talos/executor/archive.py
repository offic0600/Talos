"""Archive: persist run artifacts for audit and trace forwarding (§8, §2 step 12).

Archive layout: ``~/.hermes/talos/archived/<task_id>/<run_id>/``

Contents:
  - ``trace.jsonl`` — API request trace from the container
  - ``contract.jsonl`` — contract check trace
  - ``state.db`` — evidence ledger from the container
  - ``result.json`` — the worker's result file
  - ``inspect.json`` — docker inspect output
  - ``verdict.json`` — the adjudicator's verdict

Trace forwarding to ES happens via the forwarder (§10); this module only
copies files to the archive directory.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any, Optional

from talos.executor.adjudicate import Verdict
from talos.executor.collect import CollectedBundle
from talos.executor.constants import archive_dir, log_event, task_dir
from talos.executor.redact import redact_env, redact_flow_token_in_bytes


def _get_flow_access_token() -> str:
    """Read the Flow access_token from the host mcp-tokens directory.

    Returns empty string if the token file is missing or unreadable.
    The token is used for archive-time redaction only — never logged.
    """
    import os
    token_path = os.environ.get(
        "TALOS_MCP_TOKENS_DIR",
        os.path.expanduser("~/.hermes/mcp-tokens"),
    )
    flow_file = Path(token_path) / "flow.json"
    if not flow_file.exists():
        return ""
    try:
        import json
        data = json.loads(flow_file.read_text(encoding="utf-8"))
        return data.get("access_token", "")
    except Exception:
        return ""


def _redact_sqlite(src: Path, dest: Path, token: str) -> None:
    """Copy a SQLite DB, redacting the Flow access_token in all text columns."""
    if not token:
        shutil.copy2(src, dest)
        return
    import sqlite3
    # Copy first, then modify in-place
    shutil.copy2(src, dest)
    conn = sqlite3.connect(str(dest))
    try:
        conn.text_factory = bytes  # Handle non-UTF-8 gracefully
        cursor = conn.cursor()
        # Find all tables
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cursor.fetchall()]
        for table in tables:
            if isinstance(table, bytes):
                table = table.decode("utf-8", errors="replace")
            cursor.execute(f"PRAGMA table_info('{table}')")
            cols = cursor.fetchall()
            text_cols = []
            for col in cols:
                # col: (cid, name, type, notnull, dflt_value, pk)
                col_type = str(col[2]).upper() if col[2] else ""
                col_name = col[1]
                if isinstance(col_name, bytes):
                    col_name = col_name.decode("utf-8", errors="replace")
                # Redact TEXT columns and any column (some DBs don't declare types)
                if "TEXT" in col_type or "CHAR" in col_type or col_type == "":
                    text_cols.append(col_name)
            if not text_cols:
                continue
            # Read all rows
            cursor.execute(f"SELECT rowid, {', '.join(text_cols)} FROM '{table}'")
            rows = cursor.fetchall()
            for row in rows:
                rowid = row[0]
                updates = {}
                for i, col_name in enumerate(text_cols):
                    val = row[i + 1]
                    if val is None:
                        continue
                    if isinstance(val, bytes):
                        decoded = val.decode("utf-8", errors="replace")
                        if token in decoded:
                            updates[col_name] = decoded.replace(token, "***")
                    elif isinstance(val, str):
                        if token in val:
                            updates[col_name] = val.replace(token, "***")
                if updates:
                    set_clause = ", ".join(f'"{k}" = ?' for k in updates)
                    values = list(updates.values()) + [rowid]
                    cursor.execute(
                        f'UPDATE "{table}" SET {set_clause} WHERE rowid = ?',
                        values,
                    )
        conn.commit()
    finally:
        conn.close()


def _redact_file(src: Path, dest: Path, token: str) -> None:
    """Copy a file to dest, redacting the Flow access_token if present.

    For SQLite .db files, opens the DB and replaces tokens in text columns
    (binary byte-replacement would corrupt SQLite page structure).
    For other files, does a binary byte-replace.
    """
    if not token:
        shutil.copy2(src, dest)
        return
    if src.suffix == ".db":
        _redact_sqlite(src, dest, token)
    else:
        raw = src.read_bytes()
        redacted = redact_flow_token_in_bytes(raw, token)
        dest.write_bytes(redacted)
        shutil.copystat(src, dest)


def archive(
    task_id: str,
    run_id: int,
    bundle: CollectedBundle,
    verdict: Optional[Verdict] = None,
) -> Path:
    """Archive all run artifacts to ``archived/<task_id>/<run_id>/`` (§8).

    Returns the archive directory path.
    """
    t0 = time.time()
    adir = archive_dir(task_id, run_id)
    adir.mkdir(parents=True, exist_ok=True)

    tdir = task_dir(task_id, run_id)

    # Get token for redaction (read once, used for all files)
    _flow_token = _get_flow_access_token()

    # 1. result.json
    if bundle.result_path and bundle.result_path.exists():
        _redact_file(bundle.result_path, adir / "result.json", _flow_token)

    # 2. state.db — from tdir (collected from container HERMES_HOME)
    state_db_src = None
    # Primary: tdir/state.db (copied by collect from container HERMES_HOME)
    candidate = tdir / "state.db"
    if candidate.exists():
        state_db_src = candidate
    if not state_db_src:
        # Fallback: workspace or out dir
        if bundle.workspace_path:
            candidate = bundle.workspace_path / "state.db"
            if candidate.exists():
                state_db_src = candidate
    if not state_db_src:
        candidate = tdir / "out" / "state.db"
        if candidate.exists():
            state_db_src = candidate
    if state_db_src:
        _redact_file(state_db_src, adir / "state.db", _flow_token)

    # 3. inspect.json — redact sensitive env vars before writing (v2.1 §9 I6)
    if bundle.inspect:
        (adir / "inspect.json").write_text(
            json.dumps(redact_env(bundle.inspect), indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )

    # 4. verdict.json
    if verdict:
        (adir / "verdict.json").write_text(
            json.dumps(verdict.as_dict(), indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )

    # 5. Trace files — from tdir/trace/ (collected from container HERMES_HOME/trace/)
    trace_src_dir = tdir / "trace"
    if trace_src_dir.exists() and trace_src_dir.is_dir():
        # Copy all .jsonl files from trace dir
        for tf in trace_src_dir.glob("*.jsonl"):
            # Rename to <task_id>.<run_id>.jsonl for uniqueness
            dest_name = f"{task_id}.{run_id}.{tf.name}"
            _redact_file(tf, adir / dest_name, _flow_token)
        # Also copy as trace.jsonl for convenience
        jsonl_files = list(trace_src_dir.glob("*.jsonl"))
        if jsonl_files and not (adir / "trace.jsonl").exists():
            _redact_file(jsonl_files[0], adir / "trace.jsonl", _flow_token)
    else:
        # Fallback: look in workspace and out
        trace_src = None
        if bundle.workspace_path:
            candidate = bundle.workspace_path / "trace.jsonl"
            if candidate.exists():
                trace_src = candidate
        if not trace_src:
            candidate = tdir / "out" / "trace.jsonl"
            if candidate.exists():
                trace_src = candidate
        if trace_src:
            _redact_file(trace_src, adir / "trace.jsonl", _flow_token)

    # 6. Contract trace
    contract_src = None
    if bundle.workspace_path:
        candidate = bundle.workspace_path / "contract.jsonl"
        if candidate.exists():
            contract_src = candidate
    if not contract_src:
        candidate = tdir / "out" / "contract.jsonl"
        if candidate.exists():
            contract_src = candidate
    if contract_src:
        _redact_file(contract_src, adir / "contract.jsonl", _flow_token)

    # 7. Context.md (for audit)
    ctx_src = tdir / "context.md"
    if ctx_src.exists():
        _redact_file(ctx_src, adir / "context.md", _flow_token)

    log_event("archived", task_id=task_id, run_id=run_id,
              duration_ms=(time.time() - t0) * 1000,
              extra={"archive_dir": str(adir)})

    return adir
