#!/usr/bin/env python3
"""Collect profile statistics and generate a self-contained gothic SVG.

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
from zoneinfo import ZoneInfo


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


def render_svg(stats: dict | None, demo: bool = False) -> str:
    stats = stats or {}
    rows = [
        ("repositórios próprios", stats.get("owned_repositories")),
        ("repositórios contribuídos", stats.get("contributed_repositories")),
        ("commits", stats.get("commits")),
        ("saldo de linhas", stats.get("net_lines")),
    ]
    if demo:
        footer = "prévia ilustrativa · dados de exemplo"
    elif stats.get("updated_at"):
        updated = datetime.fromisoformat(stats["updated_at"].replace("Z", "+00:00"))
        updated = updated.astimezone(ZoneInfo("America/Sao_Paulo"))
        scope = "públicos + privados" if stats.get("includes_private") else "públicos"
        footer = f"{scope} · atualizado em {updated:%d/%m/%Y}"
    else:
        footer = "aguardando a primeira atualização no github"
    title = "atividade no github"
    desc = "; ".join(f"{label}: {number(value)}" for label, value in rows)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="660" height="312" viewBox="0 0 660 312" role="img" aria-labelledby="stats-title stats-desc">
<title id="stats-title">{title}</title>
<desc id="stats-desc">{html.escape(desc)}. linhas são o saldo de adições e remoções nos commits, não o tamanho atual do código.</desc>
<defs><linearGradient id="stats-bg" x2="1" y2="1"><stop stop-color="#160f16"/><stop offset="1" stop-color="#0b0b0e"/></linearGradient></defs>
<rect x="0.5" y="0.5" width="659" height="311" rx="6" fill="url(#stats-bg)" stroke="#49313e"/>
<path d="M15 36V15H36M624 15H645V36M15 276V297H36M624 297H645V276" stroke="#795062" stroke-width="0.8" fill="none"/>
<path d="M33 30L39 37L33 44L27 37Z" fill="none" stroke="#9c657b"/>
<text x="52" y="43" fill="#ddcbd4" font-family="Consolas, 'DejaVu Sans Mono', monospace" font-size="17">{title}</text>
<path d="M33 62H627" stroke="#49313e" stroke-width="0.8"/>
'''
    for i, (label, value) in enumerate(rows):
        y = 98 + i * 37
        svg += f'<text x="33" y="{y}" fill="#bea5b2" font-family="Consolas, \'DejaVu Sans Mono\', monospace" font-size="18">{label}</text>\n'
        svg += f'<path d="M326 {y-5}H491" stroke="#654252" stroke-width="1" stroke-dasharray="1 6"/>\n'
        svg += f'<text x="625" y="{y}" text-anchor="end" fill="#eddee6" font-family="Consolas, \'DejaVu Sans Mono\', monospace" font-size="21">{number(value)}</text>\n'
    added, removed = number(stats.get("lines_added")), number(stats.get("lines_removed"))
    svg += f'''<path d="M33 230H627" stroke="#49313e" stroke-width="0.8"/>
<text x="33" y="258" fill="#9ab5a5" font-family="Consolas, 'DejaVu Sans Mono', monospace" font-size="14">+ {added} adicionadas</text>
<text x="625" y="258" text-anchor="end" fill="#bc8199" font-family="Consolas, 'DejaVu Sans Mono', monospace" font-size="14">− {removed} removidas</text>
<text x="330" y="289" text-anchor="middle" fill="#987f8c" font-family="Consolas, 'DejaVu Sans Mono', monospace" font-size="12">{html.escape(footer)}</text>
</svg>
'''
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
    parser.add_argument("--output", type=Path, default=ROOT / "assets/github-stats.svg")
    args = parser.parse_args()
    if args.placeholder:
        atomic_write(args.output, render_svg(None))
        return
    if args.demo:
        sample = {"owned_repositories": 12, "contributed_repositories": 4,
                  "commits": 327, "lines_added": 42180, "lines_removed": 13340,
                  "net_lines": 28840}
        atomic_write(args.output, render_svg(sample, demo=True))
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
    atomic_write(args.output, render_svg(stats))
    atomic_write(args.output.with_suffix(".json"), json.dumps(stats, ensure_ascii=False, indent=2) + "\n")
    print("painel atualizado com os totais agregados.")


if __name__ == "__main__":
    try:
        main()
    except StatsError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
