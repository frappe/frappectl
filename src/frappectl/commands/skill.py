"""``frappectl skill`` — list and read the skills that the site's apps ship.

Backed by the MCP Skills extension on Frappe's ``/api/v2/mcp`` endpoint. A skill
gives instructions for one kind of task. Its folder can also have extra files,
such as references, which ``show --file`` reads.
"""

from __future__ import annotations

import base64
import sys
from typing import Optional
from urllib.parse import unquote

import typer

from ..errors import FrappeError, UsageError
from ..output import emit_list, fail, get_ctx, print_json
from ..resources import skill_name, skill_uri
from ..session import get_client

app = typer.Typer(no_args_is_help=True, help="List and read skills.")

_NOT_AVAILABLE = "Skills are not available on this site."


def _server_fail(e: FrappeError) -> typer.Exit:
    if isinstance(e, UsageError):
        return fail(e.message, 2)
    # A site without the Skills extension answers 404 to its methods.
    if e.status_code == 404:
        return fail(_NOT_AVAILABLE)
    return fail(e.message)


@app.command("list")
def list_skills(ctx: typer.Context) -> None:
    """List the skills, with a description of when each applies."""
    c = get_ctx(ctx)
    client = get_client(c)
    try:
        skills = client.skill_list()
    except FrappeError as e:
        raise _server_fail(e)

    rows = [
        {
            "name": skill_name(skill["uri"]),
            "description": (skill.get("frontmatter") or {}).get("description", ""),
        }
        for skill in skills
    ]
    emit_list(c, rows, ["name", "description"], title="Skills")


@app.command("show")
def show_skill(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Skill name, e.g. 'frappe/print-formats'."),
    file: Optional[str] = typer.Option(
        None,
        "--file",
        help="Read a file of the skill, e.g. references/forms.md. 'skill files' lists them.",
    ),
) -> None:
    """Print a skill's SKILL.md, or one of its files with --file."""
    c = get_ctx(ctx)
    client = get_client(c)
    try:
        content = client.skill_read(name, file or "SKILL.md")
    except FrappeError as e:
        raise _server_fail(e)

    if c.json:
        print_json(content)
        return
    if "text" in content:
        text = content["text"]
        typer.echo(text, nl=not text.endswith("\n"))
        return
    sys.stdout.buffer.write(base64.b64decode(content.get("blob", "")))
    sys.stdout.buffer.flush()


@app.command("files")
def list_files(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Skill name, e.g. 'frappe/print-formats'."),
) -> None:
    """List the files of a skill, as paths that 'show --file' takes."""
    c = get_ctx(ctx)
    client = get_client(c)
    try:
        skill = client.skill_get(name)
    except FrappeError as e:
        raise _server_fail(e)

    folder = skill_uri(name, "")
    rows = [
        {
            "path": unquote(resource["uri"].removeprefix(folder)),
            "size": resource.get("size"),
        }
        for resource in skill.get("resources") or []
    ]
    emit_list(c, rows, ["path", "size"], title=name)
