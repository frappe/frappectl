"""The skills of the configured sites, cached on disk for a day.

The guide is the first command an agent runs, and it lists the skills of each
site. Reading every site on every run is slow and fails offline. The cache
keeps only what the guide shows: the name and description of each skill.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TypedDict, cast

from . import agent, config
from .client import FrappeClient
from .errors import FrappeError
from .resources import skill_name
from .session import credential_provider

CACHE_TTL = 24 * 60 * 60

# One slow site must not hold the guide for the transport's default timeout.
FETCH_TIMEOUT = 5.0

_CACHE_VERSION = 1


class Skill(TypedDict):
    name: str
    description: str


@dataclass
class SiteSkills:
    """The skills of each profile that answered, and the profiles that did not."""

    skills: dict[str, list[Skill]] = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)


def cache_path() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache"
    )
    return Path(base) / "frappe" / "skills.json"


def fetch_skills(
    sites: dict[str, str], *, now: Callable[[], float] = time.time
) -> SiteSkills:
    """The skills of each profile in ``sites`` (profile name to site URL).

    A cache entry younger than a day is used as it is. The other profiles are
    read in parallel. When a read fails, an older entry is better than none.
    """
    cache = _load_cache()
    started = now()
    result = SiteSkills()
    stale = []
    for profile, site in sites.items():
        entry = cache.get(profile)
        if entry and entry["site"] == site and started - entry["at"] < CACHE_TTL:
            result.skills[profile] = entry["skills"]
        else:
            stale.append(profile)

    if stale:
        # The assistant reads skills before it launches. Tell the human why
        # it waits. stderr keeps stdout clean for agents that read the guide.
        print("Refreshing skills...", file=sys.stderr, flush=True)
    fetched, failed = _fetch_all(stale)
    for profile in stale:
        entry = cache.get(profile)
        if profile in fetched:
            result.skills[profile] = fetched[profile]
            cache[profile] = {
                "site": sites[profile],
                "at": started,
                "skills": fetched[profile],
            }
        elif profile in failed and entry and entry["site"] == sites[profile]:
            result.skills[profile] = entry["skills"]
        else:
            result.failed.append(profile)
    if fetched:
        _save_cache(cache)

    # Keep the configured order, so the site lists of the guide are stable.
    result.skills = {p: result.skills[p] for p in sites if p in result.skills}
    return result


def _fetch_all(profiles: list[str]) -> tuple[dict[str, list[Skill]], list[str]]:
    fetched: dict[str, list[Skill]] = {}
    failed: list[str] = []
    if not profiles:
        return fetched, failed
    with ThreadPoolExecutor(max_workers=min(len(profiles), 16)) as pool:
        futures = {name: pool.submit(_fetch_site, name) for name in profiles}
    for name, future in futures.items():
        try:
            fetched[name] = future.result()
        # A site that is down, logged out or refuses must not break the guide.
        except Exception:
            failed.append(name)
    return fetched, failed


def _fetch_site(profile: str) -> list[Skill]:
    creds = config.resolve(profile, interactive=False)
    with FrappeClient(
        creds.site,
        creds.wire_token,
        FETCH_TIMEOUT,
        read_only=creds.read_only,
        token_type=creds.token_type,
        credential_provider=credential_provider(creds),
        agent=agent.detect(),
    ) as client:
        try:
            skills = client.skill_list()
        except FrappeError as e:
            # A site without the Skills extension answers 404. It has no skills.
            if e.status_code == 404:
                return []
            raise
    return [
        {
            "name": skill_name(skill["uri"]),
            "description": " ".join(
                str((skill.get("frontmatter") or {}).get("description") or "").split()
            ),
        }
        for skill in skills
    ]


class _Entry(TypedDict):
    site: str
    at: float
    skills: list[Skill]


def _load_cache() -> dict[str, _Entry]:
    try:
        data = json.loads(cache_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != _CACHE_VERSION:
        return {}
    entries = data.get("profiles")
    if not isinstance(entries, dict):
        return {}
    return {
        name: cast("_Entry", entry)
        for name, entry in entries.items()
        if _valid_entry(entry)
    }


def _valid_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("site"), str)
        and isinstance(entry.get("at"), (int, float))
        and isinstance(entry.get("skills"), list)
        and all(
            isinstance(s, dict)
            and isinstance(s.get("name"), str)
            and isinstance(s.get("description"), str)
            for s in entry["skills"]
        )
    )


def _save_cache(entries: dict[str, _Entry]) -> None:
    path = cache_path()
    data = {"version": _CACHE_VERSION, "profiles": entries}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Two agents can run the guide at once. A rename is atomic, so a reader
        # never sees half a file.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".skills-")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    # The cache only saves time. A read-only home must not break the guide.
    except OSError:
        pass
