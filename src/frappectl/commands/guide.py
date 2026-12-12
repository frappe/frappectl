"""``frappectl guide`` — a usage primer for agents.

An agent can run ``frappectl guide`` as the first step to learn the CLI before
it touches a site. Most of the text is static. Two parts are dynamic:

- The configured site profiles, from the local config. With them, an agent can
  map "the staging ERP" onto a concrete ``-s <profile>``.
- The skills of those sites, from :mod:`frappectl.skill_index`. A skill that
  many sites ship shows once. The guide still renders when a site cannot be
  read.
"""

from __future__ import annotations

from typing import Any

import typer

from .. import config
from ..skill_index import SiteSkills, fetch_skills

# Replaced with the rendered listings. Not str.format fields: the guide body
# contains literal braces (raw JSON examples).
_SITES_MARKER = "<<SITES>>"
_SKILLS_MARKER = "<<SKILLS>>"

GUIDE = r"""frappectl - an agent client for the Frappe REST API v2.

Add --json to get JSON output.

SITE ACCESS
  Pass -s <profile> when the task names a site.

  Configured profiles:
<<SITES>>

  frappectl auth whoami -s <profile>                   # check the site and user

  Do not put credentials in command arguments, files or logs.

ORIENT YOURSELF (do this before you guess a field name or a DocType name)
  frappectl doctype list                           # all DocTypes on the site
  frappectl doctype list --module HR --custom      # a smaller list
  frappectl doctype show "Sales Invoice"           # fields, types and permissions

DOCUMENTS
  frappectl doc list "Sales Invoice" -f status=Overdue -f 'grand_total>1000' \
    --fields name,customer,grand_total --order-by 'creation desc' --limit 50
  frappectl doc list "Sales Invoice" --all --json          # read all pages
  frappectl doc get "Sales Invoice" SINV-0001
  frappectl doc create ToDo --set description="Follow up" --set priority=High
  cat invoice.json | frappectl doc create "Sales Invoice"  # JSON for child tables and nested data
  frappectl doc update ToDo abc123 --set status=Closed
  frappectl doc delete ToDo abc123
  frappectl doc submit|cancel|amend "Sales Invoice" SINV-0001

  For operators other than =, >, <, >=, <= and like, use --filters-json
  '[["status","in",["Paid","Overdue"]]]'.

  The server does not check depends_on, mandatory_depends_on and
  read_only_depends_on. Check them yourself before you write.

REPORTS AND READ-ONLY SQL
  frappectl report run "Accounts Receivable" -f company="Frappe" --json
  frappectl query 'select count(*) as users from tabUser'  # needs the System Manager role or Administrator

FILES
  frappectl file upload ./contract.pdf --doctype "Sales Invoice" --name SINV-0001 --private
  frappectl file download <File name|/files/url> -o out.pdf

DISCOVER METHODS
  An rpc method is a dotted path. A doctype method runs on one document.
  frappectl method search --query="unread"
  frappectl method list --doctype "User"
  frappectl method show frappe.tests.test_api.test
  frappectl method show --doctype "User" add_comment
  frappectl method call gameplan.api.get_unread_count -F project=1 --method GET
  frappectl method call add_comment --doctype "User" --name Administrator -F comment_type=Comment

SKILLS
  When a task matches a skill, read the skill before you start, and follow it.
  A skill without a [site list] is on all sites that have skills:
<<SKILLS>>

  frappectl skill show frappe/print-formats
  frappectl skill files frappe/print-formats
  frappectl skill show frappe/print-formats --file references/x.md

RAW API
  frappectl api method/frappe.client.get_count -F doctype=User    # -F sends a typed value, -f sends a string
  frappectl api method/frappe.client.get_list -F doctype=User -F 'filters:={"enabled":1}'  # := sends raw JSON
"""


def _profiles(only: str | None) -> tuple[dict[str, dict[str, Any]], str | None]:
    """Stored profiles. ``only`` limits them to one profile.

    A scoped assistant session uses ``only``, so the agent does not learn of
    sites outside its scope.
    """
    try:
        profiles, default = config.list_profiles()
    except config.ConfigError:
        profiles, default = {}, None
    if only is not None:
        profiles = {k: v for k, v in profiles.items() if k == only}
    return profiles, default


def render_sites(only: str | None = None) -> str:
    """Indented listing of stored profiles, one site per line."""
    profiles, default = _profiles(only)
    if not profiles:
        return "    (none configured. Ask the human to run frappectl auth login.)"
    lines = []
    for name, info in profiles.items():
        parts = [f"    - {name}: {info.get('site', '')}"]
        desc = info.get("description", "")
        if desc:
            parts.append(f"— {desc}")
        tags = []
        if name == default:
            tags.append("default")
        if not info.get("read_only"):
            tags.append("writable")
        if tags:
            parts.append(f"[{', '.join(tags)}]")
        lines.append(" ".join(parts))
    return "\n".join(lines)


def render_skills(site_skills: SiteSkills) -> str:
    """Indented listing of skills, one line for each distinct skill name."""
    # A site with no skills would put a site list on every skill. Name it once.
    with_skills = [p for p, skills in site_skills.skills.items() if skills]
    without_skills = [p for p, skills in site_skills.skills.items() if not skills]
    sites_of: dict[str, list[str]] = {}
    description_of: dict[str, str] = {}
    for profile, skills in site_skills.skills.items():
        for skill in skills:
            name = skill["name"]
            sites_of.setdefault(name, []).append(profile)
            if not description_of.get(name):
                description_of[name] = skill["description"]

    lines = []
    for name in sorted(sites_of):
        parts = [f"    - {name}"]
        if sites_of[name] != with_skills:
            parts.append(f"[{', '.join(sites_of[name])}]")
        line = " ".join(parts)
        if description_of[name]:
            line += f": {description_of[name]}"
        lines.append(line)
    if not lines:
        lines.append("    (none found)")
    if without_skills:
        lines.append(f"    No skills on: {', '.join(without_skills)}.")
    if site_skills.failed:
        lines.append(
            f"    Could not read skills from: {', '.join(site_skills.failed)}."
        )
    return "\n".join(lines)


def render_guide(only: str | None = None) -> str:
    """The full guide, with the configured sites and their skills spliced in."""
    profiles, _ = _profiles(only)
    sites = {name: str(info.get("site", "")) for name, info in profiles.items()}
    skills = render_skills(fetch_skills(sites))
    return GUIDE.replace(_SITES_MARKER, render_sites(only)).replace(
        _SKILLS_MARKER, skills
    )


def guide() -> None:
    """Print the agent guide to this CLI, with the skills of each configured site."""
    typer.echo(render_guide())
