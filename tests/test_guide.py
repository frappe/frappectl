import json

import httpx
import pytest

from frappectl import skill_index
from frappectl.commands import guide

pytestmark = pytest.mark.guide_network

DAY = skill_index.CACHE_TTL


def _skill(name, description=""):
    return {"name": name, "description": description}


def _wire_skill(name, description=""):
    app, _, folder = name.partition("/")
    return {
        "uri": f"skill://{app}/{folder}/SKILL.md",
        "frontmatter": {"description": description},
    }


def _skills_response(skills):
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"skills": skills, "resultType": "complete"},
        },
    )


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache" / "frappe" / "skills.json"


@pytest.fixture
def erp(fake_config, cache, httpx2_mock):
    """One profile whose site answers with one skill."""
    fake_config.add_profile("erp", "https://erp.example.com", "k", "s")
    return httpx2_mock.post("https://erp.example.com/api/v2/mcp").mock(
        return_value=_skills_response(
            [_wire_skill("frappe/print-formats", "Make a\n  print format.")]
        )
    )


ERP = {"erp": "https://erp.example.com"}


def test_render_skills_shows_a_shared_skill_once():
    text = guide.render_skills(
        skill_index.SiteSkills(
            skills={
                "erp": [
                    _skill("frappe/print-formats", "Make a print format."),
                    _skill("erpnext/stock", "Stock."),
                ],
                "chat": [
                    _skill("frappe/print-formats", "Other text."),
                    _skill("raven/raven", "Chat."),
                ],
                "old": [],
            },
            failed=["down"],
        )
    )
    assert text.splitlines() == [
        "    - erpnext/stock [erp]: Stock.",
        "    - frappe/print-formats: Make a print format.",
        "    - raven/raven [chat]: Chat.",
        "    No skills on: old.",
        "    Could not read skills from: down.",
    ]


def test_render_skills_without_skills():
    assert guide.render_skills(skill_index.SiteSkills()) == "    (none found)"


def test_fetch_skills_survives_a_failing_site(fake_config, cache, httpx2_mock):
    sites = {}
    for name in ("erp", "old", "down", "broken"):
        sites[name] = f"https://{name}.example.com"
        fake_config.add_profile(name, sites[name], "k", "s")
    fake_config._keyring().delete_password(fake_config.KEYRING_SERVICE, "broken")
    httpx2_mock.post("https://erp.example.com/api/v2/mcp").mock(
        return_value=_skills_response([_wire_skill("frappe/print-formats", "P.")])
    )
    httpx2_mock.post("https://old.example.com/api/v2/mcp").mock(
        return_value=httpx.Response(404)
    )
    httpx2_mock.post("https://down.example.com/api/v2/mcp").mock(
        side_effect=httpx.ConnectError("refused")
    )

    result = skill_index.fetch_skills(sites)

    assert result.skills == {"erp": [_skill("frappe/print-formats", "P.")], "old": []}
    assert result.failed == ["down", "broken"]
    assert set(json.loads(cache.read_text())["profiles"]) == {"erp", "old"}


def test_fresh_cache_does_not_read_the_site(erp):
    first = skill_index.fetch_skills(ERP, now=lambda: 1000.0)
    second = skill_index.fetch_skills(ERP, now=lambda: 1000.0 + DAY - 1)

    assert erp.call_count == 1
    assert (
        second.skills
        == first.skills
        == {"erp": [_skill("frappe/print-formats", "Make a print format.")]}
    )


def test_cache_is_read_again_after_a_day(erp):
    skill_index.fetch_skills(ERP, now=lambda: 1000.0)
    skill_index.fetch_skills(ERP, now=lambda: 1000.0 + DAY)

    assert erp.call_count == 2


def test_cache_is_read_again_when_the_site_changes(erp):
    skill_index.fetch_skills(ERP, now=lambda: 1000.0)
    erp_moved = {"erp": "https://erp.example.com/"}
    skill_index.fetch_skills(erp_moved, now=lambda: 1001.0)

    assert erp.call_count == 2


def test_old_cache_is_used_when_the_site_fails(erp):
    skill_index.fetch_skills(ERP, now=lambda: 1000.0)
    erp.mock(side_effect=httpx.ConnectError("refused"))

    result = skill_index.fetch_skills(ERP, now=lambda: 1000.0 + DAY)

    assert result.failed == []
    assert result.skills == {
        "erp": [_skill("frappe/print-formats", "Make a print format.")]
    }


def test_broken_cache_is_ignored(erp, cache):
    cache.parent.mkdir(parents=True)
    cache.write_text("{not json")

    result = skill_index.fetch_skills(ERP)

    assert erp.call_count == 1
    assert "erp" in result.skills
    assert json.loads(cache.read_text())["version"] == 1


def test_scoped_guide_reads_only_its_site(fake_config, monkeypatch):
    fake_config.add_profile("erp", "https://erp.example.com", "k", "s")
    fake_config.add_profile("chat", "https://chat.example.com", "k", "s")
    asked = []

    def fetch(sites):
        asked.extend(sites)
        return skill_index.SiteSkills(skills={"erp": [_skill("erpnext/stock", "S.")]})

    monkeypatch.setattr(guide, "fetch_skills", fetch)
    text = guide.render_guide("erp")

    assert asked == ["erp"]
    assert "    - erpnext/stock: S." in text
    assert "<<SKILLS>>" not in text


def test_refresh_is_announced_on_stderr_only(erp, capsys):
    skill_index.fetch_skills(ERP, now=lambda: 1000.0)
    assert capsys.readouterr() == ("", "Refreshing skills...\n")

    skill_index.fetch_skills(ERP, now=lambda: 1001.0)
    assert capsys.readouterr() == ("", "")
