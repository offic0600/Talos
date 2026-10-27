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
from talos.executor.redact import redact_env, redact_flow_token_in_bytes, redact_flow_prefix


def _get_host_tokens_dir() -> Path:
    """Return the host mcp-tokens directory path."""
    import os
    return Path(os.environ.get(
        "TALOS_MCP_TOKENS_DIR",
        os.path.expanduser("~/.hermes/mcp-tokens"),
    ))


def _get_all_flow_tokens(tdir: Path) -> list[str]:
    """Collect all Flow access_tokens to redact.

    Sources:
      1. Host's current token (may have been refreshed since dispatch)
      2. Per-task token (tdir/creds/mcp-tokens/flow.json — the one at dispatch)

    Returns a list of non-empty token strings. Deduplicated.
    """
    tokens: list[str] = []
    seen: set[str] = set()

    def _read_token(path: Path) -> None:
        if not path.exists():
            return
        try:
            import json
            data = json.loads(path.read_text(encoding="utf-8"))
            at = data.get("access_token", "")
            if at and len(at) >= 8 and at not in seen:
                tokens.append(at)
                seen.add(at)
        except Exception:
            pass

    # 1. Host token
    _read_token(_get_host_tokens_dir() / "flow.json")

    # 2. Per-task token (tdir/creds/mcp-tokens/flow.json — before reap)
    _read_token(tdir / "creds" / "mcp-tokens" / "flow.json")

    return tokens


def _redact_sqlite(src: Path, dest: Path, tokens: list[str]) -> None:
    """Copy a SQLite DB, redacting all known Flow tokens + prefix wildcard."""
    shutil.copy2(src, dest)
    if not tokens:
        # Even with no known tokens, apply prefix wildcard
        pass
    import sqlite3
    conn = sqlite3.connect(str(dest))
    try:
        conn.text_factory = str  # Use str to allow regex replacement
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cursor.fetchall()]
        for table in tables:
            cursor.execute(f"PRAGMA table_info('{table}')")
            cols = cursor.fetchall()
            text_cols = []
            for col in cols:
                col_type = str(col[2]).upper() if col[2] else ""
                col_name = col[1]
                if "TEXT" in col_type or "CHAR" in col_type or col_type == "":
                    text_cols.append(col_name)
            if not text_cols:
                continue
            # Skip tables without rowid (WITHOUT ROWID, FTS virtual tables, etc.)
            try:
                cursor.execute(f"SELECT rowid, {', '.join(text_cols)} FROM '{table}' LIMIT 1")
            except sqlite3.OperationalError as e:
                if "rowid" in str(e).lower():
                    # This table has no rowid (e.g. WITHOUT ROWID, FTS config) — skip it
                    continue
                raise
            cursor.execute(f"SELECT rowid, {', '.join(text_cols)} FROM '{table}'")
            rows = cursor.fetchall()
            for row in rows:
                rowid = row[0]
                updates = {}
                for i, col_name in enumerate(text_cols):
                    val = row[i + 1]
                    if val is None:
                        continue
                    if not isinstance(val, str):
                        continue
                    original = val
                    # 1. Replace each known token
                    for token in tokens:
                        if token in val:
                            val = val.replace(token, "***")
                    # 2. Apply prefix wildcard
                    val = redact_flow_prefix(val)
                    if val != original:
                        updates[col_name] = val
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


def _redact_file(src: Path, dest: Path, tokens: list[str]) -> None:
    """Copy a file to dest, redacting Flow tokens + prefix wildcard.

    For SQLite .db files, opens the DB and replaces tokens in text columns.
    For other files, does binary byte-replace for each token + prefix regex.
    """
    if src.suffix == ".db":
        _redact_sqlite(src, dest, tokens)
    else:
        raw = src.read_bytes()
        # Replace each known token
        for token in tokens:
            raw = redact_flow_token_in_bytes(raw, token)
        # Apply prefix wildcard on the text
        try:
            text = raw.decode("utf-8", errors="replace")
            text = redact_flow_prefix(text)
            raw = text.encode("utf-8")
        except Exception:
            pass
        dest.write_bytes(raw)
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

    # Get all tokens for redaction (host + per-task, read once)
    _flow_tokens = _get_all_flow_tokens(tdir)

    # 1. result.json
    if bundle.result_path and bundle.result_path.exists():
        _redact_file(bundle.result_path, adir / "result.json", _flow_tokens)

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
        _redact_file(state_db_src, adir / "state.db", _flow_tokens)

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
            _redact_file(tf, adir / dest_name, _flow_tokens)
        # Also copy as trace.jsonl for convenience
        jsonl_files = list(trace_src_dir.glob("*.jsonl"))
        if jsonl_files and not (adir / "trace.jsonl").exists():
            _redact_file(jsonl_files[0], adir / "trace.jsonl", _flow_tokens)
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
            _redact_file(trace_src, adir / "trace.jsonl", _flow_tokens)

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
        _redact_file(contract_src, adir / "contract.jsonl", _flow_tokens)

    # 7. Context.md (for audit)
    ctx_src = tdir / "context.md"
    if ctx_src.exists():
        _redact_file(ctx_src, adir / "context.md", _flow_tokens)

    log_event("archived", task_id=task_id, run_id=run_id,
              duration_ms=(time.time() - t0) * 1000,
              extra={"archive_dir": str(adir)})

    return adir
