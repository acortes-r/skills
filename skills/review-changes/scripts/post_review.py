#!/usr/bin/env python3
"""Publish one round of review findings as ONE GitHub review.

Invariants enforced here rather than left to the caller:

  * The review event is COMMENT, or APPROVE when --approve is passed for a diff
    the caller has already classified as approvable. REQUEST_CHANGES cannot be
    produced by this script at all.
  * --approve carries only 🔵 findings, and no pending threads. A 🔴, a 🟠, or
    a pending thread is refused, so an approval can never go out alongside
    something that contradicts it. With nothing at all to say it carries no
    body either, except with --auto, where it always carries its round line.
  * --approve reads the PR itself and refuses while anyone's review thread is
    open and not outdated, while a person's latest verdict is
    CHANGES_REQUESTED, or while thread resolution is unknown. `blockers`
    prints the `pendientes` lines for the summary-only round that goes out
    instead.
  * --approve reads the CI of the reviewed commit (check runs and commit
    statuses), each check by its latest run that was neither cancelled nor
    skipped (a check whose runs were all cancelled is pending). Only the
    checks the base branch requires gate it: the union of its rulesets'
    `required_status_checks` and its classic protection's contexts. A
    required check missing on the commit is pending; no required checks means
    the CI never gates. When neither source can be read, every check gates
    it, and the output says so. A non-required check that failed only adds
    `ℹ️ CI: falla … (no requeridos)` to the round.
    While a gating check failed or has not finished, it does not approve:
    the round goes out as COMMENT, its `Para aprobar falta` list holding the
    one CI item, and the output says `approval withheld: CI <state>`. A CI that
    cannot be read withholds it too.
  * Every round that does not approve ends with `**Para aprobar falta:**`,
    one line per unmet criterion, read from the same `blockers` and CI state
    that decide an approval; a round held back only by 🔵 has none. An
    approval with a body ends `✅ CI requerido en verde · sin hilos abiertos ·
    sin cambios pedidos` (`✅ sin hilos abiertos · sin cambios pedidos` when
    the base requires no check; `✅ CI en verde · …` when that is unknown).
  * The same head commit is never approved twice, and never gets two round
    summaries.
  * Every review body opens with its round and the head commit it reviewed,
    `Ronda N (abc1234)`, so the author can tell a re-review ran and on which
    push. N is derived from the reviews already on the PR; no state
    is kept anywhere else.
  * Every inline target is validated against the diff before posting, so a
    finding anchored outside a hunk degrades into the review body instead of
    failing the whole review with a 422.
  * A finding whose path and opening text (what fails and the failing case,
    the prose before any suggestion block) were already posted is skipped, so
    retrying after a partial failure does not duplicate comments, and a
    re-review does not repost a comment whose code has since moved lines.
  * A thread is resolved only when it is still open and this account opened it
    with a severity marker.
  * A COMMENT round that publishes a 🔴 or 🟠, or goes out while an approval
    would be refused (an open thread, a standing CHANGES_REQUESTED), retracts
    this account's standing approvals once it is out: each is dismissed with a
    one-line message linking the round. A dismissal GitHub rejects (a
    protected branch, say) is not fatal: the output says `approval still
    standing`.
  * With --reviewed-sha, nothing is written unless the PR's head is still that
    commit: the head is read over REST right before every write (the round, the
    approval, each reply, each resolution), and a moved head stops the run with
    exit 5 and `head moved: <old> → <new>`. The review's `commit_id` is always
    --reviewed-sha, never the head read at publish time. --auto requires it.

Usage:
    post_review.py --repo owner/name --pr 123 [--reviewed-sha <sha>] \
        [--findings findings.json] [--replies replies.json] \
        [--summary summary.json] [--resolve resolve.json] [--dry-run]
    post_review.py --repo owner/name --pr 123 --approve \
        [--auto --reviewed-sha <sha>] \
        [--notes notes.json | --findings findings.json] [--replies replies.json] \
        [--summary summary.json] [--resolve resolve.json]

findings.json is a JSON array:
    [{"path": "app/x.rb", "line": 42, "side": "RIGHT", "body": "...",
      "summary": "..."}]
`side` defaults to RIGHT. Omit `line` for a finding with no single-line anchor.
`summary` is the one-line gist listed under Nuevos in the round body; it
defaults to the body's first line.

replies.json answers questions the author asked on our own earlier threads:
    [{"in_reply_to": 123456789, "body": "..."}]
`in_reply_to` is the id of the comment being answered. A reply whose text is
already on that thread is skipped.

notes.json is a JSON array of already-formatted one-line strings, used only
with --approve:
    ["● `README.md` - el badge apunta al repo anterior."]

summary.json carries what earlier rounds left behind:
    {"resueltos": ["`app/x.rb:42` — N+1 al listar asientos"],
     "pendientes": ["`app/y.rb:10` — redondeo con float (https://...)"],
     "parcial": "security no corrió"}
Every key is optional. `parcial` marks a round whose coverage was reduced.

resolve.json is a JSON array of review-thread node ids to resolve after the
review is published:
    ["PRRT_kwDOAbc123"]

Read-only subcommands print normalized JSON, through REST so they work in
Claude Code cloud sessions, where GraphQL answers 403:
    post_review.py pr --repo owner/name --pr 123       # metadata and file names
    post_review.py diff --repo owner/name --pr 123     # the unified diff
    post_review.py threads --repo owner/name --pr 123  # threads, reviews, PR comments
    post_review.py blockers --repo owner/name --pr 123 # what withholds an approval
`threads` tries GraphQL, takes the CCR route (`ccr/review_threads`) when the
session refuses GraphQL, and falls back to REST comments with resolution
unknown. A thread read through CCR has the id `comment:<root comment id>`, and
--resolve resolves it through `ccr/comments/<id>/resolve`.

Exit codes: 0 sent (or nothing to send), 1 refused or failed, 5 the head moved
away from --reviewed-sha.

Requires python3 and an authenticated GitHub CLI. Does not require jq.
"""

import argparse
import json
import re
import subprocess
import sys
import urllib.parse

# Blocking a merge is never this script's decision, so REQUEST_CHANGES has no
# code path. APPROVE has one, reachable only through --approve.
REVIEW_EVENT = "COMMENT"
APPROVE_EVENT = "APPROVE"

# A 🔵 is an improvement with a concrete alternative; it does not gate a merge,
# so it can ride along with an approval. 🔴 and 🟠 cannot: an approval that
# carries one would contradict itself.
SUGGESTION = "\U0001F535"
BLOCKING_MARKERS = ("\U0001F534", "\U0001F7E0")

# The round body lists findings in words: posted text allows one emoji, the
# marker on the finding itself, and the body is not a finding.
SEVERITY_WORDS = {
    "\U0001F534": "crítico",
    "\U0001F7E0": "importante",
    SUGGESTION: "sugerencia",
}

ROUND_PREFIX = "Ronda "

# How a round ends: what it lacks to be approved, or that nothing does.
GAPS_HEADING = "**Para aprobar falta:**"
APPROVED_TAIL = "sin hilos abiertos · sin cambios pedidos"
THREADS_UNKNOWN = "Estado de los hilos sin verificar"
MAX_LISTED = 5

# Check-run conclusions. Red is a failure; anything neither red nor OK
# (`stale`, a run still queued) has not finished.
CI_RED = {"failure", "timed_out", "action_required", "startup_failure"}
CI_OK = {"success", "neutral", "skipped"}
# A run with one of these is not the check's verdict: an earlier or later run
# of the same check is.
CI_IGNORED = {"cancelled", "skipped"}

# The head moved away from the commit that was reviewed. Distinct from 1 so an
# unattended caller can tell "review again" from "something broke".
HEAD_MOVED_EXIT = 5
FULL_SHA = re.compile(r"^[0-9a-f]{40}$")

HUNK = re.compile(r"^@@ .*?\+(\d+)")

THREAD_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequestReviewThread {
      isResolved
      comments(first: 1) { nodes { author { login } body } }
    }
  }
}
"""

THREADS_QUERY = """
query($owner: String!, $repo: String!, $num: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $num) {
      reviewThreads(first: 100) { nodes {
        id isResolved isOutdated path line
        comments(first: 50) { nodes {
          databaseId url author { login } body createdAt } } } }
    }
  }
}
"""

# A thread read through the CCR route has no node id. Its id is its root
# comment's, under this prefix, and it is resolved through that route too.
CCR_THREAD = "comment:"

RESOLVE_MUTATION = """
mutation($id: ID!) {
  resolveReviewThread(input: {threadId: $id}) { thread { isResolved } }
}
"""


def fail(message):
    print(f"post_review: {message}", file=sys.stderr)
    sys.exit(1)


def gh(args, stdin=None):
    """Run gh and return stdout. Raises RuntimeError with gh's own message."""
    try:
        done = subprocess.run(
            ["gh", *args],
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        fail("gh is not installed. Install GitHub CLI 2.40 or newer.")
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip() or f"gh {' '.join(args)} failed")
    return done.stdout


def graphql_blocked(err):
    """True when GraphQL is refused to this session, not merely failing.

    Claude Code cloud sessions answer every GraphQL call with HTTP 403 and
    point to REST. This is the one place that recognizes it; every GraphQL
    caller asks here before taking the CCR route.
    """
    text = str(err)
    return "403" in text and "not available from Claude Code sessions" in text


PER_PAGE = 100
MAX_PAGES = 100


def gh_pages(endpoint):
    """Every item of a paginated REST list, one `page=N` request at a time.

    Not `gh api --paginate`: it follows GitHub's `Link` header, which names the
    repository by numeric id (`repositories/<id>/...`), and the Claude Code
    cloud proxy refuses those paths with 403 from page 2 on. A page shorter
    than PER_PAGE is the last one.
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


def pull_request(repo, pr):
    """The PR's REST object. REST, so it works where GraphQL is refused."""
    return json.loads(gh(["api", f"repos/{repo}/pulls/{pr}"]) or "{}")


def pr_diff(repo, pr):
    return gh(["api", f"repos/{repo}/pulls/{pr}",
               "-H", "Accept: application/vnd.github.diff"])


def commentable_lines(patch):
    """Line numbers that can carry an inline comment, as {(path, line)}.

    Any line present in a hunk is addressable on the RIGHT side: added lines and
    context lines both. Deleted lines are not offered as targets.
    """
    targets = set()
    path = None
    line = 0
    for raw in patch.splitlines():
        if raw.startswith("+++ "):
            candidate = raw[4:].strip()
            if candidate.startswith("b/"):
                candidate = candidate[2:]
            path = None if candidate in ("/dev/null", "") else candidate
            continue
        if raw.startswith("@@"):
            found = HUNK.match(raw)
            line = int(found.group(1)) if found else 0
            continue
        if path is None or line == 0:
            continue
        if raw.startswith("+") or raw.startswith(" "):
            targets.add((path, line))
            line += 1
        # Deletions and metadata lines do not advance the new-file counter.
    return targets


def existing_comments(repo, pr):
    """Inline comments already on the PR, or None when they cannot be read."""
    try:
        return gh_pages(f"repos/{repo}/pulls/{pr}/comments")
    except RuntimeError as err:
        # Not fatal: without this the run may repost a comment, which is better
        # than refusing to publish at all. Say so plainly.
        print(f"post_review: could not read existing comments ({err}). "
              "Idempotency check skipped.", file=sys.stderr)
        return None


def first_line(body):
    lines = (body or "").splitlines()
    return lines[0] if lines else ""


def opening(body):
    """The prose before any suggestion block: what fails, then the failing case.

    Both lines are needed. A rule violation opens with the quoted rule, so two
    violations of one rule in one file differ only on the second line.
    """
    prose = []
    for line in (body or "").splitlines():
        if line.lstrip().startswith("```"):
            break
        if line.strip():
            prose.append(line.strip())
    return "\n".join(prose[:2])


def posted_signatures(comments):
    """{(path, opening)} for findings this PR already carries.

    The line number is deliberately not part of the key. Between two runs of a
    review the code moves, so the same finding comes back anchored somewhere
    else; keying on the line would let it be posted a second time.
    """
    return {(item.get("path"), opening(item.get("body")))
            for item in comments}


def replied_signatures(comments):
    """{(thread_root_id, first_body_line)} for replies already on a thread.

    GitHub reports every reply with `in_reply_to_id` set to the thread's first
    comment, which is the same id a caller passes as `in_reply_to`.
    """
    return {(item.get("in_reply_to_id"), first_line(item.get("body")))
            for item in comments if item.get("in_reply_to_id")}


def read_json(path, label):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        fail(f"{label} file not found: {path}")
    except json.JSONDecodeError as err:
        fail(f"{label} file is not valid JSON: {err}")


def load_array(path, label):
    if not path:
        return []
    data = read_json(path, label)
    if not isinstance(data, list):
        fail(f"{label} file must contain a JSON array")
    return data


def load_summary(path):
    """{"resueltos": [...], "pendientes": [...], "parcial": str} with defaults."""
    data = read_json(path, "summary") if path else {}
    if not isinstance(data, dict):
        fail("summary file must contain a JSON object")
    clean = lambda items: [str(i).strip() for i in items or [] if str(i).strip()]
    return {"resueltos": clean(data.get("resueltos")),
            "pendientes": clean(data.get("pendientes")),
            "parcial": str(data.get("parcial") or "").strip()}


def guard_head(args):
    """Stop before a write when the PR's head is no longer --reviewed-sha.

    Read over REST every time, right before the write it protects, so a push
    that lands mid-run stops whatever has not gone out yet. Fails closed: a
    head that cannot be read stops the run too. Without --reviewed-sha there is
    nothing to compare against and every write goes through.
    """
    reviewed = getattr(args, "reviewed_sha", None)
    if not reviewed:
        return
    try:
        data = pull_request(args.repo, args.pr)
        head = (data.get("head") or {}).get("sha", "")
        args.base_ref = (data.get("base") or {}).get("ref", "")
    except RuntimeError as err:
        fail(f"could not read the head commit of PR #{args.pr} ({err}). "
             "Nothing further sent.")
    if head == reviewed:
        return
    print(f"post_review: head moved: {reviewed[:7]} → {(head or '?')[:7]}",
          file=sys.stderr)
    for item in getattr(args, "published", []):
        print(f"post_review: already published before the move: {item}",
              file=sys.stderr)
    sys.exit(HEAD_MOVED_EXIT)


def reviewed_head(args):
    """The commit this round is about: --reviewed-sha, else the current head."""
    if args.reviewed_sha:
        guard_head(args)
        return args.reviewed_sha
    try:
        data = pull_request(args.repo, args.pr)
    except RuntimeError as err:
        fail(f"could not read the head commit of PR #{args.pr} in {args.repo}: {err}")
    args.base_ref = (data.get("base") or {}).get("ref", "")
    return (data.get("head") or {}).get("sha", "")


def viewer_login():
    """The login this run publishes as, or "" when it cannot be read."""
    try:
        return gh(["api", "user", "--jq", ".login"]).strip()
    except RuntimeError:
        return ""


def authenticated_login():
    """Our login, read with a real API call; fatal when it cannot be read.

    Not `gh auth status`: in cloud sessions gh talks through a proxy token,
    `gh api` works, and `gh auth status` still calls the token invalid.
    """
    login = viewer_login()
    if not login:
        fail("gh is not authenticated: `gh api user` failed. Run: gh auth login")
    return login


def all_reviews(repo, pr):
    """Every review on the PR, by anyone. Fatal when unreadable."""
    try:
        return gh_pages(f"repos/{repo}/pulls/{pr}/reviews")
    except RuntimeError as err:
        fail(f"could not read existing reviews ({err}). Nothing sent.")


def our_reviews(repo, pr, login, reviews=None):
    """Reviews this account already left on the PR.

    Fatal when unreadable, and fatal without our login: without them the round
    number counts other reviewers' reviews and their approval passes for ours,
    neither of which can be taken back.
    """
    if not login:
        fail("could not read the login this run publishes as. Nothing sent.")
    if reviews is None:
        reviews = all_reviews(repo, pr)
    return [item for item in reviews
            if (item.get("user") or {}).get("login") == login]


def is_round(review):
    """A review that counts as a round: it says something, or it approved.

    Answering on a thread makes GitHub create an empty COMMENTED review; that
    is a reply, not a round.
    """
    return bool((review.get("body") or "").strip()) or review.get("state") == "APPROVED"


def next_round(reviews):
    return sum(1 for review in reviews if is_round(review)) + 1


def already_approved(reviews, sha):
    """True when this account already approved this exact head commit."""
    return any(review.get("state") == "APPROVED"
               and (not sha or review.get("commit_id") == sha)
               for review in reviews)


def round_at_head(reviews, sha):
    """True when a round summary already went out at this exact head commit."""
    return any(review.get("commit_id") == sha and is_round(review)
               for review in reviews if sha)


def in_words(text, body):
    """`text` led by the finding's severity in words instead of its marker."""
    for marker, word in SEVERITY_WORDS.items():
        if text.startswith(marker):
            return f"{word}: {text[len(marker):].strip()}"
    for marker, word in SEVERITY_WORDS.items():
        if body.lstrip().startswith(marker):
            return f"{word}: {text}"
    return text


def gist(finding):
    """One line for Nuevos: severity in words, then what fails."""
    body = finding.get("body") or ""
    return in_words((finding.get("summary") or first_line(body)).strip(), body)


def anchor(path, line):
    return f"`{path}:{line}`" if line is not None else f"`{path}`"


def round_body(number, new_lines, summary, notes=None, approving=False, sha="",
               auto=False, gaps=None, ci=None):
    """The round's review body, or "" when an approval has nothing to say.

    The heading names the head commit reviewed, short and bare so GitHub links
    it, so the author can tell which push a round looked at.

    Sections with nothing in them are left out. An approval with nothing new,
    nothing resolved and no notes goes in bare: the green check already says
    the code was reviewed. Under --auto it never does: `Ronda N (sha). Sin
    comentarios nuevos.` at least, so an unattended approval shows it was a
    round of this skill.

    `gaps` are the `approval_gaps` lines of a round that does not approve;
    an approval ends with `approved_line(ci)` instead. `ci` is `ci_state`'s
    result; its non-required failures add an `ℹ️ CI` line, approval or not.
    """
    resolved, pending = summary["resueltos"], summary["pendientes"]
    info = (ci or {}).get("info") or []
    bare = approving and not new_lines and not resolved and not notes and not info
    if bare and not auto:
        return ""

    qualifiers = [sha[:7]] if sha else []
    if summary["parcial"]:
        qualifiers.append(f"revisión parcial: {summary['parcial']}")
    heading = f"{ROUND_PREFIX}{number}"
    if qualifiers:
        heading += f" ({', '.join(qualifiers)})"

    if notes:
        plural = "notas" if len(notes) != 1 else "nota"
        status = f"Solo documentación. {len(notes)} {plural}, ninguna bloquea."
    elif new_lines:
        plural = "comentarios nuevos" if len(new_lines) != 1 else "comentario nuevo"
        heavy = blocking_count(new_lines)
        if heavy:
            status = (f"{len(new_lines)} {plural}, {heavy} "
                      f"{'importantes' if heavy != 1 else 'importante'}.")
        else:
            status = f"{len(new_lines)} {plural}, ninguno bloquea el merge."
    elif resolved or pending or bare:
        status = "Sin comentarios nuevos."
    else:
        status = "Sin comentarios."

    parts = [f"{heading}. {status}"]
    if notes:
        parts.append("\n".join(notes))
    for title, items in (("Nuevos", new_lines),
                         ("Resueltos desde la ronda anterior", resolved),
                         ("Pendientes", pending)):
        if items:
            parts.append(f"{title}:\n" + "\n".join(f"- {item}" for item in items))
    if info:
        parts.append("ℹ️ CI: falla " + capped([f"`{name}`" for name in info])
                     + " (no requeridos)")
    if approving:
        parts.append(approved_line(ci))
    elif gaps:
        parts.append(f"{GAPS_HEADING}\n" + "\n".join(f"- {gap}" for gap in gaps))
    return "\n\n".join(parts)


def approved_line(ci):
    """The line an approval ends with, naming only the CI that gated it."""
    required = (ci or {}).get("required")
    if required is None:
        return f"✅ CI en verde · {APPROVED_TAIL}"
    if required:
        return f"✅ CI requerido en verde · {APPROVED_TAIL}"
    return f"✅ {APPROVED_TAIL}"


def blocking_count(new_lines):
    """How many Nuevos lines are 🔴 or 🟠: `gist` leads them with the word."""
    heavy = tuple(f"{SEVERITY_WORDS[m]}:" for m in BLOCKING_MARKERS)
    return sum(1 for line in new_lines
               if line.partition(" — ")[2].startswith(heavy))


def capped(items, total=None):
    """The first MAX_LISTED items, in order, then ` +N más` for the rest."""
    total = len(items) if total is None else total
    shown = ", ".join(items[:MAX_LISTED])
    rest = total - min(len(items), MAX_LISTED)
    return f"{shown} +{rest} más" if rest > 0 else shown


def approval_gaps(new_lines, ci, blockers):
    """What this round still lacks to be approved, one line per criterion.

    Read from the same CI state and `blockers` that decide an approval, in a
    fixed order. `blockers` None means the PR's threads could not be read.
    A 🔵 is never a gap.
    """
    gaps = []
    heavy = blocking_count(new_lines)
    if heavy:
        word = ("comentarios críticos/importantes" if heavy != 1
                else "comentario crítico/importante")
        gaps.append(f"Resolver {heavy} {word} de esta ronda")
    if ci["state"] != "success":
        if ci["names"] == [CI_UNREADABLE]:
            gaps.append(f"{CI_WAIT}: {CI_UNREADABLE}")
        else:
            verb = "falla" if ci["state"] == "failure" else "sigue corriendo"
            gaps.append(f"{CI_WAIT}: {verb} "
                        + capped([f"`{name}`" for name in ci["names"]]))
    if blockers is None:
        gaps.append(THREADS_UNKNOWN)
        return gaps
    if blockers["openThreads"]:
        word = "hilos abiertos" if blockers["openThreads"] != 1 else "hilo abierto"
        gaps.append(f"{blockers['openThreads']} {word}: " + capped(
            [f"`{t['author']}` ({t['link']})" for t in blockers["open"]],
            blockers["openThreads"]))
    if blockers["changesRequested"]:
        gaps.append("Cambios pedidos por "
                    + ", ".join(f"@{who}" for who in blockers["changesRequested"])
                    + " sin atender")
    if blockers["resolution"] == "unknown":
        gaps.append(THREADS_UNKNOWN)
    return gaps


def reject_blocking_findings(findings):
    """Refuse to approve alongside anything heavier than a suggestion."""
    for finding in findings:
        body = (finding.get("body") or "").lstrip()
        if body.startswith(BLOCKING_MARKERS):
            fail(f"--approve carries only {SUGGESTION} findings. "
                 f"{finding.get('path')} opens with a blocking severity.")
        if not body.startswith(SUGGESTION):
            fail(f"--approve carries only {SUGGESTION} findings. "
                 f"{finding.get('path')} has no severity marker.")


def split_findings(findings, targets, posted):
    """(inline comments, Nuevos lines, already-posted count)."""
    inline, new_lines, skipped = [], [], 0
    for finding in findings:
        path = finding.get("path")
        body = (finding.get("body") or "").strip()
        line = finding.get("line")
        if not path or not body:
            print("post_review: skipping a finding with no path or no body",
                  file=sys.stderr)
            continue
        if (path, opening(body)) in posted:
            skipped += 1
            continue
        if line is not None and (path, int(line)) in targets:
            inline.append({"path": path, "line": int(line),
                           "side": finding.get("side") or "RIGHT",
                           "body": body})
            new_lines.append(f"{anchor(path, line)} — {gist(finding)}")
        else:
            # No hunk to hang it on: the whole finding lives in the body.
            flat = in_words(" ".join(body.split()), body)
            new_lines.append(f"{anchor(path, line)} — {flat} "
                             "(fuera de las líneas del diff)")
    return inline, new_lines, skipped


def unsent_replies(replies, replied):
    """(replies not yet on their thread, already-posted count)."""
    pending, skipped = [], 0
    for reply in replies:
        target = reply.get("in_reply_to")
        body = (reply.get("body") or "").strip()
        if not target or not body:
            print("post_review: skipping a reply with no in_reply_to or no body",
                  file=sys.stderr)
            continue
        if (target, first_line(body)) in replied:
            skipped += 1
            continue
        pending.append({"in_reply_to": target, "body": body})
    return pending, skipped


def send_replies(args, pending):
    """Post each reply on its thread. Returns how many failed."""
    failed = 0
    for reply in pending:
        guard_head(args)
        endpoint = (f"repos/{args.repo}/pulls/{args.pr}/comments/"
                    f"{reply['in_reply_to']}/replies")
        try:
            gh(["api", endpoint, "--input", "-"],
               stdin=json.dumps({"body": reply["body"]}))
            args.published.append(f"reply to comment {reply['in_reply_to']}")
        except RuntimeError as err:
            failed += 1
            print(f"post_review: reply to comment {reply['in_reply_to']} "
                  f"was rejected.\n{err}", file=sys.stderr)
    return failed


def rest_comment(item):
    return {"id": item.get("id"),
            "author": (item.get("user") or {}).get("login"),
            "body": item.get("body") or "",
            "createdAt": item.get("created_at"),
            "url": item.get("html_url")}


def graphql_threads(repo, pr):
    owner, name = repo.split("/", 1)
    raw = gh(["api", "graphql", "-f", f"query={THREADS_QUERY}",
              "-F", f"owner={owner}", "-F", f"repo={name}", "-F", f"num={pr}"])
    pull = (((json.loads(raw or "{}").get("data") or {}).get("repository") or {})
            .get("pullRequest") or {})
    threads = []
    for node in (pull.get("reviewThreads") or {}).get("nodes") or []:
        threads.append({
            "id": node.get("id"),
            "isResolved": bool(node.get("isResolved")),
            "isOutdated": bool(node.get("isOutdated")),
            "path": node.get("path"),
            "line": node.get("line"),
            "comments": [{"id": c.get("databaseId"),
                          "author": (c.get("author") or {}).get("login"),
                          "body": c.get("body") or "",
                          "createdAt": c.get("createdAt"),
                          "url": c.get("url")}
                         for c in (node.get("comments") or {}).get("nodes") or []],
        })
    return threads


def normalize_ccr(raw_threads, rest_comments):
    """CCR threads in the shape the GraphQL query yields.

    `ccr/review_threads` answers
        [{"resolved": bool, "outdated": bool, "path": str, "line": int|null,
          "comment_ids": [int, ...]}]
    with no node id, authors, or bodies. `comment_ids[0]` is the root and the
    rest are replies in order, so each id is filled in from the REST comments.
    The root id, prefixed with CCR_THREAD, stands in for the thread id. `line`
    is null on an outdated thread and stays null. An id REST does not return
    is dropped and reported, never fatal.
    """
    by_id = {item.get("id"): item for item in rest_comments}
    threads = []
    for raw in raw_threads:
        ids = raw.get("comment_ids") or []
        missing = [cid for cid in ids if cid not in by_id]
        if missing:
            print(f"post_review: CCR thread on {raw.get('path')} names comments "
                  f"REST does not return: {missing}. Ignored.", file=sys.stderr)
        threads.append({
            "id": f"{CCR_THREAD}{ids[0]}" if ids else None,
            "isResolved": bool(raw.get("resolved")),
            "isOutdated": bool(raw.get("outdated")),
            "path": raw.get("path"),
            "line": raw.get("line"),
            "comments": [rest_comment(by_id[cid]) for cid in ids if cid in by_id],
        })
    return threads


def rest_threads(rest_comments):
    """Threads rebuilt from REST comments: no thread id, no resolution state."""
    roots, replies = [], {}
    for item in rest_comments:
        parent = item.get("in_reply_to_id")
        if parent:
            replies.setdefault(parent, []).append(item)
        else:
            roots.append(item)
    threads = []
    for root in roots:
        chain = [root] + sorted(replies.get(root.get("id"), []),
                                key=lambda c: c.get("created_at") or "")
        threads.append({"id": None, "isResolved": False, "isOutdated": None,
                        "path": root.get("path"), "line": root.get("line"),
                        "comments": [rest_comment(c) for c in chain]})
    return threads


def read_threads(repo, pr):
    """(source, threads): GraphQL, then CCR when GraphQL is refused, then REST.

    Only the cloud-session refusal takes the CCR route. Any other GraphQL
    failure, or a CCR failure, falls to REST, where resolution is unknown.
    """
    try:
        return "graphql", graphql_threads(repo, pr)
    except RuntimeError as err:
        blocked = graphql_blocked(err)
        if not blocked:
            print(f"post_review: GraphQL failed ({err}).", file=sys.stderr)
    rest = gh_pages(f"repos/{repo}/pulls/{pr}/comments")
    if blocked:
        try:
            raw = json.loads(gh(["api", f"repos/{repo}/pulls/{pr}/ccr/review_threads"])
                             or "[]")
            return "ccr", normalize_ccr(raw, rest)
        except (RuntimeError, ValueError) as err:
            print(f"post_review: CCR review threads failed ({err}).", file=sys.stderr)
    print("post_review: resolution state unknown; every thread is treated as "
          "unresolved.", file=sys.stderr)
    return "rest", rest_threads(rest)


def ccr_thread(repo, pr, thread_id, cache):
    """The normalized CCR thread whose id is `thread_id`, or None."""
    if "threads" not in cache:
        rest = gh_pages(f"repos/{repo}/pulls/{pr}/comments")
        raw = json.loads(gh(["api", f"repos/{repo}/pulls/{pr}/ccr/review_threads"])
                         or "[]")
        cache["threads"] = {t["id"]: t for t in normalize_ccr(raw, rest)}
    return cache["threads"].get(thread_id)


def thread_root(repo, pr, thread_id, cache):
    """(isResolved, root author, root body) for one thread id.

    A CCR id reads the CCR listing; any other id is a GraphQL node.
    """
    if thread_id.startswith(CCR_THREAD):
        found = ccr_thread(repo, pr, thread_id, cache)
        if found is None:
            raise RuntimeError("not among the CCR review threads")
        root = (found["comments"] or [{}])[0]
        return found["isResolved"], root.get("author"), root.get("body") or ""
    raw = gh(["api", "graphql", "-f", f"query={THREAD_QUERY}",
              "-F", f"id={thread_id}"])
    node = (json.loads(raw or "{}").get("data") or {}).get("node") or {}
    roots = (node.get("comments") or {}).get("nodes") or [{}]
    return (node.get("isResolved"), (roots[0].get("author") or {}).get("login"),
            roots[0].get("body") or "")


def resolvable_threads(repo, pr, ids, login):
    """The subset of thread ids that are open and were opened by us."""
    keep, cache = [], {}
    for thread_id in ids:
        try:
            resolved, author, body = thread_root(repo, pr, thread_id, cache)
        except (RuntimeError, ValueError) as err:
            print(f"post_review: could not read thread {thread_id} ({err}). "
                  "Not resolving it.", file=sys.stderr)
            continue
        body = body.lstrip()
        if resolved:
            continue
        if not login or author != login or not body.startswith(tuple(SEVERITY_WORDS)):
            print(f"post_review: thread {thread_id} was not opened by this "
                  "review. Not resolving it.", file=sys.stderr)
            continue
        keep.append(thread_id)
    return keep


def resolve_thread(repo, pr, thread_id):
    """GraphQL for a node id; the CCR route for a CCR id."""
    if thread_id.startswith(CCR_THREAD):
        comment_id = thread_id[len(CCR_THREAD):]
        gh(["api", "-X", "POST",
            f"repos/{repo}/pulls/{pr}/ccr/comments/{comment_id}/resolve"])
        return
    gh(["api", "graphql", "-f", f"query={RESOLVE_MUTATION}",
        "-F", f"id={thread_id}"])


def resolve_threads(args, ids):
    """Resolve each thread. Returns how many failed."""
    failed = 0
    for thread_id in ids:
        guard_head(args)
        try:
            resolve_thread(args.repo, args.pr, thread_id)
            args.published.append(f"resolved thread {thread_id}")
        except RuntimeError as err:
            failed += 1
            print(f"post_review: thread {thread_id} could not be resolved.\n{err}",
                  file=sys.stderr)
    return failed


def send_review(args, payload, label):
    guard_head(args)
    try:
        response = gh(
            ["api", f"repos/{args.repo}/pulls/{args.pr}/reviews", "--input", "-"],
            stdin=json.dumps(payload),
        )
    except RuntimeError as err:
        print(f"post_review: the API rejected the {label}. Nothing was "
              f"published.\n{err}", file=sys.stderr)
        print("post_review: payload kept for inspection:", file=sys.stderr)
        print(json.dumps(payload, indent=2, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    url = json.loads(response or "{}").get("html_url", "")
    args.published.append(f"the {label}" + (f" ({url})" if url else ""))
    return url


# --- retracting our approval ----------------------------------------------


def standing_approvals(reviews):
    """Our reviews that still approve: GitHub marks a dismissed one DISMISSED."""
    return [r for r in reviews if r.get("state") == "APPROVED" and r.get("id")]


def blocking_in_round(findings, posted):
    """True when this round publishes a 🔴 or 🟠 that is not already on the PR."""
    return any((f.get("body") or "").lstrip().startswith(BLOCKING_MARKERS)
               and (f.get("path"), opening((f.get("body") or "").strip())) not in posted
               for f in findings if f.get("path"))


def retraction_reason(findings, posted, blockers):
    """Why this round retracts our approval, in words, or "" when it does not.

    `blockers` None means the PR's threads could not be read: the approval is
    left as is.
    """
    if blocking_in_round(findings, posted):
        return "encontró un problema crítico o importante"
    if blockers is None:
        return ""
    if blockers["openThreads"] or blockers["changesRequested"]:
        return "tiene pendientes que impiden aprobar"
    return ""


def dismiss_approvals(args, approvals, message):
    """Dismiss each approval. Returns the ids GitHub would not dismiss."""
    standing = []
    for review in approvals:
        guard_head(args)
        try:
            gh(["api", "-X", "PUT", f"repos/{args.repo}/pulls/{args.pr}/reviews/"
                f"{review['id']}/dismissals", "--input", "-"],
               stdin=json.dumps({"message": message, "event": "DISMISS"}))
            args.published.append(f"dismissed approval {review['id']}")
        except RuntimeError as err:
            standing.append(review["id"])
            print(f"post_review: approval still standing: review {review['id']} "
                  f"could not be dismissed.\n{err}", file=sys.stderr)
    return standing


# --- what withholds an approval -------------------------------------------


def check_runs(repo, sha):
    """Every check run on `sha`, every attempt: `check_verdicts` picks one."""
    runs = []
    for page in range(1, MAX_PAGES + 1):
        data = json.loads(gh(["api", f"repos/{repo}/commits/{sha}/check-runs"
                                     f"?filter=all&per_page={PER_PAGE}&page={page}"])
                          or "{}")
        batch = data.get("check_runs") or []
        runs.extend(batch)
        if len(batch) < PER_PAGE:
            return runs
    raise RuntimeError(f"check runs of {sha}: more than {MAX_PAGES} pages")


def run_verdict(run):
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion")
    if conclusion in CI_RED:
        return "failure"
    return "success" if conclusion in CI_OK else "pending"


def check_verdicts(runs, statuses, stamps=None):
    """{check name: success|failure|pending}, one verdict per check.

    A check run's verdict is its latest run that was neither cancelled nor
    skipped, so a cancelled re-run never hides the run that finished. A
    check whose runs were all cancelled is pending; one with only skipped
    runs is success. A commit status is already the latest per context.
    `stamps`, when given, receives when each verdict's run or status settled.
    """
    stamps = {} if stamps is None else stamps
    by_name = {}
    for run in runs:
        by_name.setdefault(run.get("name") or "?", []).append(run)
    verdicts = {}
    for name, attempts in by_name.items():
        live = [r for r in attempts if r.get("conclusion") not in CI_IGNORED]
        if live:
            latest = max(live, key=lambda r: (r.get("started_at") or "",
                                              r.get("completed_at") or "",
                                              r.get("id") or 0))
            verdicts[name] = run_verdict(latest)
            stamps[name] = latest.get("completed_at") or ""
        elif all(r.get("conclusion") == "cancelled" for r in attempts):
            verdicts[name] = "pending"
        else:
            verdicts[name] = "success"
    rank = {"success": 0, "pending": 1, "failure": 2}
    for status in statuses:
        state = status.get("state")
        verdict = ("failure" if state in ("failure", "error")
                   else "pending" if state == "pending" else "success")
        name = status.get("context") or "?"
        if rank[verdict] >= rank.get(verdicts.get(name), -1):
            verdicts[name] = verdict
            stamps[name] = status.get("updated_at") or status.get("created_at") or ""
    return verdicts


def required_checks(repo, base):
    """The checks `base` requires, or None when neither source can be read.

    The union of the branch's rulesets (`required_status_checks` rules) and
    its classic protection's required contexts. An empty set means the base
    requires none.
    """
    branch = urllib.parse.quote(base, safe="/")
    found, read = set(), False
    try:
        rules = json.loads(gh(["api", f"repos/{repo}/rules/branches/{branch}"
                                      f"?per_page={PER_PAGE}"]) or "[]")
        read = True
        for rule in rules:
            if rule.get("type") == "required_status_checks":
                found |= {c.get("context") for c in
                          (rule.get("parameters") or {}).get("required_status_checks") or []
                          if c.get("context")}
    except (RuntimeError, ValueError, AttributeError) as err:
        print(f"post_review: could not read the rulesets of {base} ({err}).",
              file=sys.stderr)
    try:
        data = json.loads(gh(["api", f"repos/{repo}/branches/{branch}"]) or "{}")
        read = True
        protection = (data.get("protection") or {}).get("required_status_checks") or {}
        found |= set(protection.get("contexts") or [])
    except (RuntimeError, ValueError, AttributeError) as err:
        print(f"post_review: could not read the protection of {base} ({err}).",
              file=sys.stderr)
    return found if read else None


def ci_state(repo, sha, base):
    """The CI of `sha` as it gates an approval on `base`.

    {"state": success|failure|pending, "names": [gating checks behind a
    failure or a wait], "info": [non-required checks that failed],
    "required": [checks base requires] or None when that is unknown,
    "failed_at": when the latest gating failure settled, or ""}.

    Only required checks gate; a required check with no run yet is pending.
    Unknown required checks: every check gates, as before, with a warning.
    A CI that cannot be read is pending, so it withholds the approval.
    """
    try:
        runs = check_runs(repo, sha)
        statuses = (json.loads(gh(["api", f"repos/{repo}/commits/{sha}/status"])
                               or "{}").get("statuses") or [])
    except (RuntimeError, ValueError) as err:
        print(f"post_review: could not read CI ({err}).", file=sys.stderr)
        return {"state": "pending", "names": [CI_UNREADABLE], "info": [],
                "required": None, "failed_at": ""}
    stamps = {}
    verdicts = check_verdicts(runs, statuses, stamps)
    required = required_checks(repo, base) if base else None
    if required is None:
        print(f"post_review: warning: could not read the checks {base or 'the base'} "
              "requires; every check gates the approval.")
        gating = verdicts
    else:
        gating = {name: verdicts.get(name, "pending") for name in required}
    info = sorted(name for name, verdict in verdicts.items()
                  if verdict == "failure" and name not in gating)
    out = {"state": "success", "names": [], "info": info,
           "required": sorted(required) if required is not None else None,
           "failed_at": max((stamps.get(n, "") for n, v in gating.items()
                             if v == "failure"), default="")}
    for state in ("failure", "pending"):
        names = sorted(name for name, verdict in gating.items() if verdict == state)
        if names:
            out.update(state=state, names=names)
            break
    return out


# The CI item of `Para aprobar falta`. review-radar retries a round whose
# only item it is (`waits_only_for_ci`).
CI_WAIT = "CI en verde"
CI_UNREADABLE = "no se pudo leer el CI"


def waits_only_for_ci(body):
    """True when a round's `Para aprobar falta` list holds the CI item alone."""
    _, found, tail = (body or "").partition(GAPS_HEADING)
    if not found:
        return False
    items = []
    for line in tail.strip().splitlines():
        if not line.startswith("- "):
            break
        items.append(line[2:])
    return len(items) == 1 and items[0].startswith(f"{CI_WAIT}:")


def is_bot_login(login, kind=None):
    return kind == "Bot" or (login or "").endswith("[bot]")


def author_line(author, links):
    """One `pendientes` line: an author and the links to what they left open."""
    return f"`{author}`: " + ", ".join(links)


def approval_blockers(repo, pr, reviews):
    """What withholds an approval, read from the PR itself.

    {"resolution": "known"|"unknown", "openThreads": n, "changesRequested":
    [logins], "open": [{author, link}], "pendientes": [lines]}. Open means not resolved and not outdated,
    whoever opened it, person or bot. A person's latest APPROVED,
    CHANGES_REQUESTED, or DISMISSED decides their verdict; a bot's never does.
    `pendientes` groups open threads by the author who opened them, with links,
    plus one line per person whose verdict is CHANGES_REQUESTED.
    """
    source, threads = read_threads(repo, pr)
    out = {"resolution": "unknown" if source == "rest" else "known",
           "openThreads": 0, "open": [], "changesRequested": [], "pendientes": []}
    if out["resolution"] == "unknown":
        out["pendientes"].append("No se pudo leer si los hilos de review están "
                                 "resueltos; la aprobación queda para una persona.")
    else:
        by_author = {}
        for item in threads:
            if item.get("isResolved") or item.get("isOutdated"):
                continue
            root = (item.get("comments") or [{}])[0]
            where = anchor(item.get("path"), item.get("line"))
            link = f"{where} ({root['url']})" if root.get("url") else where
            by_author.setdefault(root.get("author") or "?", []).append(
                (link, root.get("url") or where))
            out["openThreads"] += 1
        for author, items in sorted(by_author.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            out["pendientes"].append(author_line(author, [l for l, _ in items]))
            out["open"] += [{"author": author, "link": url} for _, url in items]
    verdicts = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        user = review.get("user") or {}
        if is_bot_login(user.get("login"), user.get("type")):
            continue
        if review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            verdicts[user.get("login")] = review
    for who, review in sorted(verdicts.items()):
        if review.get("state") == "CHANGES_REQUESTED":
            out["changesRequested"].append(who)
            link = review.get("html_url")
            out["pendientes"].append(f"`{who}` pidió cambios"
                                     + (f" ({link})" if link else ""))
    return out


def refuse_blocked_approval(blockers):
    """Fail with every reason an approval cannot go out, and the pendientes."""
    reasons = []
    if blockers["resolution"] == "unknown":
        reasons.append("thread resolution is unknown (REST without state)")
    if blockers["openThreads"]:
        reasons.append(f"{blockers['openThreads']} review thread(s) are open and "
                       "not outdated")
    if blockers["changesRequested"]:
        reasons.append("the latest review of " + ", ".join(blockers["changesRequested"])
                       + " is CHANGES_REQUESTED")
    if reasons:
        fail("--approve refuses: " + "; ".join(reasons) + ". Send a summary-only "
             "round with these under pendientes:\n"
             + json.dumps({"pendientes": blockers["pendientes"]}, ensure_ascii=False))


def run_approve(args):
    """Approve a pull request the caller has already decided is approvable.

    Two shapes. A docs-only run carries its notes as prose in the body. A run
    whose only surviving findings are suggestions carries them inline, since a
    suggestion does not gate the merge the approval just cleared.
    """
    notes = [str(n).strip() for n in load_array(args.notes, "notes")
             if str(n).strip()]
    findings = load_array(args.findings, "findings")
    replies = load_array(args.replies, "replies")
    summary = load_summary(args.summary)
    resolve = load_array(args.resolve, "resolve")
    reject_blocking_findings(findings)
    if summary["pendientes"]:
        fail("--approve refuses pending threads: an approval cannot go out "
             "while a problem is still open.")
    if summary["parcial"]:
        fail("--approve refuses a partial round: reduced coverage is approved "
             "by a human, not by this script.")

    login = authenticated_login()

    sha = reviewed_head(args)
    everyone = all_reviews(args.repo, args.pr)
    reviews = our_reviews(args.repo, args.pr, login, everyone)

    if already_approved(reviews, sha):
        print(f"post_review: PR #{args.pr} is already approved at "
              f"{sha[:7] or 'its head commit'}. Nothing sent.")
        return

    try:
        blockers = approval_blockers(args.repo, args.pr, everyone)
        refuse_blocked_approval(blockers)
    except RuntimeError as err:
        fail(f"--approve refuses: could not read the PR's threads ({err}).")

    inline, new_lines, pending_replies = [], [], []
    if findings or replies:
        comments = existing_comments(args.repo, args.pr)
        known = comments if comments is not None else []
        pending_replies, _ = unsent_replies(replies, replied_signatures(known))
    if findings:
        try:
            patch = pr_diff(args.repo, args.pr)
        except RuntimeError as err:
            fail(f"could not read the diff for PR #{args.pr} in {args.repo}: {err}")
        inline, new_lines, _ = split_findings(
            findings, commentable_lines(patch), posted_signatures(known))

    number = next_round(reviews)
    ci = ci_state(args.repo, sha, getattr(args, "base_ref", ""))
    if ci["state"] == "success":
        payload = {"event": APPROVE_EVENT}
        body = round_body(number, new_lines, summary, notes=notes, approving=True,
                          sha=sha, auto=args.auto, ci=ci)
        if body:
            payload["body"] = body
        if inline:
            payload["comments"] = inline
    elif new_lines or not round_at_head(reviews, sha):
        # Not approved yet, not refused either: the round goes out as a
        # comment, and says what the approval is waiting for.
        payload = {"event": REVIEW_EVENT,
                   "body": round_body(number, new_lines, summary, notes=notes,
                                      sha=sha, ci=ci, gaps=approval_gaps(
                                          new_lines, ci, blockers)),
                   "comments": inline}
    else:
        payload = None
    if payload is not None and sha:
        payload["commit_id"] = sha

    threads = resolvable_threads(args.repo, args.pr, resolve, login)
    counters = (f"round={number if payload else '-'} notes={len(notes)} "
                f"inline={len(inline)} degraded={len(new_lines) - len(inline)} "
                f"replies={len(pending_replies)} resolve={len(threads)} ci={ci['state']}")
    withheld = ""
    if ci["state"] != "success":
        withheld = (f"post_review: approval withheld: CI {ci['state']} "
                    f"({', '.join(ci['names'])})")
        print(withheld)

    if args.dry_run:
        if payload is None:
            print(f"post_review: dry run. A round already went out at {sha[:7]}; "
                  "no review would be created.")
        else:
            what = "approval" if payload["event"] == APPROVE_EVENT else "round"
            print(f"post_review: dry run. The {what} was NOT sent. Payload:")
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        if pending_replies:
            print("post_review: replies that would be sent first:")
            print(json.dumps(pending_replies, indent=2, ensure_ascii=False))
        if threads:
            print("post_review: threads that would be resolved:")
            print(json.dumps(threads, indent=2))
        print(f"post_review: {counters} "
              f"approve={'blocked-ci' if withheld else 'not-sent'}")
        return

    # The answer reaches the author before the approval does, so the approval
    # never reads as closing a question nobody answered.
    failed = send_replies(args, pending_replies)
    url = ""
    if payload is not None:
        url = send_review(args, payload, "approval" if not withheld else "review")
    failed += resolve_threads(args, threads)
    if payload is None:
        print(f"post_review: a round already went out at {sha[:7]} and CI is "
              f"still {ci['state']}. No review created — {counters}")
    else:
        print(f"post_review: published as {payload['event']} — {counters}")
    if url:
        print(f"post_review: {url}")
    if failed:
        print(f"post_review: {failed} reply(ies) or thread(s) failed. The "
              "review itself was published.", file=sys.stderr)
        sys.exit(1)


def show(data):
    print(json.dumps(data, indent=2, ensure_ascii=False))


def read_command(name, argv):
    """`pr`, `diff`, `threads`: read-only, REST first, JSON on stdout."""
    parser = argparse.ArgumentParser(prog=f"post_review.py {name}")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    args = parser.parse_args(argv)
    try:
        if name == "diff":
            sys.stdout.write(pr_diff(args.repo, args.pr))
        elif name == "pr":
            data = pull_request(args.repo, args.pr)
            files = gh_pages(f"repos/{args.repo}/pulls/{args.pr}/files")
            show({"number": data.get("number"), "title": data.get("title"),
                  "body": data.get("body") or "",
                  "author": (data.get("user") or {}).get("login"),
                  "authorIsBot": (data.get("user") or {}).get("type") == "Bot",
                  "draft": bool(data.get("draft")),
                  "base": (data.get("base") or {}).get("ref"),
                  "head": (data.get("head") or {}).get("ref"),
                  "headSha": (data.get("head") or {}).get("sha"),
                  "url": data.get("html_url"),
                  "files": [f.get("filename") for f in files]})
        elif name == "blockers":
            show(approval_blockers(args.repo, args.pr,
                                   gh_pages(f"repos/{args.repo}/pulls/{args.pr}/reviews")))
        else:
            source, threads = read_threads(args.repo, args.pr)
            reviews = gh_pages(f"repos/{args.repo}/pulls/{args.pr}/reviews")
            issue = gh_pages(f"repos/{args.repo}/issues/{args.pr}/comments")
            show({"source": source,
                  "resolution": "unknown" if source == "rest" else "known",
                  "threads": threads,
                  "reviews": [{"id": r.get("id"),
                               "author": (r.get("user") or {}).get("login"),
                               "state": r.get("state"), "body": r.get("body") or "",
                               "commitId": r.get("commit_id"),
                               "submittedAt": r.get("submitted_at")}
                              for r in reviews],
                  "issueComments": [rest_comment(c) for c in issue]})
    except RuntimeError as err:
        fail(f"could not read {name} for PR #{args.pr} in {args.repo}: {err}")


READ_COMMANDS = ("pr", "diff", "threads", "blockers")


def main():
    if len(sys.argv) > 1 and sys.argv[1] in READ_COMMANDS:
        read_command(sys.argv[1], sys.argv[2:])
        return
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--findings", help="JSON array file")
    parser.add_argument("--replies", help="JSON array file")
    parser.add_argument("--notes", help="JSON array of strings, with --approve")
    parser.add_argument("--summary", help="JSON object: resueltos, pendientes, parcial")
    parser.add_argument("--resolve", help="JSON array of review-thread ids")
    parser.add_argument("--approve", action="store_true",
                        help="approve a diff the caller found approvable")
    parser.add_argument("--auto", action="store_true",
                        help="unattended run: an approval always carries its round "
                             "line; requires --reviewed-sha")
    parser.add_argument("--reviewed-sha",
                        help="full sha of the head commit the review read; no "
                             "write goes out once the head moves off it")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    args.published = []

    if args.auto and not args.reviewed_sha:
        fail("--auto requires --reviewed-sha: an unattended run publishes only "
             "on the commit it reviewed.")
    if args.reviewed_sha and not FULL_SHA.match(args.reviewed_sha):
        fail("--reviewed-sha takes the full 40-character sha, as `pr` prints "
             "it in headSha.")

    if args.approve:
        if args.findings and args.notes:
            fail("--approve takes --findings or --notes, not both: inline "
                 "suggestions and docs-only notes are different runs.")
        run_approve(args)
        return

    if args.notes:
        fail("--notes is only meaningful with --approve")

    if not (args.findings or args.replies or args.summary or args.resolve):
        fail("nothing to do: pass --findings, --replies, --summary, or --resolve")

    findings = load_array(args.findings, "findings")
    replies = load_array(args.replies, "replies")
    summary = load_summary(args.summary)
    resolve = load_array(args.resolve, "resolve")

    login = authenticated_login()

    targets = set()
    if findings:
        try:
            patch = pr_diff(args.repo, args.pr)
        except RuntimeError as err:
            fail(f"could not read the diff for PR #{args.pr} in {args.repo}: {err}")
        targets = commentable_lines(patch)

    comments = existing_comments(args.repo, args.pr)
    posted = posted_signatures(comments) if comments is not None else set()
    replied = replied_signatures(comments) if comments is not None else set()

    inline, new_lines, skipped = split_findings(findings, targets, posted)

    pending_replies, skipped_replies = unsent_replies(replies, replied)
    skipped += skipped_replies

    sha = reviewed_head(args)
    everyone = all_reviews(args.repo, args.pr)
    reviews = our_reviews(args.repo, args.pr, login, everyone)
    number = next_round(reviews)
    threads = resolvable_threads(args.repo, args.pr, resolve, login)

    # A round with nothing new at a commit that already has one would only
    # notify the author twice about the same code.
    payload = None
    blockers = None
    if new_lines or not round_at_head(reviews, sha):
        # The same reads that decide an approval say what this one lacks.
        try:
            blockers = approval_blockers(args.repo, args.pr, everyone)
        except RuntimeError as err:
            print(f"post_review: could not read the PR's threads ({err}).",
                  file=sys.stderr)
        ci = (ci_state(args.repo, sha, getattr(args, "base_ref", "")) if sha else
              {"state": "pending", "names": [CI_UNREADABLE], "info": [],
               "required": None, "failed_at": ""})
        payload = {"event": REVIEW_EVENT,
                   "body": round_body(number, new_lines, summary, sha=sha, ci=ci,
                                      gaps=approval_gaps(new_lines, ci, blockers)),
                   "comments": inline}
        if sha:
            payload["commit_id"] = sha

    if payload is None and not pending_replies and not threads:
        print(f"post_review: a round already went out at {sha[:7]} and nothing "
              f"new remains (already-posted={skipped}). No review created.")
        return

    # Only a round that goes out can retract.
    approvals = standing_approvals(reviews) if payload is not None else []
    why = retraction_reason(findings, posted, blockers) if approvals else ""
    if not why:
        approvals = []

    counters = (f"round={number if payload else '-'} inline={len(inline)} "
                f"degraded={len(new_lines) - len(inline)} "
                f"replies={len(pending_replies)} resolve={len(threads)} "
                f"dismiss={len(approvals)} already-posted={skipped}")

    if args.dry_run:
        if payload is not None:
            print("post_review: dry run. Payload that would be sent:")
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            print("post_review: dry run. No review would be created.")
        if pending_replies:
            print("post_review: replies that would be sent:")
            print(json.dumps(pending_replies, indent=2, ensure_ascii=False))
        if threads:
            print("post_review: threads that would be resolved:")
            print(json.dumps(threads, indent=2))
        if approvals:
            print(f"post_review: our approvals that would be dismissed ({why}):")
            print(json.dumps([r["id"] for r in approvals]))
        print(f"post_review: {counters}")
        return

    url = send_review(args, payload, "review") if payload is not None else ""

    failed = send_replies(args, pending_replies) + resolve_threads(args, threads)

    standing = []
    if approvals:
        message = f"Retiro mi aprobación: la Ronda {number} {why}."
        standing = dismiss_approvals(args, approvals,
                                     f"{message} {url}" if url else message)

    print(f"post_review: published as {REVIEW_EVENT} — {counters}")
    if url:
        print(f"post_review: {url}")
    if standing:
        print(f"post_review: approval still standing: {len(standing)} of our "
              "approvals could not be dismissed.")
    if failed:
        print(f"post_review: {failed} reply(ies) or thread(s) failed. The "
              "review itself was published.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
