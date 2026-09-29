"""Tests for E5: platform credential injection (I6 tightened).

E5 changes:
- spawn 时执行器在宿主机上对 flow 先刷新一次
- 写进 <tdir>/creds/mcp-tokens 的缓存只含 access_token 与过期时间
- 不含 refresh_token
- 脱敏三处覆盖 access_token
- 回收时删除 creds/（第二批已有）
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock

from talos.executor.credentials import copy_platform_tokens_stripped


class TestPlatformCredentialStripped:
    """E5: container-side token cache has no refresh_token."""

    def test_stripped_cache_no_refresh_token(self, tmp_path):
        """copy_platform_tokens_stripped writes a token file without refresh_token."""
        # Create a fake source mcp-tokens dir
        src = tmp_path / "mcp-tokens"
        src.mkdir()
        flow_token = {
            "access_token": "fake_access_token_12345",
            "refresh_token": "fake_refresh_token_67890",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "read write openid email",
        }
        (src / "flow.json").write_text(json.dumps(flow_token))
        
        # Also need .client.json and .meta.json for completeness
        (src / "flow.client.json").write_text(json.dumps({"client_id": "fake_client"}))
        (src / "flow.meta.json").write_text(json.dumps({"token_endpoint": "https://example.com/token"}))
        
        creds_dir = tmp_path / "creds"
        creds_dir.mkdir()
        
        # Call the stripped copy function
        copy_platform_tokens_stripped(creds_dir, src_dir=src)
        
        # Read the copied token file
        dst_token = creds_dir / "mcp-tokens" / "flow.json"
        assert dst_token.exists(), "flow.json should be copied to creds/mcp-tokens/"
        
        copied = json.loads(dst_token.read_text())
        assert "access_token" in copied, "access_token must be present"
        assert "refresh_token" not in copied, \
            "refresh_token must NOT be in container-side cache (I6 tightened)"
        assert "expires_in" in copied, "expires_in must be present"

    def test_stripped_cache_preserves_meta_and_client(self, tmp_path):
        """.client.json and .meta.json are copied through (no secrets in them)."""
        src = tmp_path / "mcp-tokens"
        src.mkdir()
        (src / "flow.json").write_text(json.dumps({
            "access_token": "at", "refresh_token": "rt", "expires_in": 3600
        }))
        (src / "flow.client.json").write_text(json.dumps({"client_id": "cid"}))
        (src / "flow.meta.json").write_text(json.dumps({"token_endpoint": "te"}))
        
        creds_dir = tmp_path / "creds"
        creds_dir.mkdir()
        
        copy_platform_tokens_stripped(creds_dir, src_dir=src)
        
        dst = creds_dir / "mcp-tokens"
        assert (dst / "flow.client.json").exists()
        assert (dst / "flow.meta.json").exists()

    def test_stripped_cache_no_refresh_token_multiple_files(self, tmp_path):
        """If multiple token files exist, all are stripped."""
        src = tmp_path / "mcp-tokens"
        src.mkdir()
        for name in ["flow.json", "other.json"]:
            (src / name).write_text(json.dumps({
                "access_token": "at",
                "refresh_token": "rt",
                "expires_in": 3600,
            }))
        
        creds_dir = tmp_path / "creds"
        creds_dir.mkdir()
        
        copy_platform_tokens_stripped(creds_dir, src_dir=src)
        
        for name in ["flow.json", "other.json"]:
            dst_file = creds_dir / "mcp-tokens" / name
            assert dst_file.exists()
            copied = json.loads(dst_file.read_text())
            assert "refresh_token" not in copied, \
                f"{name}: refresh_token must NOT be in container-side cache"
