"""Test R18 (v1.4 §5): get_issue results are per-tick, not cross-tick cached.

Only the identifier→internal_id mapping may persist across ticks.
get_issue full results must be re-fetched each tick so the scheduler sees
human edits (e.g. adding a repo link) without restarting.

Old code: _issue_cache persists across ticks → second tick returns stale data.
New code: _issue_cache cleared at tick start → second tick re-fetches.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


class TestR18IssueCachePerTick:
    """get_issue results must not persist across ticks."""

    def test_issue_cache_cleared_between_ticks(self):
        """After clearing per-tick cache, get_issue_full re-fetches from Flow."""
        from talos.scheduler.flow import SchedulerFlowClient

        client = SchedulerFlowClient()

        # Simulate first tick: get_issue returns url but no repo attachment
        first_result = MagicMock()
        first_result.is_error = False
        first_result.content = [MagicMock(text='{"id": "issue_1", "identifier": "XN3RJ-1", "url": "https://old.example.com", "attachments": []}')]

        # Simulate second tick: human added a repo link
        second_result = MagicMock()
        second_result.is_error = False
        second_result.content = [MagicMock(text='{"id": "issue_1", "identifier": "XN3RJ-1", "url": "https://new.example.com", "attachments": [{"title": "仓库", "url": "https://hgit.haier.net/S05190/repo", "contentType": "text/uri-list"}]}')]

        client._call_tool = AsyncMock(side_effect=[first_result, second_result])

        # Tick 1
        issue1 = asyncio.run(client.get_issue_full("XN3RJ-1"))
        assert issue1["url"] == "https://old.example.com"
        assert issue1["attachments"] == []

        # Clear per-tick cache (simulates tick boundary)
        client.clear_tick_cache()

        # Tick 2: should re-fetch, see new attachments
        issue2 = asyncio.run(client.get_issue_full("XN3RJ-1"))
        assert issue2["url"] == "https://new.example.com"
        assert len(issue2["attachments"]) == 1
        assert issue2["attachments"][0]["url"] == "https://hgit.haier.net/S05190/repo"

        # _call_tool should have been called twice (not cached)
        assert client._call_tool.call_count == 2

    def test_id_cache_persists_across_ticks(self):
        """identifier→internal_id mapping must persist across ticks (design §5)."""
        from talos.scheduler.flow import SchedulerFlowClient

        client = SchedulerFlowClient()

        result = MagicMock()
        result.is_error = False
        result.content = [MagicMock(text='{"id": "issue_1", "identifier": "XN3RJ-1", "url": "https://example.com"}')]

        client._call_tool = AsyncMock(return_value=result)

        # First tick: resolves via get_issue
        asyncio.run(client.get_issue_full("XN3RJ-1"))
        assert "XN3RJ-1" in client._id_cache

        # Clear per-tick cache
        client.clear_tick_cache()

        # id_cache should still be there
        assert "XN3RJ-1" in client._id_cache

    def test_get_issue_full_not_cached_across_ticks(self):
        """Old code: _issue_cache persists → second tick returns stale data (RED)."""
        from talos.scheduler.flow import SchedulerFlowClient

        client = SchedulerFlowClient()

        first_result = MagicMock()
        first_result.is_error = False
        first_result.content = [MagicMock(text='{"id": "issue_1", "url": "https://old.example.com"}')]

        second_result = MagicMock()
        second_result.is_error = False
        second_result.content = [MagicMock(text='{"id": "issue_1", "url": "https://new.example.com"}')]

        client._call_tool = AsyncMock(side_effect=[first_result, second_result])

        # Tick 1
        issue1 = asyncio.run(client.get_issue_full("XN3RJ-1"))
        assert issue1["url"] == "https://old.example.com"

        # Tick boundary
        client.clear_tick_cache()

        # Tick 2: must see new url
        issue2 = asyncio.run(client.get_issue_full("XN3RJ-1"))
        assert issue2["url"] == "https://new.example.com", \
            f"Second tick should see updated url, got: {issue2.get('url')}"
