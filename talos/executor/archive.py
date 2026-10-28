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


class RedactError(Exception):
    """Raised when state.db redaction fails (token found after VACUUM)."""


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
    """Copy a SQLite DB, redacting all known Flow tokens + prefix wildcard.

    Redaction order (each step must succeed before the next):
      1. Copy src → dest
      2. Drop ALL triggers (FTS and non-FTS alike — triggers are derived
         logic, not source data; keeping them risks firing on UPDATE below)
      3. Drop ALL views (views are derived, not source data)
      4. Drop FTS virtual tables + their shadow tables (_data, _idx,
         _docsize, _config, _content, etc.) — they are derived data.
         Any shadow table that can't be dropped individually is skipped.
      5. For each remaining regular table, do column-level REPLACE on TEXT cols.
      6. VACUUM to clear free pages (old values from UPDATEs/DELETEs).
      7. Byte-level grep for flow_oauth_ — if any hit, raise RedactError.
    """
    import sqlite3

    shutil.copy2(src, dest)
    conn = sqlite3.connect(str(dest))
    try:
        conn.text_factory = str
        cursor = conn.cursor()

        # Step 2: Drop ALL triggers
        cursor.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        all_triggers = [r[0] for r in cursor.fetchall()]
        for trig_name in all_triggers:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{trig_name}"')

        # Step 3: Drop ALL views
        cursor.execute("SELECT name FROM sqlite_master WHERE type='view'")
        all_views = [r[0] for r in cursor.fetchall()]
        for view_name in all_views:
            cursor.execute(f'DROP VIEW IF EXISTS "{view_name}"')

        # Step 4: Drop FTS virtual tables + their shadow tables
        # FTS virtual tables have names containing _fts; their shadow tables
        # are named <base>_data, <base>_idx, <base>_docsize, <base>_config, etc.
        cursor.execute("SELECT name, type FROM sqlite_master WHERE type='table'")
        all_tables = cursor.fetchall()
        fts_tables_to_drop = []
        fts_base_names = [name for name, _ in all_tables if "_fts" in name.lower()]
        for table_name, _ in all_tables:
            if "_fts" in table_name.lower():
                fts_tables_to_drop.append(table_name)
            elif any(table_name.lower().startswith(ft.lower() + "_")
                     for ft in fts_base_names):
                fts_tables_to_drop.append(table_name)
        for table_name in fts_tables_to_drop:
            try:
                cursor.execute(f'DROP TABLE IF EXISTS "{table_name}"')
            except sqlite3.OperationalError:
                # Some FTS shadow tables can't be dropped individually; skip
                pass

        # Step 5: Column-level replacement on remaining regular tables
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        remaining_tables = [r[0] for r in cursor.fetchall()]
        for table in remaining_tables:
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
            # Use a safe UPDATE with REPLACE for each text column
            for col_name in text_cols:
                for token in tokens:
                    cursor.execute(
                        f'UPDATE "{table}" SET "{col_name}" = REPLACE("{col_name}", ?, ?)'
                        f' WHERE "{col_name}" LIKE ?',
                        (token, "***", f"%{token}%"),
                    )
                # Apply prefix wildcard via Python-side scan + UPDATE
                cursor.execute(f'SELECT rowid, "{col_name}" FROM "{table}"')
                rows = cursor.fetchall()
                for row in rows:
                    rowid = row[0]
                    val = row[1]
                    if val is None or not isinstance(val, str):
                        continue
                    new_val = redact_flow_prefix(val)
                    if new_val != val:
                        cursor.execute(
                            f'UPDATE "{table}" SET "{col_name}" = ? WHERE rowid = ?',
                            (new_val, rowid),
                        )

        # Step 6: VACUUM to clear free pages
        conn.commit()
        cursor.execute("VACUUM")
        conn.commit()
    finally:
        conn.close()

    # Step 7: Byte-level grep for flow_oauth_
    raw = dest.read_bytes()
    if b"flow_oauth_" in raw:
        raise RedactError(
            f"state.db redaction failed: flow_oauth_ found in {dest} after VACUUM"
        )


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
        try:
            _redact_file(state_db_src, adir / "state.db", _flow_tokens)
        except Exception as e:
            # Any redaction failure (RedactError, OperationalError, etc.):
            # don't archive this state.db, log error, add defect
            log_event("error", task_id=task_id, run_id=run_id, msg=f"state.db redaction failed: {e}")
            # Remove the partially-written file (only the archive copy)
            redacted_path = adir / "state.db"
            if redacted_path.exists():
                redacted_path.unlink()
            # Add defect to verdict
            if verdict:
                verdict.defects.append("[裁决器] 归档脱敏失败，state.db 未归档")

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
