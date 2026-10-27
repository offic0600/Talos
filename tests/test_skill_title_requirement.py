"""Test that talos-doc-demo SKILL.md requires title == declared filename."""
import re
from pathlib import Path


REPO_SKILL = Path(__file__).resolve().parents[1] / "skills" / "talos-doc-demo" / "SKILL.md"
HOME_SKILL = Path.home() / ".hermes" / "skills" / "talos-doc-demo" / "SKILL.md"


def _extract_upload_section(text: str) -> str:
    """Return the lines about create_attachment usage."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if "create_attachment" in line.lower() and "use" in line.lower():
            start = i
            break
    if start is None:
        return ""
    end = start
    for j in range(start + 1, min(start + 30, len(lines))):
        if lines[j].strip().startswith("4.") or lines[j].strip().startswith("## "):
            break
        end = j
    return "\n".join(lines[start : end + 1])


class TestSkillTitleRequirement:
    """SKILL.md must tell the worker to set title == declared filename."""

    def test_repo_skill_has_title_requirement(self):
        """Repo SKILL.md must mention title must equal the filename."""
        text = REPO_SKILL.read_text()
        upload = _extract_upload_section(text)
        assert "title" in upload.lower(), (
            "create_attachment section must mention the 'title' parameter"
        )
        # Must say title equals filename (e.g. spec.md)
        assert re.search(r"title.*=.*filename|title.*equal.*filename|title.*必须是.*文件名", text, re.IGNORECASE), (
            "SKILL.md must state that title must equal the declared filename"
        )

    def test_home_skill_matches_repo(self):
        """~/.hermes/skills copy must match repo copy."""
        if not HOME_SKILL.is_file():
            import pytest
            pytest.skip("home skill not installed (expected on CI)")
        assert REPO_SKILL.read_text() == HOME_SKILL.read_text()
