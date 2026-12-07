import base64
import json

import httpx
import pytest
from typer.testing import CliRunner

from frappectl.cli import app

BASE = "http://localhost"
MCP_URL = f"{BASE}/api/v2/mcp"
SKILL_MD = "skill://frappe/print-formats/SKILL.md"
runner = CliRunner()

SKILL = {
    "uri": SKILL_MD,
    "frontmatter": {"name": "print-formats", "description": "Create a print format."},
    "resources": [
        {"uri": SKILL_MD, "digest": "sha256:a", "size": 40},
        {
            "uri": "skill://frappe/print-formats/references/jinja%20tags.md",
            "digest": "sha256:b",
            "size": 10,
        },
    ],
}
SKILL_TEXT = "---\nname: print-formats\n---\n# Print formats\n"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("FRAPPE_SITE", BASE)
    monkeypatch.setenv("FRAPPE_API_KEY", "k")
    monkeypatch.setenv("FRAPPE_API_SECRET", "s")


def _force_human_output(monkeypatch):
    """CliRunner never presents a TTY, so swap in a Ctx that reports one."""
    from frappectl import cli as cli_mod
    from frappectl.output import Ctx

    def make_ctx(**kwargs):
        kwargs["json_mode"] = False
        c = Ctx(**kwargs)
        c.json = False
        c.is_tty = True
        return c

    monkeypatch.setattr(cli_mod, "Ctx", make_ctx)


def _result(result):
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "result": {**result, "resultType": "complete"},
        },
    )


def _error(message, status=400):
    return httpx.Response(
        status,
        json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": message}},
    )


def _sent(route, index=-1):
    request = route.calls[index].request
    return request.headers, json.loads(request.content)


def test_skill_list_follows_cursors_and_sends_mcp_headers(httpx2_mock, env):
    second = {
        **SKILL,
        "uri": "skill://hrms/leave/SKILL.md",
        "frontmatter": {"description": "Leave."},
    }
    route = httpx2_mock.post(MCP_URL).mock(
        side_effect=[
            _result({"skills": [SKILL], "nextCursor": "c1"}),
            _result({"skills": [second]}),
        ]
    )
    result = runner.invoke(app, ["--json", "skill", "list"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"name": "frappe/print-formats", "description": "Create a print format."},
        {"name": "hrms/leave", "description": "Leave."},
    ]

    headers, body = _sent(route, 0)
    assert headers["MCP-Protocol-Version"] == "2026-07-28"
    assert headers["Mcp-Method"] == "skills/list"
    assert body["method"] == "skills/list"
    assert body["params"]["_meta"] == {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    assert "cursor" not in body["params"]
    assert _sent(route, 1)[1]["params"]["cursor"] == "c1"


def test_skill_list_renders_a_table_on_tty(httpx2_mock, env, monkeypatch):
    _force_human_output(monkeypatch)
    httpx2_mock.post(MCP_URL).mock(return_value=_result({"skills": [SKILL]}))
    result = runner.invoke(app, ["skill", "list"])
    assert result.exit_code == 0, result.output
    assert "frappe/print-formats" in result.stdout
    assert "Create a print format." in result.stdout


@pytest.mark.parametrize(
    "response",
    [
        _error("Unknown MCP method: skills/list", 404),
        httpx.Response(404, json={"errors": [{"message": "Not found"}]}),
    ],
)
def test_skill_list_without_the_extension_says_so(httpx2_mock, env, response):
    httpx2_mock.post(MCP_URL).mock(return_value=response)
    result = runner.invoke(app, ["skill", "list"])
    assert result.exit_code == 1
    assert "Skills are not available on this site." in result.stderr


def test_skill_list_is_allowed_for_read_only_profile(httpx2_mock, env, monkeypatch):
    monkeypatch.setenv("FRAPPE_READ_ONLY", "1")
    httpx2_mock.post(MCP_URL).mock(return_value=_result({"skills": [SKILL]}))
    result = runner.invoke(app, ["--json", "skill", "list"])
    assert result.exit_code == 0, result.output


def test_skill_show_prints_skill_md(httpx2_mock, env, monkeypatch):
    _force_human_output(monkeypatch)
    route = httpx2_mock.post(MCP_URL).mock(
        return_value=_result(
            {
                "contents": [
                    {"uri": SKILL_MD, "mimeType": "text/markdown", "text": SKILL_TEXT}
                ]
            }
        )
    )
    result = runner.invoke(app, ["skill", "show", "frappe/print-formats"])
    assert result.exit_code == 0, result.output
    assert result.stdout == SKILL_TEXT

    headers, body = _sent(route)
    assert headers["Mcp-Method"] == "resources/read"
    assert headers["Mcp-Name"] == SKILL_MD
    assert body["params"]["uri"] == SKILL_MD


def test_skill_show_reads_a_file_with_an_encoded_uri(httpx2_mock, env, monkeypatch):
    _force_human_output(monkeypatch)
    uri = "skill://frappe/print-formats/references/jinja%20tags.md"
    route = httpx2_mock.post(MCP_URL).mock(
        return_value=_result({"contents": [{"uri": uri, "text": "Use Jinja."}]})
    )
    result = runner.invoke(
        app,
        ["skill", "show", "frappe/print-formats", "--file", "references/jinja tags.md"],
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == "Use Jinja.\n"
    headers, body = _sent(route)
    assert headers["Mcp-Name"] == uri
    assert body["params"]["uri"] == uri


def test_skill_show_writes_a_binary_file_unchanged(httpx2_mock, env, monkeypatch):
    _force_human_output(monkeypatch)
    blob = b"\x89PNG\x00\xff"
    httpx2_mock.post(MCP_URL).mock(
        return_value=_result(
            {"contents": [{"uri": "x", "blob": base64.b64encode(blob).decode()}]}
        )
    )
    result = runner.invoke(
        app, ["skill", "show", "frappe/print-formats", "--file", "assets/logo.png"]
    )
    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == blob


def test_skill_show_reports_the_server_error(httpx2_mock, env):
    httpx2_mock.post(MCP_URL).mock(return_value=_error("Unknown skill resource"))
    result = runner.invoke(
        app, ["skill", "show", "frappe/print-formats", "--file", "missing.md"]
    )
    assert result.exit_code == 1
    assert "Unknown skill resource" in result.stderr


def test_skill_show_rejects_a_name_without_an_app(httpx2_mock, env):
    result = runner.invoke(app, ["skill", "show", "print-formats"])
    assert result.exit_code == 2
    assert "<app>/<skill>" in result.stderr


def test_skill_files_lists_paths_inside_the_skill(httpx2_mock, env):
    route = httpx2_mock.post(MCP_URL).mock(return_value=_result({"skill": SKILL}))
    result = runner.invoke(app, ["--json", "skill", "files", "frappe/print-formats"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"path": "SKILL.md", "size": 40},
        {"path": "references/jinja tags.md", "size": 10},
    ]
    headers, body = _sent(route)
    assert headers["Mcp-Method"] == "skills/get"
    assert body["params"]["uri"] == SKILL_MD
