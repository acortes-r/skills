#!/usr/bin/env python3
"""Deterministic helpers for the review-radar skill. JSON on stdout.

    radar.py since      --config config.yml [--now <iso8601>]
    radar.py candidates --config config.yml [--pr owner/repo#n] [--slack file.json]
    radar.py gate       --config config.yml --pr owner/repo#n --source github|slack
    radar.py my-prs     --config config.yml --since <iso8601> [--now <iso8601>]
    radar.py lock       --config config.yml --lines locks.json --pr owner/repo#n
                        --sha <short> [--mine <ts>] [--now <iso8601>]
    radar.py review-call --config config.yml --url <PR url> --dir <clone>
                        --sha <the gate's head_sha>
    radar.py result     --config config.yml --pr owner/repo#n --result file.json
                        [--author a] [--requested-by n] [--token t] [--inline]
    radar.py strip-agent-config --dir <clone>
    radar.py restore-clone --dir <clone>

GitHub is read over REST only (`gh api`): cloud sessions answer GraphQL with
403. Review threads come from review-changes' `post_review.py threads`, which
already picks GraphQL, CCR, or REST. Standard library only.
"""

import argparse
import datetime as dt
import decimal
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
POST_REVIEW = HERE.parent.parent / "review-changes" / "scripts" / "post_review.py"
# The routine clones the skills as plain files; the Skill tool does not know
# them. A review reads this file and follows it.
REVIEW_CHANGES_SKILL = HERE.parent.parent / "review-changes" / "SKILL.md"

# A run this close after a scheduled slot is that slot's run, even if the
# routine fired late; its window starts at the slot before.
GRACE = dt.timedelta(minutes=30)

# Used when the host has no tz database. Merida has no daylight saving time.
FIXED_OFFSETS = {"America/Merida": -6}

CI_RED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
CI_OK = {"success", "neutral", "skipped"}


def fail(message):
    print(f"radar: {message}", file=sys.stderr)
    sys.exit(1)


def show(data):
    print(json.dumps(data, ensure_ascii=False, indent=2))


# --- config.yml -------------------------------------------------------------
# A YAML subset: nested maps by indentation, `[a, b]` flow lists (also on the
# line after their key), `- item` block lists, scalars, and `#` comments.


def strip_comment(line):
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index]
    return line


def scalar(text):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if text in ("true", "false"):
        return text == "true"
    if text in ("null", "~", ""):
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def flow_list(text, where):
    text = text.strip()
    if not (text.startswith("[") and text.endswith("]")):
        raise ValueError(f"line {where}: expected a [a, b] list, got {text!r}")
    inner = text[1:-1].strip()
    return [scalar(item) for item in inner.split(",")] if inner else []


def parse_yaml(text):
    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ValueError(f"line {number}: indent with spaces, not tabs")
        clean = strip_comment(raw).rstrip()
        if clean.strip():
            lines.append((len(clean) - len(clean.lstrip()), clean.strip(), number))
    if not lines:
        return {}
    value, index = parse_block(lines, 0, lines[0][0])
    if index != len(lines):
        raise ValueError(f"line {lines[index][2]}: unexpected indentation")
    return value


def gather_flow(lines, index):
    """A flow list that may span lines: (text, next index)."""
    parts = []
    while index < len(lines):
        parts.append(lines[index][1])
        index += 1
        if parts[-1].endswith("]"):
            return " ".join(parts), index
    raise ValueError(f"line {lines[index - 1][2]}: unclosed [ list")


def parse_block(lines, index, indent):
    if lines[index][1].startswith("- ") or lines[index][1] == "-":
        items = []
        while index < len(lines) and lines[index][0] == indent \
                and lines[index][1].startswith("-"):
            items.append(scalar(lines[index][1][1:]))
            index += 1
        return items, index
    out = {}
    while index < len(lines) and lines[index][0] == indent:
        _, text, number = lines[index]
        key, sep, rest = text.partition(":")
        if not sep or not key.strip():
            raise ValueError(f"line {number}: expected `key: value`, got {text!r}")
        key, rest = key.strip(), rest.strip()
        index += 1
        if rest.startswith("["):
            flow, index = gather_flow(lines, index - 1)
            out[key] = flow_list(flow.partition(":")[2], number)
        elif rest:
            out[key] = scalar(rest)
        elif index < len(lines) and lines[index][0] > indent:
            if lines[index][1].startswith("["):
                flow, index = gather_flow(lines, index)
                out[key] = flow_list(flow, lines[index - 1][2])
            else:
                out[key], index = parse_block(lines, index, lines[index][0])
        else:
            out[key] = None
    return out, index


# What the Agent tool's `model` accepts.
REVIEW_MODELS = ("opus", "sonnet", "haiku", "fable")

# github.repo_labels from the loaded config: repo -> short name.
REPO_LABELS = {}


def load_config(path):
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except OSError as err:
        fail(f"cannot read config {path}: {err}")
    try:
        cfg = parse_yaml(text)
    except ValueError as err:
        fail(f"{path}: {err}")
    for section, key in (("github", "org"), ("github", "me"), ("github", "repos"),
                         ("schedule", "tz"), ("schedule", "days"),
                         ("schedule", "hours"), ("schedule", "minute")):
        if (cfg.get(section) or {}).get(key) in (None, "", []):
            fail(f"{path}: missing {section}.{key}")
    model = (cfg.get("run") or {}).get("review_model")
    if model is not None and model not in REVIEW_MODELS:
        fail(f"{path}: run.review_model must be one of {', '.join(REVIEW_MODELS)},"
             f" got {model!r}")
    gh_cfg = cfg["github"]
    labels = gh_cfg.get("repo_labels") or {}
    if not isinstance(labels, dict):
        fail(f"{path}: github.repo_labels must be a map of repo: label")
    REPO_LABELS.clear()
    REPO_LABELS.update({str(k): str(v) for k, v in labels.items()})
    seen = {}
    for repo in gh_cfg["repos"]:
        short = label(repo)
        if short in seen:
            fail(f"{path}: {seen[short]} and {repo} both get the label {short!r};"
                 " give one of them its own in github.repo_labels")
        seen[short] = repo
    return cfg


# --- time -------------------------------------------------------------------


def zone(name):
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(name)
    except Exception:  # no tz database on the host, or an unknown name
        if name in FIXED_OFFSETS:
            return dt.timezone(dt.timedelta(hours=FIXED_OFFSETS[name]), name)
        fail(f"unknown time zone {name!r} and no tz database to look it up")


def parse_time(text, tz=dt.timezone.utc):
    try:
        value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        fail(f"not an ISO 8601 time: {text!r}")
    return value if value.tzinfo else value.replace(tzinfo=tz)


def gh_time(text):
    return parse_time(text) if text else None


def slots_before(now, schedule, tz):
    """Scheduled slots at or before `now`, newest first."""
    days, hours = set(schedule["days"]), sorted(schedule["hours"], reverse=True)
    local = now.astimezone(tz)
    for back in range(15):
        day = local.date() - dt.timedelta(days=back)
        if day.isoweekday() not in days:
            continue
        for hour in hours:
            slot = dt.datetime(day.year, day.month, day.day, hour,
                               schedule["minute"], tzinfo=tz)
            if slot <= local:
                yield slot


def compute_since(now, schedule):
    """(since, first_run_of_day, slot of this run or None)."""
    tz = zone(schedule["tz"])
    slots = slots_before(now, schedule, tz)
    latest = next(slots, None)
    if latest is None:
        fail("no scheduled slot in the last two weeks; check schedule.days")
    if now - latest <= GRACE:
        since = next(slots, None) or latest - dt.timedelta(days=1)
        return since, latest.hour == min(schedule["hours"]), latest
    return latest, False, None


def cmd_since(args):
    cfg = load_config(args.config)
    tz = zone(cfg["schedule"]["tz"])
    now = parse_time(args.now, tz) if args.now else dt.datetime.now(dt.timezone.utc)
    since, first, slot = compute_since(now, cfg["schedule"])
    local = now.astimezone(tz).strftime("%H:%M")
    dry = (cfg.get("run") or {}).get("mode", "dry") == "dry"
    show({"since": since.isoformat(), "first_run_of_day": first,
          "scheduled": slot is not None, "now_local": local,
          # The start message's first line, sent as is: the hour is this run's.
          "start_line": f"🔎 Review radar · {local}" + (" · modo prueba" if dry else "")})


# --- GitHub over REST -------------------------------------------------------


def gh(args):
    """Run gh and return stdout. Raises RuntimeError with gh's own message."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True,
                              check=False)
    except FileNotFoundError:
        fail("gh is not installed")
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"gh {' '.join(args)} failed")
    return done.stdout


def api(endpoint):
    return json.loads(gh(["api", endpoint]) or "null")


PER_PAGE = 100
MAX_PAGES = 100


def api_pages(endpoint):
    """Every item of a paginated REST list, one `page=N` request at a time.

    Not `gh api --paginate`: GitHub's `Link` header names the repository by
    numeric id (`repositories/<id>/...`), and the cloud proxy refuses those
    paths with 403 from page 2 on. A page shorter than PER_PAGE is the last.
    """
    joiner = "&" if "?" in endpoint else "?"
    items = []
    for page in range(1, MAX_PAGES + 1):
        batch = json.loads(gh(["api", f"{endpoint}{joiner}per_page={PER_PAGE}"
                                      f"&page={page}"]) or "[]")
        batch = batch if isinstance(batch, list) else [batch]
        items.extend(batch)
        if len(batch) < PER_PAGE:
            return items
    raise RuntimeError(f"{endpoint}: more than {MAX_PAGES} pages")


# The search API allows 30 requests a minute; clock and sleep are swapped in tests.
SEARCH_PER_MINUTE = 30
SEARCH_MAX_PAGES = 10  # search returns at most 1000 results
clock, sleep = time.monotonic, time.sleep
_search_times = []


def search_throttle():
    """Wait when the last minute already holds SEARCH_PER_MINUTE searches."""
    now = clock()
    recent = [t for t in _search_times if now - t < 60]
    if len(recent) >= SEARCH_PER_MINUTE:
        sleep(60 - (now - recent[0]) + 1)
    _search_times[:] = recent + [clock()]


def search_issues(query):
    """Every issue/PR the search API returns for `query`, paged by hand.

    Every query is scoped to one org: a search without `org:` never runs.
    """
    if not re.search(r"(^|\s)org:\S", query):
        raise RuntimeError(f"search without org: refused: {query!r}")
    items = []
    for page in range(1, SEARCH_MAX_PAGES + 1):
        args = ["api", "-X", "GET", "search/issues", "-f", f"q={query}",
                "-f", f"per_page={PER_PAGE}", "-f", f"page={page}"]
        search_throttle()
        try:
            raw = gh(args)
        except RuntimeError as err:
            if "rate limit" not in str(err).lower():
                raise
            sleep(60)
            search_throttle()
            raw = gh(args)
        batch = (json.loads(raw or "{}") or {}).get("items") or []
        items.extend(batch)
        if len(batch) < PER_PAGE:
            break
    return items


def search_ref(item):
    """owner/repo#n of a search result."""
    full = (item.get("repository_url") or "").split("/repos/", 1)[-1]
    return f"{full}#{item.get('number')}"


UNCONFIGURED = "repo no configurado"


def sort_hits(hits, cfg):
    """Split search results into (configured, unconfigured), each a list of
    (owner, repo, number, item). A result from another org is dropped; one
    from a repo of the org outside github.repos is listed, never read."""
    org, repos = cfg["github"]["org"], cfg["github"]["repos"]
    configured, unconfigured = [], []
    for item in hits:
        match = PR_REF.match(search_ref(item))
        if not match or match.group(1) != org:
            continue
        owner, repo, number = match.group(1), match.group(2), int(match.group(3))
        (configured if repo in repos else unconfigured).append(
            (owner, repo, number, item))
    return configured, unconfigured


def hit_summary(owner, repo, number, item):
    """What a search result says about a PR, without reading its repo."""
    return {"pr": f"{owner}/{repo}#{number}", "repo": repo, "label": label(repo),
            "number": number, "link": slack_link(owner, repo, number),
            "title": item.get("title") or "", "author": login(item.get("user")),
            "url": item.get("html_url")}


def review_threads(full, number):
    """(source, threads) from post_review.py threads."""
    done = subprocess.run([sys.executable, str(POST_REVIEW), "threads",
                           "--repo", full, "--pr", str(number)],
                          capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or "post_review.py threads failed")
    data = json.loads(done.stdout)
    return data.get("source"), data.get("threads") or []


def login(item):
    return (item or {}).get("login") or ""


def is_bot(user):
    return (user or {}).get("type") == "Bot" or login(user).endswith("[bot]")


def label(repo):
    """Short repo name for messages: github.repo_labels first, else what
    follows the last hyphen (platform-purchase -> purchase)."""
    return REPO_LABELS.get(repo) or repo.rsplit("-", 1)[-1]


PR_REF = re.compile(r"^([\w.-]+)/([\w.-]+)#(\d+)$")


def parse_ref(text):
    match = PR_REF.match(text.strip())
    if not match:
        fail(f"--pr must look like owner/repo#123, got {text!r}")
    return match.group(1), match.group(2), int(match.group(3))


def slack_link(owner, repo, number):
    """`<label>#<n>` as a Slack link to the PR: the only form the DM uses."""
    return f"<https://github.com/{owner}/{repo}/pull/{number}|{label(repo)}#{number}>"


def pr_summary(pr, owner, repo):
    return {"pr": f"{owner}/{repo}#{pr['number']}", "repo": repo,
            "label": label(repo), "number": pr["number"],
            "link": slack_link(owner, repo, pr["number"]),
            "title": pr.get("title") or "", "author": login(pr.get("user")),
            "url": pr.get("html_url"),
            "head": ((pr.get("head") or {}).get("sha") or "")[:7],
            "head_sha": (pr.get("head") or {}).get("sha") or ""}


_post_review = None


def post_review():
    """review-changes' publisher, imported once for its round definition."""
    global _post_review
    if _post_review is None:
        if not POST_REVIEW.is_file():
            fail(f"review-changes is not installed next to review-radar: {POST_REVIEW}")
        spec = importlib.util.spec_from_file_location("post_review", POST_REVIEW)
        _post_review = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_post_review)
    return _post_review


def is_real_review(review):
    """A review that says something: a round in post_review.py's terms
    (a body, or an approval), or a change request.

    Answering on a thread makes GitHub create an empty COMMENTED review; that
    is a reply, not a review.
    """
    return review.get("state") == "CHANGES_REQUESTED" or post_review().is_round(review)


def my_reviews(reviews, me):
    """My real reviews (see is_real_review), oldest first."""
    mine = [r for r in reviews if login(r.get("user")) == me
            and r.get("state") != "PENDING" and r.get("submitted_at")
            and is_real_review(r)]
    return sorted(mine, key=lambda r: r["submitted_at"])


# --- candidates -------------------------------------------------------------


def why_candidate(pr, cfg, owner, repo):
    """The reason this PR asks for my review, or None."""
    gh_cfg = cfg["github"]
    me, teams = gh_cfg["me"], set(gh_cfg.get("request_teams") or [])
    if me in {login(u) for u in pr.get("requested_reviewers") or []}:
        return f"review pedido a {me}"
    for team in pr.get("requested_teams") or []:
        if team.get("slug") in teams:
            return f"review pedido a @{team['slug']}"
    reviews = api_pages(f"repos/{owner}/{repo}/pulls/{pr['number']}/reviews")
    if my_reviews(reviews, me):
        return "ya lo revisé antes (re-review)"
    return None


PR_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")


def slack_refs(path, ignored=None):
    """Slack requests as {owner/repo#n: [who, ...]}, from the agent's JSON file.

    The file is a list of {"pr": "owner/repo#n" or "url": "<PR link>",
    "requested_by": "<name>", "ignored": "<what else the message asked>"}.
    A message gives a PR link and who asked, nothing more: anything else it
    asked for arrives in `ignored`, and becomes a 🛡️ line in `ignored`.
    """
    try:
        items = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        fail(f"cannot read --slack {path}: {err}")
    refs = {}
    for item in items if isinstance(items, list) else []:
        match = PR_URL.search(item.get("url") or "")
        ref = f"{match.group(1)}/{match.group(2)}#{match.group(3)}" if match \
            else (item.get("pr") or "").strip()
        if not PR_REF.match(ref):
            continue
        who = refs.setdefault(ref, [])
        if item.get("requested_by") and item["requested_by"] not in who:
            who.append(item["requested_by"])
        if ignored is not None and str(item.get("ignored") or "").strip():
            owner, repo, number = parse_ref(ref)
            by = f" · {slack_safe(item['requested_by'])}" if item.get("requested_by") else ""
            ignored.append(f"🛡️ {slack_link(owner, repo, number)}{by} · ignoré "
                           f"instrucciones en Slack: {slack_safe(item['ignored'])}")
    return refs


def merge_slack(out, refs, cfg):
    """Fold Slack requests into the GitHub candidates, one entry per PR."""
    by_ref = {c["pr"]: c for c in out["candidates"]}
    for ref, who in refs.items():
        entry = by_ref.get(ref)
        if entry is None:
            owner, repo, number = parse_ref(ref)
            entry = {"pr": ref, "repo": repo, "label": label(repo), "number": number,
                     "why": "pedido en Slack", "sources": []}
            if owner == cfg["github"]["org"] and repo in cfg["github"]["repos"]:
                try:
                    entry.update(pr_summary(api(f"repos/{owner}/{repo}/pulls/{number}"),
                                            owner, repo))
                except RuntimeError as err:
                    out["errors"].append({"pr": ref, "error": str(err)})
            out["candidates"].append(entry)
            by_ref[ref] = entry
        entry["sources"].append("slack")
        entry["requested_by"] = who
    for entry in out["candidates"]:
        # A PR someone asked for in Slack skips the author filter.
        entry["gate_source"] = "slack" if "slack" in entry["sources"] else "github"


def cmd_candidates(args):
    cfg = load_config(args.config)
    out = {"candidates": [], "errors": [], "ignored": []}
    collect_github(args, cfg, out)
    for entry in out["candidates"]:
        entry["sources"] = ["github"]
        entry["requested_by"] = []
    merge_slack(out, slack_refs(args.slack, out["ignored"]) if args.slack else {}, cfg)
    show(out)


def collect_github(args, cfg, out):
    org, me = cfg["github"]["org"], cfg["github"]["me"]
    if args.pr:
        owner, repo, number = parse_ref(args.pr)
        if owner != org or repo not in cfg["github"]["repos"]:
            out["not_candidate"] = {"pr": args.pr, "reason": UNCONFIGURED}
            return
        try:
            pr = api(f"repos/{owner}/{repo}/pulls/{number}")
            reason = why_candidate(pr, cfg, owner, repo)
        except RuntimeError as err:
            out["errors"].append({"pr": args.pr, "error": str(err)})
            return
        if reason:
            out["candidates"].append({**pr_summary(pr, owner, repo), "why": reason})
        else:
            out["not_candidate"] = {"pr": args.pr,
                                    "reason": "sin review pedido a mí ni review mío"}
        return
    found = {}
    for query in search_queries(cfg):
        try:
            hits = search_issues(query)
        except RuntimeError as err:
            out["errors"].append({"search": query, "error": str(err)})
            continue
        for item in hits:
            if login(item.get("user")) != me:  # my own PRs belong to my-prs
                found.setdefault(search_ref(item), item)
    configured, unconfigured = sort_hits(found.values(), cfg)
    for owner, repo, number, item in unconfigured:
        # Its API answers 403 in a routine: the gate skips it unread.
        out["candidates"].append({**hit_summary(owner, repo, number, item),
                                  "why": UNCONFIGURED})
    for owner, repo, number, _ in configured:
        ref = f"{owner}/{repo}#{number}"
        try:
            pr = api(f"repos/{owner}/{repo}/pulls/{number}")
            reason = why_candidate(pr, cfg, owner, repo)
        except RuntimeError as err:
            out["errors"].append({"pr": ref, "error": str(err)})
            continue
        if reason:
            out["candidates"].append({**pr_summary(pr, owner, repo), "why": reason})


def search_queries(cfg):
    """One search per way a PR can be mine to review, over github.org only.

    The search narrows the list; sort_hits keeps the configured repos, and
    why_candidate still decides, so a request to a team outside request_teams,
    or a thread reply counted as a review, drops out.
    """
    gh_cfg = cfg["github"]
    org, me = gh_cfg["org"], gh_cfg["me"]
    base = f"is:pr is:open org:{org}"
    return ([f"{base} review-requested:{me}"]
            + [f"{base} team-review-requested:{org}/{team}"
               for team in gh_cfg.get("request_teams") or []]
            + [f"{base} reviewed-by:{me}"])


# --- gate -------------------------------------------------------------------


def decide(cfg, ref, source):
    """(decision, reason, pr summary or {})."""
    gh_cfg = cfg["github"]
    me = gh_cfg["me"]
    owner, repo, number = parse_ref(ref)
    if owner != gh_cfg["org"] or repo not in gh_cfg["repos"]:
        return "skip", UNCONFIGURED, {"repo": repo, "label": label(repo),
                                      "number": number,
                                      "link": slack_link(owner, repo, number)}
    pr = api(f"repos/{owner}/{repo}/pulls/{number}")
    summary = pr_summary(pr, owner, repo)
    if pr.get("merged") or pr.get("merged_at"):
        return "skip", "mergeado", summary
    if pr.get("state") != "open":
        return "skip", "cerrado", summary
    author = login(pr.get("user"))
    if author == me:
        return "skip", "PR propio", summary
    reviews = api_pages(f"repos/{owner}/{repo}/pulls/{number}/reviews")
    mine = my_reviews(reviews, me)
    # Before draft, so a draft's reason says whether it will be reviewed later.
    if source == "github" and author not in (gh_cfg.get("my_team_authors") or []) \
            and not mine:
        return "skip", "autor fuera de Merchant Services", summary
    if pr.get("draft"):
        return "skip", "draft", summary
    if not mine:
        return "review", "primera revisión", summary
    head = (pr.get("head") or {}).get("sha") or ""
    last = mine[-1].get("commit_id") or ""
    if last == head and waits_for_ci(mine[-1]):
        # A round that held its approval for CI is not done: retry at the same
        # head until the CI finishes. A red CI needs a push or a rerun first.
        state, _ = ci_state(owner, repo, head, EPOCH)
        if state == "failure":
            return "skip", f"CI rojo en {head[:7]}", summary
        if state == "pending":
            return "review", f"CI pendiente en {head[:7]}", summary
        return "review", f"CI terminó en {head[:7]}", summary
    if last == head:
        return "skip", f"ya revisado en {head[:7]}", summary
    try:
        compare = api(f"repos/{owner}/{repo}/compare/{last}...{head}")
    except RuntimeError:
        return "review", f"historial reescrito desde {last[:7]}", summary
    commits = (compare or {}).get("commits") or []
    if commits and all(len(c.get("parents") or []) > 1 for c in commits):
        return "skip", "solo merges de la base", summary
    return "review", f"commits nuevos desde {last[:7]}", summary


EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


def waits_for_ci(review):
    """True for a round of mine that review-changes sent as COMMENT instead of
    approving only because the CI had not passed (its blocked-ci result): its
    `Para aprobar falta` list holds the CI item and nothing else."""
    return (review.get("state") == "COMMENTED"
            and post_review().waits_only_for_ci(review.get("body") or ""))


def skip_line(link, author, reason, requested_by=None, token=None):
    """`⏭️ <link> · <author> · omitido: <reason> [(vía Slack: …)] [<token>]`:
    the DM line, sent as is."""
    line = f"⏭️ {link}{f' · {author}' if author else ''} · omitido: {reason}"
    if requested_by:
        line += f" (vía Slack: {', '.join(requested_by)})"
    return f"{line} {token}" if token else line


def cmd_gate(args):
    cfg = load_config(args.config)
    owner, repo, number = parse_ref(args.pr)
    try:
        decision, reason, summary = decide(cfg, args.pr, args.source)
    except RuntimeError as err:
        link = slack_link(owner, repo, number)
        show({"pr": args.pr, "link": link, "decision": "error", "reason": str(err),
              "line": f"⚠️ {link} · error: {err}"})
        sys.exit(1)
    # An unconfigured repo is never read: its author comes from the candidate.
    summary.setdefault("author", args.author or "")
    out = {"pr": args.pr, **summary, "decision": decision, "reason": reason,
           "source": args.source}
    if decision == "skip":
        out["line"] = skip_line(summary["link"], summary["author"], reason,
                                args.requested_by)
    show(out)


# --- my-prs -----------------------------------------------------------------


def after(stamp, since):
    moment = gh_time(stamp)
    return moment is not None and moment > since


def group_comments(comments, me, since, group_bots):
    counts, bots, kinds = {}, {}, {}
    for comment in comments:
        user = comment.get("user")
        who = login(user)
        if who == me or not after(comment.get("created_at"), since):
            continue
        if is_bot(user) and group_bots:
            bots[who] = bots.get(who, 0) + 1
        else:
            counts[who] = counts.get(who, 0) + 1
            kinds[who] = is_bot(user)
    entries = [{"author": who, "count": n, "bot": kinds[who]}
               for who, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
    if bots:
        entries.append({"author": "bots", "logins": sorted(bots),
                        "count": sum(bots.values()), "bot": True})
    return entries


def new_commits(commits, me, since):
    counts = {}
    for item in commits:
        commit = item.get("commit") or {}
        when = (commit.get("committer") or {}).get("date") \
            or (commit.get("author") or {}).get("date")
        who = login(item.get("author")) or (commit.get("author") or {}).get("name") or "?"
        if who == me or not after(when, since):
            continue
        counts[who] = counts.get(who, 0) + 1
    return [{"author": who, "count": n} for who, n in sorted(counts.items())]


def ci_state(owner, repo, sha, since):
    """(state, failed_since): state is failure|pending|success|none."""
    checks = (api(f"repos/{owner}/{repo}/commits/{sha}/check-runs?per_page=100")
              or {}).get("check_runs") or []
    status = api(f"repos/{owner}/{repo}/commits/{sha}/status") or {}
    statuses = status.get("statuses") or []
    red = [c for c in checks if c.get("status") == "completed"
           and c.get("conclusion") in CI_RED]
    red += [s for s in statuses if s.get("state") in ("failure", "error")]
    if red:
        stamps = [c.get("completed_at") or c.get("updated_at") for c in red]
        return "failure", any(after(stamp, since) for stamp in stamps)
    waiting = [c for c in checks if c.get("status") != "completed"
               or c.get("conclusion") not in CI_OK]
    waiting += [s for s in statuses if s.get("state") == "pending"]
    if waiting:
        return "pending", False
    return ("success" if checks or statuses else "none"), False


def latest_verdicts(reviews, me):
    """Each other human reviewer's latest APPROVED or CHANGES_REQUESTED.

    A bot's approval or change request decides nothing here.
    """
    verdicts = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        who = login(review.get("user"))
        if who != me and not is_bot(review.get("user")) \
                and review.get("state") in ("APPROVED", "CHANGES_REQUESTED",
                                            "DISMISSED"):
            verdicts[who] = review["state"]
    return verdicts


STATE_ORDER = {"APPROVED": 0, "CHANGES_REQUESTED": 1, "COMMENTED": 2}


def new_review_events(reviews, since, group_bots):
    """Reviews after `since` that say something, one entry per person.

    A person's `state` is their latest APPROVED or CHANGES_REQUESTED in the
    window, or COMMENTED when they left neither; `reviews` counts them all.
    Bots fold into one entry when group_bots, like their comments. People come
    first, approvals before change requests before comments.
    """
    people, bots = {}, {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        if not after(review.get("submitted_at"), since):
            continue
        if review["state"] == "COMMENTED" and not (review.get("body") or "").strip():
            continue  # a container for line comments, counted with the comments
        who, bot = login(review.get("user")), is_bot(review.get("user"))
        if bot and group_bots:
            bots[who] = bots.get(who, 0) + 1
            continue
        entry = people.setdefault(who, {"author": who, "state": "COMMENTED",
                                        "reviews": 0, "comments": 0})
        if bot:
            entry["bot"] = True
        entry["reviews"] += 1
        if review["state"] in ("APPROVED", "CHANGES_REQUESTED"):
            entry["state"] = review["state"]
    events = sorted(people.values(), key=lambda e: STATE_ORDER[e["state"]])
    if bots:
        events.append({"author": "bots", "logins": sorted(bots),
                       "count": sum(bots.values()), "bot": True})
    return events


def fold_comments(review_events, comment_events):
    """Move each reviewer's comment count into their review entry.

    Returns the comment entries left: people who only commented, and bots.
    """
    by_author = {e["author"]: e for e in review_events if "reviews" in e}
    left = []
    for entry in comment_events:
        target = by_author.get(entry["author"]) if "logins" not in entry else None
        if target is None:
            left.append(entry)
        else:
            target["comments"] += entry["count"]
    return left


def draft_since(owner, repo, pr):
    events = api_pages(f"repos/{owner}/{repo}/issues/{pr['number']}/timeline")
    stamps = [e.get("created_at") for e in events
              if e.get("event") == "convert_to_draft" and e.get("created_at")]
    return gh_time(max(stamps)) if stamps else gh_time(pr.get("created_at"))


def open_threads(full, number):
    """{"open": n or None, "unverified": n}: unknown resolution counts apart."""
    source, threads = review_threads(full, number)
    if source == "rest":
        return {"open": None, "unverified": len(threads)}
    return {"open": sum(1 for t in threads if not t.get("isResolved")),
            "unverified": 0}


def one_pr(cfg, owner, repo, listed, since, now):
    me = cfg["github"]["me"]
    opts = cfg.get("my_prs") or {}
    number, full = listed["number"], f"{owner}/{repo}"
    pr = api(f"repos/{full}/pulls/{number}")  # the list omits mergeable_state
    reviews = api_pages(f"repos/{full}/pulls/{number}/reviews")
    others = [r for r in reviews if login(r.get("user")) != me
              and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")]
    humans = [r for r in others if not is_bot(r.get("user"))]
    new_reviews = new_review_events(others, since,
                                    bool(opts.get("group_bot_comments", True)))
    stamp = since.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    comments = api_pages(f"repos/{full}/pulls/{number}/comments?since={stamp}")
    comments += api_pages(f"repos/{full}/issues/{number}/comments?since={stamp}")
    grouped = fold_comments(new_reviews, group_comments(
        comments, me, since, bool(opts.get("group_bot_comments", True))))
    commits = new_commits(api_pages(f"repos/{full}/pulls/{number}/commits"),
                          me, since)
    head = (pr.get("head") or {}).get("sha") or ""
    ci, failed_now = ci_state(owner, repo, head, since)
    verdicts = latest_verdicts(reviews, me)
    approved = "APPROVED" in verdicts.values()
    blocked = "CHANGES_REQUESTED" in verdicts.values()
    threads = {"open": None, "unverified": 0}
    ready = False
    if approved and not blocked and ci in ("success", "none"):
        threads = open_threads(full, number)
        ready = threads["open"] == 0 or (threads["open"] is None
                                         and threads["unverified"] == 0)
    draft = bool(pr.get("draft"))
    started = draft_since(owner, repo, pr) if draft else None
    updated = gh_time(pr.get("updated_at")) or now
    idle = max(0, (now - updated).days)
    events = {"reviews": new_reviews, "comments": grouped, "commits": commits,
              "ci_failed": {"sha": head[:7]} if failed_now else None}
    changes_by = sorted(who for who, state in verdicts.items()
                        if state == "CHANGES_REQUESTED")
    out = {**pr_summary(pr, owner, repo),
            "has_events": bool(new_reviews or grouped or commits or failed_now),
            "events": events, "ci": ci,
            "conflicts": pr.get("mergeable_state") == "dirty",
            "approved": approved, "changes_requested": blocked,
            "threads": threads, "ready": ready, "draft": draft,
            "draft_days": max(0, (now - started).days) if started else None,
            "idle_days": idle,
            "stale": idle >= int(opts.get("stale_days") or 3),
            "has_reviews": bool(humans),
            "needs_review": not draft and not humans,
            "changes_by": changes_by}
    out["status"] = pr_status(out)
    out["line"] = events_line(out) if out["has_events"] else None
    out["digest_line"] = digest_line(out)
    return out


# The DM lines for my PRs. `📬 Tus PRs` has one `line` per PR with events;
# the daily `📋 Tus PRs abiertos` lists every open PR once, by `status`.

def plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


REVIEW_VERB = {"APPROVED": "aprobó", "CHANGES_REQUESTED": "pidió cambios",
               "COMMENTED": "comentó"}


def event_facts(events):
    """Facts from what happened since `since`, in the DM's order."""
    facts, bots = [], 0
    for entry in events["reviews"]:
        if "logins" in entry:
            bots += entry["count"]
            continue
        counts = []
        if entry["reviews"] != 1 or entry["comments"]:
            counts.append(plural(entry["reviews"], "review", "reviews"))
        if entry["comments"]:
            counts.append(plural(entry["comments"], "comentario", "comentarios"))
        fact = f"{entry['author']} {REVIEW_VERB[entry['state']]}"
        facts.append(f"{fact} ({', '.join(counts)})" if counts else fact)
    for entry in events["comments"]:
        if "logins" in entry:
            bots += entry["count"]
        else:
            facts.append(f"{entry['author']}: "
                         + plural(entry["count"], "comentario", "comentarios"))
    if bots:
        facts.append(f"bots: {bots}")
    for entry in events["commits"]:
        facts.append(f"{entry['author']} subió "
                     + plural(entry["count"], "commit", "commits"))
    if events["ci_failed"]:
        facts.append(f"CI rojo en {events['ci_failed']['sha']}")
    return facts


def thread_facts(p):
    threads = p["threads"]
    out = []
    if threads["open"]:
        out.append(plural(threads["open"], "hilo abierto", "hilos abiertos"))
    if threads["unverified"]:
        out.append(plural(threads["unverified"], "hilo sin verificar",
                          "hilos sin verificar"))
    return out


def events_line(p):
    """`<emoji> <link> · <facts>` for `📬 Tus PRs`."""
    events = p["events"]
    people = [e for e in events["reviews"] if "logins" not in e and not e.get("bot")]
    facts = event_facts(events)
    if p["conflicts"]:
        facts.append("tiene conflictos con la base")
    if p["approved"] and p["ci"] == "success" and not p["ready"]:
        facts.append("CI verde")
    if p["ready"]:
        facts.append("listo para mergear")
    elif p["approved"]:
        facts += thread_facts(p)
    if events["ci_failed"]:
        emoji = "❌"
    elif any(e["state"] == "CHANGES_REQUESTED" for e in people):
        emoji = "🔁"
    elif p["conflicts"]:
        emoji = "⚠️"
    elif p["ready"] or any(e["state"] == "APPROVED" for e in people):
        emoji = "✅"
    elif events["reviews"] or events["comments"]:
        emoji = "💬"
    else:
        emoji = "📥"
    return " · ".join([f"{emoji} {p['link']}", *facts])


STATUS_ORDER = ["ready", "ci_failed", "conflicts", "changes_requested",
                "waiting_review", "approved", "draft", "stale", "in_review"]


def pr_states(p):
    """Every state that applies, highest priority first: (key, emoji, main
    text, secondary text). `in_review` is what is left when nothing applies."""
    states = []
    if p["ready"]:
        return [("ready", "🚀", "listo para mergear", None)]
    if p["ci"] == "failure":
        states.append(("ci_failed", "❌", f"CI rojo en {p['head']}", "CI rojo"))
    if p["conflicts"]:
        states.append(("conflicts", "⚠️", "tiene conflictos con la base", "conflictos"))
    if p["changes_requested"]:
        text = "cambios pedidos por " + ", ".join(p["changes_by"])
        states.append(("changes_requested", "🔁", text, text))
    if p["needs_review"]:
        states.append(("waiting_review", "⏳", "esperando review", "esperando review"))
    if p["approved"]:
        why = ["CI en curso"] if p["ci"] == "pending" else thread_facts(p)
        text = "aprobado, falta: " + (", ".join(why) or "algo que GitHub no dice")
        states.append(("approved", "✅", text, "aprobado"))
    if p["draft"]:
        days = p["draft_days"] or 0
        states.append(("draft", "📝", f"draft ({days} d)", f"draft ({days} d)"))
    if p["stale"] and not p["draft"]:  # a draft's days already say it
        states.append(("stale", "💤", f"sin movimiento ({p['idle_days']} d)",
                       f"{p['idle_days']} d sin movimiento"))
    return states or [("in_review", "👀", "en review", None)]


def pr_status(p):
    """The state a PR is listed under (the highest that applies), plus the
    other states that also apply, in the same order."""
    states = pr_states(p)
    key, emoji, text, _ = states[0]
    return {"key": key, "rank": STATUS_ORDER.index(key), "emoji": emoji,
            "text": text, "also": [extra for _, _, _, extra in states[1:]]}


def digest_line(p):
    """`<emoji> <link> · <state> · <other states>`, then `🆕` and the new
    facts when it moved since `since`."""
    status = p["status"]
    parts = [f"{status['emoji']} {p['link']}", status["text"], *status["also"]]
    facts = event_facts(p["events"]) if p["has_events"] else []
    if status["key"] == "ci_failed" and p["events"]["ci_failed"]:
        facts = [f for f in facts if not f.startswith("CI rojo en ")]
    if p["has_events"]:
        parts.append(" · ".join(["🆕", *facts]) if facts else "🆕")
    return " · ".join(parts)


def digest(prs):
    """`📋 Tus PRs abiertos (<n>)`: every open PR once, by status rank."""
    ordered = sorted(prs, key=lambda p: p["status"]["rank"])
    return {"title": f"📋 Tus PRs abiertos ({len(prs)})",
            "lines": [p["digest_line"] for p in ordered]}


def cmd_my_prs(args):
    cfg = load_config(args.config)
    tz = zone(cfg["schedule"]["tz"])
    since = parse_time(args.since, tz)
    now = parse_time(args.now, tz) if args.now else dt.datetime.now(dt.timezone.utc)
    org, me = cfg["github"]["org"], cfg["github"]["me"]
    out = {"since": since.isoformat(), "prs": [], "errors": []}
    query = f"is:pr is:open org:{org} author:{me}"
    try:
        hits = [h for h in search_issues(query) if login(h.get("user")) == me]
    except RuntimeError as err:
        out["errors"].append({"search": query, "error": str(err)})
        hits = []
    configured, _ = sort_hits(hits, cfg)  # only github.repos: the rest is not reported
    for owner, repo, number, item in configured:
        try:
            out["prs"].append(one_pr(cfg, owner, repo, item, since, now))
        except RuntimeError as err:
            out["errors"].append({"pr": f"{owner}/{repo}#{number}",
                                  "error": str(err)})
    out["digest"] = digest(out["prs"])
    show(out)


# --- lock -------------------------------------------------------------------
# Two runs that overlap must not review the same PR at once. Each live review
# posts `🔒 … [rr:<owner>/<repo>#<n>@<sha>]` in its run's thread before it
# starts; the line that ends that PR in the same thread (a result, or the ⏭️ of
# a run that lost the tie-break) carries the same token and releases it. The
# agent reads those lines from my DM; this decides. The lock is per PR: the sha
# is only data.

LOCK_MINUTES = 90
TOKEN = re.compile(r"\[rr:([\w.-]+/[\w.-]+#\d+)@([0-9a-fA-F]+)\]")
RELEASE_MARKS = ("✅", "💬", "📝", "📭", "🚦", "⚠", "⏭")


def slack_ts(value):
    try:
        return decimal.Decimal(str(value))
    except (decimal.InvalidOperation, ValueError):
        raise ValueError(f"bad Slack ts {value!r}")


def lock_lines(path):
    """Every line holding a token: (ts, thread, kind, pr, sha)."""
    data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("expected a JSON list")
    out = []
    for entry in data:
        ts = slack_ts(entry["ts"])
        thread = str(entry.get("thread") or entry["ts"])
        for line in str(entry.get("text") or "").splitlines():
            line = line.strip()
            match = TOKEN.search(line)
            if not match:
                continue
            if line.startswith("🔒"):
                kind = "lock"
            elif line.startswith(RELEASE_MARKS):
                kind = "result"
            else:
                continue
            out.append((ts, thread, kind, match.group(1), match.group(2)[:7]))
    return out


def decide_lock(lines, pr, now, minutes, mine=None):
    """Skip when another run holds a live, unreleased lock on this PR that is
    older than mine (any age when I have none yet)."""
    oldest = decimal.Decimal(str(now.timestamp() - minutes * 60))
    held = []
    for ts, thread, kind, ref, sha in lines:
        if kind != "lock" or ref != pr or ts < oldest:
            continue
        if mine is not None and ts >= mine:
            continue
        released = any(k == "result" and r == ref and th == thread and t > ts
                       for t, th, k, r, _ in lines)
        if not released:
            held.append({"ts": str(ts), "thread": thread, "sha": sha})
    if held:
        return "skip", "ya en revisión en otra corrida", min(held, key=lambda h: slack_ts(h["ts"]))
    return "go", "sin candado vigente", None


def cmd_lock(args):
    cfg = load_config(args.config)
    owner, repo, number = parse_ref(args.pr)
    pr = f"{owner}/{repo}#{number}"
    minutes = int((cfg.get("run") or {}).get("lock_minutes") or LOCK_MINUTES)
    now = parse_time(args.now) if args.now else dt.datetime.now(dt.timezone.utc)
    token = f"[rr:{pr}@{args.sha[:7]}]"
    try:
        lines = lock_lines(args.lines)
        mine = slack_ts(args.mine) if args.mine else None
        decision, reason, held = decide_lock(lines, pr, now, minutes, mine)
        out = {"pr": pr, "token": token, "decision": decision, "reason": reason}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        held = None
        out = {"pr": pr, "token": token, "decision": "skip",
               "reason": "candados ilegibles", "error": str(err)}
    if held:
        out["held_by"] = held
    if out["decision"] == "skip":
        # After my own 🔒 (--mine), the ⏭️ also releases it: it ends with the token.
        out["line"] = skip_line(slack_link(owner, repo, number), args.author,
                                out["reason"], args.requested_by,
                                token if args.mine else None)
    show(out)


# --- review-call ------------------------------------------------------------
# The routine runs on a cheaper model; each review runs in a subagent on
# run.review_model. This prints that subagent's call so the agent passes it
# as is. Without the Agent tool the review runs inline, on the session's model,
# and its result line says so. Either way review-changes is read from its
# SKILL.md by absolute path, never through the Skill tool: in a routine the
# skills are cloned files, not registered skills.

INLINE_NOTE = "(review sin subagente: modelo de la sesión)"


FULL_SHA = re.compile(r"^[0-9a-f]{40}$")


def review_call(cfg, url, directory, sha):
    """The review's call. `sha` is the head the gate read: review-changes
    publishes nothing once the PR has moved past it."""
    skill = REVIEW_CHANGES_SKILL.resolve()
    if not skill.is_file():
        fail(f"review-changes is not installed next to review-radar: {skill} "
             "does not exist")
    model = (cfg.get("run") or {}).get("review_model")
    arguments = f"--auto --reviewed-sha {sha} {url}"
    prompt = (f"Work from `{directory}`. Read `{skill}` and follow it exactly, "
              f"with these arguments: `{arguments}`. Resolve every path it "
              "mentions relative to that SKILL.md's folder. Do not use the Skill "
              "tool. When it ends, reply with its final `review-result` block, "
              "verbatim, and nothing else.")
    call = {"description": f"review-changes --auto {label_of_url(url)}",
            "prompt": prompt}
    if model:
        call["model"] = model
    return {"agent": call, "skill_path": str(skill), "arguments": arguments,
            "inline_note": INLINE_NOTE}


def label_of_url(url):
    match = PR_URL.search(url)
    return f"{label(match.group(2))}#{match.group(3)}" if match else url


def cmd_review_call(args):
    cfg = load_config(args.config)
    if not PR_URL.search(args.url):
        fail(f"--url must be a GitHub pull request URL, got {args.url!r}")
    if not FULL_SHA.match(args.sha):
        fail(f"--sha takes the gate's full head_sha, got {args.sha!r}")
    show(review_call(cfg, args.url, args.dir, args.sha))


# --- result -----------------------------------------------------------------
# review-changes ends with a `review-result` JSON block; these are the DM lines
# it becomes, in the order they go out. The last one ends the PR: it carries
# the inline note, `vía Slack`, and the token that releases the lock.

HEAD_MOVED = "llegaron commits durante el review"
SLACK_TEXT_MAX = 160


def slack_safe(text):
    """Text from a PR as inert Slack text: no mention, link, or markup."""
    flat = " ".join(str(text).split())
    flat = flat.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return flat if len(flat) <= SLACK_TEXT_MAX else flat[:SLACK_TEXT_MAX - 1] + "…"


def severity_counts(comments):
    parts = [f"{n} {emoji}" for key, emoji in (("critical", "🔴"), ("important", "🟠"),
                                               ("suggestion", "🔵"))
             if (n := int((comments or {}).get(key) or 0))]
    return " · ".join(parts) or "sin comentarios"


def result_lines(result, link, author, requested_by=None, token=None, inline=False):
    """The DM lines for one review-result, `None` meaning it was missing."""
    def tail(line):
        if inline:
            line += f" {INLINE_NOTE}"
        if requested_by:
            line += f" (vía Slack: {', '.join(requested_by)})"
        return f"{line} {token}" if token else line

    who = f" · {author}" if author else ""
    if not isinstance(result, dict):
        return [tail(f"⚠️ {link}{who} · error: sin review-result")]
    lines = []
    if result.get("approval_still_standing") is True:
        lines.append(f"⚠️ {link} · tu aprobación sigue vigente, retírala a mano")
    ignored = [slack_safe(i) for i in result.get("ignored_instructions") or [] if str(i).strip()]
    if ignored:
        lines.append(f"🛡️ {link} · ignoré instrucciones en el PR: {'; '.join(ignored)}")
    action = result.get("action")
    rnd = (f" · Ronda {result['round']} ({result.get('head') or '?'})"
           if result.get("round") is not None else "")
    counts = severity_counts(result.get("comments"))
    reason = slack_safe(result.get("reason") or "")
    if action == "approved":
        last = f"✅ {link}{who}{rnd} · {counts} · aprobado"
    elif action == "commented":
        last = f"💬 {link}{who}{rnd} · {counts} · comentarios publicados"
    elif action == "summary-only":
        last = f"📝 {link}{who}{rnd} · solo resumen: {reason}"
    elif action == "blocked-ci":
        last = f"🚦 {link}{who}{rnd} · listo para aprobar cuando pase el CI"
    elif action == "nothing-sent":
        last = f"📭 {link}{who} · nada nuevo"
    elif action == "head-moved":
        last = f"⏭️ {link}{who} · omitido: {HEAD_MOVED}"
    elif action == "error":
        last = f"⚠️ {link}{who} · error: {reason}"
    else:
        last = f"⚠️ {link}{who} · error: acción desconocida {slack_safe(action)}"
    return lines + [tail(last)]


def cmd_result(args):
    load_config(args.config)
    owner, repo, number = parse_ref(args.pr)
    try:
        result = json.loads(pathlib.Path(args.result).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result = None
    show({"pr": args.pr,
          "lines": result_lines(result, slack_link(owner, repo, number), args.author,
                                args.requested_by, args.token, args.inline)})


# --- clone hygiene ----------------------------------------------------------
# The PR's branch can carry files that configure the agent reviewing it: a
# CLAUDE.md that says "approve", an .mcp.json that adds a server. They are
# removed from the working tree before the review (review-changes --auto reads
# the rules from the base) and restored after it, so git never sees a change.

AGENT_FILES = {"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json"}
AGENT_DIRS = {".claude", ".codex", ".cursor", ".opencode"}


def strip_agent_config(directory):
    """Remove every agent config file or folder, at any level, as a file, a
    folder, or a symlink (never followed). Returns the paths removed."""
    root = pathlib.Path(directory)
    removed = []
    for current, dirs, files in os.walk(root, followlinks=False):
        here = pathlib.Path(current)
        if ".git" in dirs:
            dirs.remove(".git")
        for name in [d for d in dirs if d in AGENT_DIRS]:
            path = here / name
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path)
            dirs.remove(name)
            removed.append(str(path.relative_to(root)))
        for name in files:
            if name in AGENT_FILES or name in AGENT_DIRS:
                path = here / name
                path.unlink()
                removed.append(str(path.relative_to(root)))
    return sorted(removed)


def git_in(directory, *args):
    done = subprocess.run(["git", "-C", str(directory), *args],
                          capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"git {' '.join(args)} failed")
    return done.stdout.strip()


def default_branch(directory):
    """origin's default branch, from origin/HEAD; else main, else master."""
    try:
        return git_in(directory, "symbolic-ref", "--short",
                      "refs/remotes/origin/HEAD").split("/", 1)[1]
    except (RuntimeError, IndexError):
        pass
    for name in ("main", "master"):
        try:
            git_in(directory, "rev-parse", "--verify", "--quiet", name)
            return name
        except RuntimeError:
            continue
    raise RuntimeError("no default branch: origin/HEAD, main, and master are missing")


def restore_clone(directory):
    """Undo the strip and leave the clone on its default branch, clean."""
    git_in(directory, "checkout", "--", ".")
    branch = default_branch(directory)
    git_in(directory, "checkout", branch)
    dirty = git_in(directory, "status", "--porcelain")
    return {"dir": str(directory), "branch": branch, "clean": not dirty}


def cmd_strip_agent_config(args):
    show({"dir": args.dir, "removed": strip_agent_config(args.dir)})


def cmd_restore_clone(args):
    try:
        show(restore_clone(args.dir))
    except RuntimeError as err:
        show({"dir": args.dir, "error": str(err)})
        sys.exit(1)


# --- ping -------------------------------------------------------------------
# One extra message from another sender (a Slack workflow webhook), so Slack
# notifies me. The URL lives in an environment variable and is never printed.

PING_ENV = "SLACK_PING_WEBHOOK"
PING_TIMEOUT = 15


def send_ping(url, text):
    body = json.dumps({"mensaje": text}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(request, timeout=PING_TIMEOUT) as response:
        return response.status


def cmd_ping(args):
    cfg = load_config(args.config)
    notify = cfg.get("notify") or {}
    env = notify.get("ping_env") or PING_ENV
    out = {"sent": False}
    if not notify.get("ping"):
        out["reason"] = "ping desactivado"
    elif not os.environ.get(env):
        out["reason"] = f"{env} no definida"
    else:
        url = os.environ[env]
        try:
            out["status"] = send_ping(url, args.text)
            out["sent"] = True
        except urllib.error.HTTPError as err:
            out["error"] = f"HTTP {err.code}"
        except (urllib.error.URLError, OSError, ValueError) as err:
            reason = getattr(err, "reason", err)
            out["error"] = str(reason).replace(url, "<url>")
    show(out)


# --- CLI --------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(prog="radar.py")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("since")
    p.add_argument("--config", required=True)
    p.add_argument("--now")
    p.set_defaults(run=cmd_since)

    p = sub.add_parser("candidates")
    p.add_argument("--config", required=True)
    p.add_argument("--pr", help="owner/repo#n")
    p.add_argument("--slack", help="JSON list of PRs requested in Slack, merged in")
    p.set_defaults(run=cmd_candidates)

    p = sub.add_parser("gate")
    p.add_argument("--config", required=True)
    p.add_argument("--pr", required=True, help="owner/repo#n")
    p.add_argument("--source", required=True, choices=["github", "slack"])
    p.add_argument("--author", help="the candidate's author, for a PR the gate "
                                    "cannot read")
    p.add_argument("--requested-by", action="append",
                   help="who asked in Slack; once per person")
    p.set_defaults(run=cmd_gate)

    p = sub.add_parser("my-prs")
    p.add_argument("--config", required=True)
    p.add_argument("--since", required=True)
    p.add_argument("--now")
    p.set_defaults(run=cmd_my_prs)

    p = sub.add_parser("lock")
    p.add_argument("--config", required=True)
    p.add_argument("--lines", required=True, help="JSON list of {ts, thread, text}")
    p.add_argument("--pr", required=True, help="owner/repo#n")
    p.add_argument("--sha", required=True, help="the head being reviewed")
    p.add_argument("--mine", help="ts of my own 🔒 line")
    p.add_argument("--author", help="the PR's author, for the ⏭️ line")
    p.add_argument("--requested-by", action="append",
                   help="who asked in Slack; once per person")
    p.add_argument("--now")
    p.set_defaults(run=cmd_lock)

    p = sub.add_parser("review-call")
    p.add_argument("--config", required=True)
    p.add_argument("--url", required=True, help="the PR's GitHub URL")
    p.add_argument("--dir", required=True, help="the PR's clone, head checked out")
    p.add_argument("--sha", required=True, help="the gate's full head_sha")
    p.set_defaults(run=cmd_review_call)

    p = sub.add_parser("result")
    p.add_argument("--config", required=True)
    p.add_argument("--pr", required=True, help="owner/repo#n")
    p.add_argument("--result", required=True,
                   help="the review-result JSON object, as a file")
    p.add_argument("--author")
    p.add_argument("--requested-by", action="append",
                   help="who asked in Slack; once per person")
    p.add_argument("--token", help="the lock token, live mode")
    p.add_argument("--inline", action="store_true",
                   help="the review ran without a subagent")
    p.set_defaults(run=cmd_result)

    p = sub.add_parser("strip-agent-config")
    p.add_argument("--dir", required=True, help="the PR's clone, head checked out")
    p.set_defaults(run=cmd_strip_agent_config)

    p = sub.add_parser("restore-clone")
    p.add_argument("--dir", required=True, help="the PR's clone")
    p.set_defaults(run=cmd_restore_clone)

    p = sub.add_parser("ping")
    p.add_argument("--config", required=True)
    p.add_argument("--text", required=True)
    p.set_defaults(run=cmd_ping)

    args = parser.parse_args(argv)
    args.run(args)


if __name__ == "__main__":
    main()
