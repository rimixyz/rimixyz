#!/usr/bin/env python3
"""Collect profile statistics and generate a minimal dark SVG.

Only Python's standard library is required. No repository contents, names,
credentials, or commit messages are written to the public assets.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
REPO_FIELDS = """
  id nameWithOwner isPrivate
  defaultBranchRef { target { ... on Commit { oid } } }
"""

IDENTITY_QUERY = """
query($login: String!) {
  viewer { id login }
  user(login: $login) {
    id login createdAt
    contributionsCollection { contributionYears }
  }
}
"""

REPOS_QUERY = """
query($login: String!, $cursor: String, $privacy: RepositoryPrivacy) {
  user(login: $login) {
    repositories(first: 100, after: $cursor, privacy: $privacy,
      ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]) {
      nodes { """ + REPO_FIELDS + """ }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

PRS_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    pullRequests(first: 100, after: $cursor) {
      nodes { repository { """ + REPO_FIELDS + """ } }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

CONTRIBUTIONS_QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalRepositoriesWithContributedCommits
      commitContributionsByRepository(maxRepositories: 100) {
        repository { """ + REPO_FIELDS + """ }
      }
    }
  }
}
"""

HISTORY_QUERY = """
query($repo: ID!, $author: ID!, $cursor: String) {
  node(id: $repo) {
    ... on Repository {
      defaultBranchRef {
        target {
          ... on Commit {
            oid
            history(first: 100, after: $cursor, author: {id: $author}) {
              nodes { oid additions deletions }
              pageInfo { hasNextPage endCursor }
            }
          }
        }
      }
    }
  }
}
"""


class StatsError(Exception):
    pass


class GitHub:
    def __init__(self, token: str):
        self.token = token
        self.calls = 0

    def query(self, query: str, variables: dict) -> dict:
        request = Request(
            "https://api.github.com/graphql",
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "goth-profile-stats",
            },
            method="POST",
        )
        for attempt in range(5):
            self.calls += 1
            try:
                with urlopen(request, timeout=90) as response:
                    payload = json.load(response)
            except HTTPError as exc:
                if exc.code in (429, 502, 503, 504) and attempt < 4:
                    retry = exc.headers.get("Retry-After", str(2 ** (attempt + 1)))
                    time.sleep(min(60, float(retry)))
                    continue
                if exc.code in (401, 403):
                    raise StatsError(
                        "o github recusou a chave. confira PROFILE_STATS_TOKEN, "
                        "sua validade e as permissões de leitura."
                    ) from None
                raise StatsError(f"a api do github respondeu com http {exc.code}.") from None
            except (URLError, TimeoutError) as exc:
                if attempt < 4:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise StatsError("não foi possível conectar à api do github.") from None
            if payload.get("errors"):
                # Do not print the full response: it could reveal private identifiers.
                kinds = {item.get("type", "QUERY_ERROR") for item in payload["errors"]}
                if kinds & {"RATE_LIMITED", "INTERNAL"} and attempt < 4:
                    time.sleep(min(60, 5 * 2 ** attempt))
                    continue
                raise StatsError(
                    "a consulta ao github falhou (" + ", ".join(sorted(kinds)) +
                    "). confira as permissões e tente novamente em actions."
                )
            if not isinstance(payload.get("data"), dict):
                raise StatsError("o github devolveu uma resposta incompleta.")
            return payload["data"]
        raise StatsError("a api do github não respondeu após as tentativas.")


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def page_cursor(page: dict, current: str | None) -> str | None:
    info = page["pageInfo"]
    if not info["hasNextPage"]:
        return None
    cursor = info.get("endCursor")
    if not cursor or cursor == current:
        raise StatsError("o github devolveu uma paginação inválida.")
    return cursor


def collect_stats(api, login: str, include_private: bool, cache: dict,
                  now: datetime | None = None, force: bool = False) -> dict:
    now = now or datetime.now(timezone.utc)
    identity = api.query(IDENTITY_QUERY, {"login": login})
    user = identity.get("user")
    if not user:
        raise StatsError("usuário do perfil não encontrado no github.")
    login = user["login"]
    if include_private and identity["viewer"]["id"] != user["id"]:
        raise StatsError("para contar privados, use uma chave da própria conta do perfil.")

    scope = digest(f"v1:{user['id']}:{identity['viewer']['id']}:{include_private}")
    if cache.get("scope") != scope:
        cache.clear()
        cache.update({"scope": scope, "repositories": {}})
    repository_cache = cache.setdefault("repositories", {})
    repos: dict[str, dict] = {}
    contributed_ids: set[str] = set()

    def add_repo(repo, contribution=False):
        if not repo or (repo["isPrivate"] and not include_private):
            return
        repos[repo["id"]] = repo
        if contribution and repo["nameWithOwner"].split("/", 1)[0].lower() != login.lower():
            contributed_ids.add(repo["id"])

    cursor = None
    while True:
        page = api.query(REPOS_QUERY, {
            "login": login, "cursor": cursor,
            "privacy": None if include_private else "PUBLIC",
        })["user"]["repositories"]
        for repo in page["nodes"]:
            add_repo(repo)
        cursor = page_cursor(page, cursor)
        if cursor is None:
            break

    # Authored pull requests reveal external repos, including private repos the
    # personal token can read. An unmerged PR counts as a repo contribution but
    # its unmerged commits do not enter the default-branch commit/line totals.
    cursor = None
    while True:
        page = api.query(PRS_QUERY, {"login": login, "cursor": cursor})["user"]["pullRequests"]
        for pull in page["nodes"]:
            add_repo(pull["repository"], contribution=True)
        cursor = page_cursor(page, cursor)
        if cursor is None:
            break

    def discover_period(start, end, depth=0):
        period = api.query(CONTRIBUTIONS_QUERY, {
            "login": login, "from": iso(start), "to": iso(end),
        })["user"]["contributionsCollection"]
        groups = period["commitContributionsByRepository"]
        for group in groups:
            add_repo(group["repository"], contribution=True)
        # Split periods rather than silently truncating a very active account.
        if len(groups) == 100 and period["totalRepositoriesWithContributedCommits"] > len(groups):
            if end - start <= timedelta(days=1) or depth >= 12:
                raise StatsError("há mais repositórios do que a api devolveu; a coleta foi interrompida para não publicar totais incompletos.")
            midpoint = start + (end - start) / 2
            midpoint = midpoint.replace(microsecond=0)
            discover_period(start, midpoint, depth + 1)
            discover_period(midpoint + timedelta(seconds=1), end, depth + 1)

    years = user["contributionsCollection"]["contributionYears"]
    for year in sorted(set(years)):
        if year > now.year:
            continue
        start = datetime(year, 1, 1, tzinfo=timezone.utc)
        end = min(now, datetime(year + 1, 1, 1, tzinfo=timezone.utc) - timedelta(seconds=1))
        discover_period(start, end)

    all_commits: dict[str, list[int]] = {}
    active_cache_keys = set()
    for index, (repo_id, repo) in enumerate(repos.items(), start=1):
        key = digest(repo_id)
        active_cache_keys.add(key)
        branch = repo.get("defaultBranchRef")
        head = branch.get("target", {}).get("oid") if branch else None
        cached = repository_cache.get(key)
        fresh = False
        if cached and not force:
            try:
                checked = datetime.fromisoformat(cached["checked_at"])
                fresh = now - checked < timedelta(days=7)
            except (KeyError, ValueError, TypeError):
                pass
        if head is None:
            commits = {}
        elif cached and fresh and cached.get("head") == digest(head):
            commits = cached["commits"]
        else:
            commits = {}
            cursor = None
            snapshot_head = None
            while True:
                node = api.query(HISTORY_QUERY, {
                    "repo": repo_id, "author": user["id"], "cursor": cursor,
                }).get("node")
                if node is None:
                    raise StatsError("um repositório deixou de estar acessível durante a coleta; tente executar novamente.")
                target = (node.get("defaultBranchRef") or {}).get("target")
                if not target:
                    break
                if snapshot_head is not None and snapshot_head != target["oid"]:
                    raise StatsError("uma branch mudou durante a coleta; execute novamente para obter uma contagem consistente.")
                snapshot_head = target["oid"]
                page = target["history"]
                for commit in page["nodes"]:
                    commits[digest(commit["oid"])] = [commit["additions"], commit["deletions"]]
                cursor = page_cursor(page, cursor)
                if cursor is None:
                    break
            # Only opaque hashes and counts go into the Actions cache.
            repository_cache[key] = {
                "head": digest(snapshot_head or head),
                "commits": commits,
                "checked_at": now.isoformat(),
            }
        all_commits.update(commits)  # The same commit in a fork is counted once.
        if commits and repo["nameWithOwner"].split("/", 1)[0].lower() != login.lower():
            contributed_ids.add(repo_id)
        print(f"repositórios processados: {index}/{len(repos)}", flush=True)

    cache["repositories"] = {key: repository_cache[key] for key in active_cache_keys if key in repository_cache}
    added = sum(value[0] for value in all_commits.values())
    removed = sum(value[1] for value in all_commits.values())
    return {
        "owned_repositories": sum(repo["nameWithOwner"].split("/", 1)[0].lower() == login.lower() for repo in repos.values()),
        "contributed_repositories": len(contributed_ids),
        "commits": len(all_commits),
        "lines_added": added,
        "lines_removed": removed,
        "net_lines": added - removed,
        "includes_private": include_private,
        "updated_at": iso(now),
        "method": "authored commits reachable from default branches; unique commit hashes; external repositories with authored commits or pull requests",
    }


def number(value):
    return "—" if value is None else f"{value:,}".replace(",", ".")


def render_svg(stats: dict | None, demo: bool = False, login: str | None = None) -> str:
    stats = stats or {}
    user = html.escape((login or stats.get("login") or "rimixyz").lower())
    include_private = bool(stats.get("includes_private", False))
    rows = [
        ("repositórios próprios", stats.get("owned_repositories")),
        ("repositórios contribuídos", stats.get("contributed_repositories")),
        ("commits", stats.get("commits")),
        ("saldo de linhas", stats.get("net_lines")),
    ]
    title = "atividade no github"
    desc = "; ".join(f"{label}: {number(value)}" for label, value in rows)
    desc += f"; linhas adicionadas: {number(stats.get('lines_added'))}; linhas removidas: {number(stats.get('lines_removed'))}"
    height = 298 if demo else 274
    cmd_flag = '<tspan fill="#79c0ff"> --all</tspan>' if include_private else ""
    prompt = (
        f'<tspan fill="#3fb950" font-weight="600">{user}</tspan>'
        '<tspan fill="#6e7681">@</tspan>'
        '<tspan fill="#58a6ff" font-weight="600">br</tspan>'
        '<tspan fill="#6e7681">:</tspan>'
        '<tspan fill="#bc8cff">~</tspan>'
        '<tspan fill="#6e7681">$ </tspan>'
    )
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="560" height="{height}" viewBox="0 0 560 {height}" role="img" aria-labelledby="stats-title stats-desc">
<title id="stats-title">{title}</title>
<desc id="stats-desc">{html.escape(desc)}. linhas são o saldo de adições e remoções nos commits, não o tamanho atual do código.</desc>
<defs>
  <clipPath id="window-clip">
    <rect x="0.5" y="0.5" width="559" height="{height - 1}" rx="12"/>
  </clipPath>
  <linearGradient id="accent" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0%" stop-color="#3fb950"/>
    <stop offset="50%" stop-color="#58a6ff"/>
    <stop offset="100%" stop-color="#bc8cff"/>
  </linearGradient>
</defs>
<style>
  .mono {{ font-family: 'JetBrains Mono', 'Fira Code', 'SFMono-Regular', Consolas, 'Liberation Mono', Menlo, monospace; }}
  .cursor {{ animation: blink 1.1s step-end infinite; }}
  @keyframes blink {{ 0%, 49% {{ opacity: 1; }} 50%, 100% {{ opacity: 0; }} }}
</style>
<rect x="0.5" y="0.5" width="559" height="{height - 1}" rx="12" fill="#0d1117"/>
<g clip-path="url(#window-clip)">
  <rect x="0" y="0" width="560" height="36" fill="#161b22"/>
  <line x1="0" y1="36" x2="560" y2="36" stroke="#21262d" stroke-width="1"/>
</g>
<rect x="0.5" y="0.5" width="559" height="{height - 1}" rx="12" fill="none" stroke="#30363d" stroke-width="1"/>
<circle cx="20" cy="18" r="5.5" fill="#ff5f56"/>
<circle cx="38" cy="18" r="5.5" fill="#ffbd2e"/>
<circle cx="56" cy="18" r="5.5" fill="#27c93f"/>
<g class="mono">
  <text x="280" y="22" text-anchor="middle" fill="#8b949e" font-size="12">{user} — zsh</text>
  <text x="24" y="68" font-size="14">{prompt}<tspan fill="#e6edf3">gh stats</tspan>{cmd_flag}</text>
  <rect x="26" y="91" width="2.5" height="126" rx="1.25" fill="url(#accent)"/>
'''
    for i, (label, value) in enumerate(rows):
        y = 104 + i * 30
        svg += f'  <text x="42" y="{y}" fill="#8b949e" font-size="14">{label}</text>\n'
        svg += f'  <text x="536" y="{y}" text-anchor="end" fill="#f0f6fc" font-size="14" font-weight="600">{number(value)}</text>\n'
        if i < len(rows) - 1:
            svg += f'  <line x1="42" y1="{y + 11}" x2="536" y2="{y + 11}" stroke="#21262d" stroke-width="1" stroke-dasharray="2 4"/>\n'
    added, removed = number(stats.get("lines_added")), number(stats.get("lines_removed"))
    svg += (
        f'  <text x="536" y="214" text-anchor="end" font-size="12">'
        f'<tspan fill="#3fb950">+{added}</tspan>'
        f'<tspan fill="#484f58"> / </tspan>'
        f'<tspan fill="#f85149">−{removed}</tspan>'
        f'</text>\n'
    )
    svg += f'  <text x="24" y="250" font-size="14">{prompt}<tspan class="cursor" fill="#58a6ff">▋</tspan></text>\n'
    if demo:
        svg += '  <text x="24" y="282" fill="#6e7681" font-size="11">prévia ilustrativa · dados de exemplo</text>\n'
    svg += '</g>\n</svg>\n'
    return svg


def atomic_write(path: Path, content: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(content, encoding="utf-8", newline="\n")
    temp.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--placeholder", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--from-json", type=Path, help="renderizar o svg a partir de um json de estatísticas existente")
    parser.add_argument("--login", type=str, help="usuário exibido no prompt do terminal")
    parser.add_argument("--output", type=Path, default=ROOT / "assets/github-stats.svg")
    args = parser.parse_args()
    default_login = args.login or os.environ.get("PROFILE_USERNAME") or os.environ.get("GITHUB_REPOSITORY_OWNER") or "rimixyz"
    if args.placeholder:
        atomic_write(args.output, render_svg(None, login=default_login))
        return
    if args.demo:
        sample = {"owned_repositories": 12, "contributed_repositories": 4,
                  "commits": 327, "lines_added": 42180, "lines_removed": 13340,
                  "net_lines": 28840, "includes_private": True}
        atomic_write(args.output, render_svg(sample, demo=True, login=default_login))
        return
    if args.from_json:
        stats = json.loads(args.from_json.read_text(encoding="utf-8"))
        atomic_write(args.output, render_svg(stats, login=default_login))
        return
    login = os.environ.get("PROFILE_USERNAME") or os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
        raise StatsError("defina PROFILE_USERNAME com o usuário do github.")
    include_private = os.environ.get("PROFILE_INCLUDE_PRIVATE", "true").lower() == "true"
    token = os.environ.get("PROFILE_STATS_TOKEN", "").strip()
    if include_private and not token:
        raise StatsError("cadastre o secret PROFILE_STATS_TOKEN no repositório para contar públicos e privados.")
    token = token or os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise StatsError("não foi encontrada uma chave para consultar o github.")
    cache_path = ROOT / ".profile-stats-cache/counts.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    force = os.environ.get("PROFILE_FORCE_REFRESH", "false").lower() == "true"
    stats = collect_stats(GitHub(token), login, include_private, cache, force=force)
    atomic_write(cache_path, json.dumps(cache, separators=(",", ":")))
    # Only aggregated counts are published, including counts from private repos.
    atomic_write(args.output, render_svg(stats, login=login))
    atomic_write(args.output.with_suffix(".json"), json.dumps(stats, ensure_ascii=False, indent=2) + "\n")
    print("painel atualizado com os totais agregados.")


if __name__ == "__main__":
    try:
        main()
    except StatsError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
