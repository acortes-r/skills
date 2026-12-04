#!/usr/bin/env python3
"""Tests for scripts/post_review.py. No network, no dependencies, no pytest.

    python3 skills/review-changes/tests/test_post_review.py

Every test replaces the module's `gh` with a stub, so nothing reaches GitHub.
A failure prints the case that broke and exits non-zero.
"""

import contextlib
import importlib.util
import io
import json
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
PUBLISHER = HERE.parent / "scripts" / "post_review.py"


def load_publisher():
    spec = importlib.util.spec_from_file_location("post_review", PUBLISHER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mod = load_publisher()
TMP = pathlib.Path(tempfile.mkdtemp(prefix="post_review_tests_"))

DIFF = """--- a/app/models/user.rb
+++ b/app/models/user.rb
@@ -48,6 +48,8 @@ class User
   def notify
+    user = User.find_by(id: id)
+    notify(user.email)
   end
"""

FINDING_BODY = "🟠 `user` puede ser nil — `find_by` devuelve nil."
REPLY_BODY = "El retry viene del webhook, no del cliente."
HEAD = "abc1234def5678" + "0" * 26
PULL = {"number": 1, "title": "Agrega avisos de reserva", "body": "",
        "user": {"login": "autora-ficticia", "type": "User"}, "draft": False,
        "base": {"ref": "main"}, "head": {"ref": "feat/avisos", "sha": HEAD},
        "html_url": "https://example.test/o/n/pull/1"}

failures = []


def write(name, data):
    path = TMP / name
    path.write_text(json.dumps(data, ensure_ascii=False))
    return str(path)


OURS = {"login": "revisora-ficticia"}


def thread(author="revisora-ficticia", body=FINDING_BODY, resolved=False):
    return {"isResolved": resolved,
            "comments": {"nodes": [{"author": {"login": author}, "body": body}]}}


BLOCKED = ("gh: GitHub GraphQL is not available from Claude Code sessions; "
           "use the REST API (HTTP 403)")


def run(argv, comments=None, reviews=None, sent=None, threads=None,
        graphql="ok", review_threads=None, ccr=None, sub=None, user="ok",
        heads=None, checks=None, statuses=None, ci="ok", dismiss="ok",
        rules=None, branch=None):
    """Run main() with a stubbed gh. Returns everything it printed.

    `graphql` is "ok", "blocked" (the cloud-session 403), or "error". `ccr` is
    the `ccr/review_threads` answer; None makes that route fail. `gh auth
    status` always fails, as in a cloud session; `user="fails"` makes
    `gh api user` fail too. `heads` is the head sha each read of the PR
    returns in turn, the last one repeating; by default it is always HEAD.
    `checks` and `statuses` are the CI of the head: check runs and commit
    statuses, none by default; `ci="fails"` makes reading them fail.
    `dismiss="fails"` makes GitHub reject a dismissal. `rules` and `branch`
    answer the base's rulesets and classic protection; None makes that read
    fail, so by default the required checks are unknown and every check gates.
    """
    sent = sent if sent is not None else []
    heads = list(heads or [HEAD])

    def fake_gh(args, stdin=None):
        if args[:2] == ["auth", "status"]:
            raise RuntimeError("The token in GH_TOKEN is invalid.")
        if args[:2] == ["api", "graphql"]:
            if graphql == "blocked":
                raise RuntimeError(BLOCKED)
            if graphql == "error":
                raise RuntimeError("gh: Something went wrong (HTTP 502)")
            query = next(a for a in args if a.startswith("query="))
            if "reviewThreads" in query:
                return json.dumps({"data": {"repository": {"pullRequest": {
                    "reviewThreads": {"nodes": review_threads or []}}}}})
            thread_id = next(a for a in args if a.startswith("id="))[3:]
            if "resolveReviewThread" in query:
                sent.append({"resolve": thread_id})
                return "{}"
            return json.dumps({"data": {"node": (threads or {}).get(thread_id)}})
        if args[:2] == ["api", "user"]:
            if user == "fails":
                raise RuntimeError("gh: Bad credentials (HTTP 401)")
            return "revisora-ficticia\n"
        if args[0] != "api":
            raise AssertionError(f"unexpected gh call: {args!r}")
        if "--paginate" in args:
            raise AssertionError(f"--paginate breaks in cloud sessions: {args!r}")
        endpoint = next(a for a in args[1:] if not a.startswith("-")
                        and a not in ("POST", "PUT",
                                      "Accept: application/vnd.github.diff"))
        endpoint, _, query = endpoint.partition("?")
        params = dict(pair.partition("=")[::2] for pair in query.split("&") if pair)
        if params.get("page", "1") != "1":
            return "[]"  # a single page of fixtures
        if "/commits/" in endpoint:
            if ci == "fails":
                raise RuntimeError("gh: Resource not accessible (HTTP 403)")
            if endpoint.endswith("/check-runs"):
                return json.dumps({"total_count": len(checks or []),
                                   "check_runs": checks or []})
            if endpoint.endswith("/status"):
                return json.dumps({"state": "success", "statuses": statuses or []})
        if endpoint == "repos/o/n/rules/branches/main":
            if rules is None:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return json.dumps(rules)
        if endpoint == "repos/o/n/branches/main":
            if branch is None:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return json.dumps(branch)
        if endpoint.endswith("/dismissals"):
            if dismiss == "fails":
                raise RuntimeError("gh: Can not dismiss a review on a protected "
                                   "branch (HTTP 422)")
            sent.append({"dismiss": int(endpoint.split("/")[-2]), **json.loads(stdin)})
            return "{}"
        if endpoint.endswith("/ccr/review_threads"):
            if ccr is None:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return json.dumps(ccr)
        if "/ccr/comments/" in endpoint and endpoint.endswith("/resolve"):
            sent.append({"ccr_resolve": endpoint.split("/")[-2]})
            return "{}"
        if endpoint == "repos/o/n/pulls/1":
            if "Accept: application/vnd.github.diff" in args:
                return DIFF
            sha = heads.pop(0) if len(heads) > 1 else heads[0]
            return json.dumps({**PULL, "head": {**PULL["head"], "sha": sha}})
        if endpoint.endswith("/files"):
            return json.dumps([{"filename": "app/models/user.rb"}])
        if endpoint.startswith("repos/o/n/issues/"):
            return "[]"
        if endpoint.endswith("/replies"):
            sent.append({"reply": json.loads(stdin)})
            return "{}"
        if endpoint.endswith("/comments"):
            return json.dumps(comments or [])
        if endpoint.endswith("/reviews"):
            if stdin is None:
                return json.dumps(reviews or [])
            sent.append(json.loads(stdin))
            return json.dumps({"html_url": "https://example.test/r/1"})
        raise AssertionError(f"unexpected gh call: {args!r}")

    original, mod.gh = mod.gh, fake_gh
    head = [sub] if sub else []
    sys.argv = ["post_review.py"] + head + ["--repo", "o/n", "--pr", "1"] + argv
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            try:
                mod.main()
            except SystemExit as exit_signal:
                buffer.write(f"EXIT {exit_signal.code}")
    finally:
        mod.gh = original
    return buffer.getvalue()


def check(name, condition, output):
    if condition:
        print(f"  ok   {name}")
    else:
        failures.append(name)
        print(f"  FAIL {name}\n{output}")


# --- idempotency -------------------------------------------------------

def test_moved_finding_is_not_reposted():
    """The same finding, now on another line after a rebase, is not reposted."""
    existing = [{"path": "app/models/user.rb", "line": 42, "id": 111,
                 "body": FINDING_BODY, "in_reply_to_id": None}]
    findings = write("f.json", [{"path": "app/models/user.rb", "line": 51,
                                 "body": FINDING_BODY}])
    at_head = [{"state": "COMMENTED", "commit_id": HEAD, "user": OURS,
                "body": "Ronda 1. 1 comentario nuevo, ninguno bloquea el merge."}]
    sent = []
    out = run(["--findings", findings], comments=existing, reviews=at_head,
              sent=sent)
    check("a finding whose code moved lines is not reposted",
          "already-posted=1" in out and "No review created" in out
          and not sent, out)


def test_second_violation_of_the_same_rule_is_published():
    """Two violations of one rule share the quoted rule line, not the failure."""
    rule = '🟠 `CLAUDE.md` · Errores: "toda llamada externa lleva timeout".'
    existing = [{"path": "app/models/user.rb", "line": 42, "id": 112,
                 "body": rule + "\nEste `Faraday.get` no lo tiene.",
                 "in_reply_to_id": None}]
    findings = write("f_rule.json", [{"path": "app/models/user.rb", "line": 50,
                                      "body": rule + "\nEste `Net::HTTP.get` no lo tiene."}])
    out = run(["--findings", findings, "--dry-run"], comments=existing)
    check("a second violation of an already-cited rule is published",
          "inline=1" in out and "already-posted=0" in out, out)


def test_a_deleted_file_offers_no_targets():
    patch = ("--- a/app/legacy.rb\n+++ /dev/null\n@@ -1,2 +0,0 @@\n"
             "-def old\n-end\n" + DIFF)
    targets = mod.commentable_lines(patch)
    check("a deleted file adds no path to the targets",
          {path for path, _ in targets} == {"app/models/user.rb"}, targets)


def test_new_finding_is_published():
    findings = write("f2.json", [{"path": "app/models/user.rb", "line": 51,
                                  "body": "🔵 Extrae el timeout a constante."}])
    out = run(["--findings", findings, "--dry-run"])
    check("a finding with no earlier thread is published",
          '"line": 51' in out and "inline=1" in out and "already-posted=0" in out, out)


def test_duplicate_reply_is_skipped():
    existing = [
        {"path": "app/models/user.rb", "line": 42, "id": 111,
         "body": FINDING_BODY, "in_reply_to_id": None},
        {"path": "app/models/user.rb", "line": 42, "id": 113,
         "body": REPLY_BODY, "in_reply_to_id": 111},
    ]
    replies = write("r.json", [{"in_reply_to": 111, "body": REPLY_BODY}])
    sent = []
    out = run(["--replies", replies, "--dry-run"], comments=existing, sent=sent)
    check("a reply already on the thread is skipped",
          "already-posted=1" in out and "replies=0" in out and not sent, out)


def test_a_reply_at_a_head_with_a_round_creates_no_review():
    existing = [{"path": "app/models/user.rb", "line": 42, "id": 111,
                 "body": FINDING_BODY, "in_reply_to_id": None}]
    at_head = [{"state": "COMMENTED", "commit_id": HEAD, "user": OURS,
                "body": "Ronda 1. Sin comentarios."}]
    replies = write("r2.json", [{"in_reply_to": 111,
                                 "body": "Stripe reintenta el mismo event.id."}])
    out = run(["--replies", replies, "--dry-run"], comments=existing,
              reviews=at_head)
    check("a reply at a head that already has a round creates no review",
          '"in_reply_to": 111' in out and "replies=1" in out
          and "No review would be created" in out, out)


def test_nothing_at_all_is_refused():
    out = run([])
    check("no input at all is refused",
          "nothing to do" in out and "EXIT 1" in out, out)


# --- rounds ------------------------------------------------------------

def test_first_round_lists_new_findings_without_emoji():
    findings = write("f7.json", [{"path": "app/models/user.rb", "line": 51,
                                  "body": FINDING_BODY,
                                  "summary": "`user` puede ser nil"}])
    sent = []
    out = run(["--findings", findings], sent=sent)
    body = sent[0]["body"] if sent else ""
    check("the first round names Ronda 1, its commit, and lists Nuevos in words",
          body.startswith("Ronda 1 (abc1234). 1 comentario nuevo")
          and "- `app/models/user.rb:51` — importante: `user` puede ser nil" in body
          and "Resueltos" not in body and "Pendientes" not in body
          and "🟠" not in body, out)


def test_round_number_counts_only_our_rounds():
    reviews = [
        {"state": "COMMENTED", "commit_id": "old1", "user": OURS,
         "body": "Ronda 1. 2 comentarios nuevos, ninguno bloquea el merge."},
        {"state": "COMMENTED", "commit_id": "old1", "user": OURS, "body": ""},
        {"state": "APPROVED", "commit_id": "old2", "user": OURS, "body": ""},
        {"state": "COMMENTED", "commit_id": "old2",
         "user": {"login": "otra-cuenta-ficticia"}, "body": "Se ve bien."},
    ]
    sent = []
    out = run(["--summary", write("s.json", {"pendientes": ["`a.rb:3` — x"]})],
              reviews=reviews, sent=sent)
    body = sent[0]["body"] if sent else ""
    check("a reply's empty review and another account's review are not rounds",
          body.startswith("Ronda 3 (abc1234). Sin comentarios nuevos.")
          and "Pendientes:\n- `a.rb:3` — x" in body, out)


def test_summary_only_round_is_sent_once_per_head():
    at_head = [{"state": "COMMENTED", "commit_id": HEAD, "user": OURS,
                "body": "Ronda 1. Sin comentarios."}]
    sent = []
    out = run(["--summary", write("s2.json", {})], reviews=at_head, sent=sent)
    check("a second summary at the same head commit is not sent",
          "already went out" in out and not sent, out)


def test_partial_round_says_so():
    sent = []
    out = run(["--summary", write("s3.json", {"parcial": "security no corrió"})],
              sent=sent)
    check("a partial round names what did not run",
          sent and sent[0]["body"]
          == "Ronda 1 (abc1234, revisión parcial: security no corrió). Sin comentarios.", out)


def test_degraded_finding_lives_in_the_list():
    findings = write("f8.json", [{"path": "app/models/user.rb", "line": 5,
                                  "body": "🔵 Extrae el timeout\na constante."}])
    sent = []
    out = run(["--findings", findings], sent=sent)
    body = sent[0]["body"] if sent else ""
    check("a finding outside the diff is listed whole, in words",
          "`app/models/user.rb:5` — sugerencia: Extrae el timeout a constante. "
          "(fuera de las líneas del diff)" in body
          and sent[0]["comments"] == [], out)


# --- resolving threads -------------------------------------------------

def test_only_our_open_threads_are_resolved():
    threads = {"T1": thread(), "T2": thread(author="otra-cuenta-ficticia"),
               "T3": thread(resolved=True), "T4": thread(body="Comentario a mano.")}
    sent = []
    out = run(["--summary", write("s4.json", {"resueltos": ["`a.rb:1` — x"]}),
               "--resolve", write("t.json", ["T1", "T2", "T3", "T4"])],
              sent=sent, threads=threads)
    resolved = [item["resolve"] for item in sent if "resolve" in item]
    check("only open threads this review opened are resolved",
          resolved == ["T1"] and "resolve=1" in out, out)


def test_dry_run_resolves_nothing():
    sent = []
    out = run(["--resolve", write("t2.json", ["T1"]), "--dry-run"],
              sent=sent, threads={"T1": thread()})
    check("--dry-run lists the threads but resolves none",
          "threads that would be resolved" in out and not sent, out)


# --- approve -----------------------------------------------------------

NOTES = ["🔵 `README.md` — el badge apunta al repo anterior."]


def test_approve_dry_run_sends_nothing():
    sent = []
    out = run(["--approve", "--notes", write("n.json", NOTES), "--dry-run"], sent=sent)
    check("approve --dry-run sends nothing",
          "NOT sent" in out and '"event": "APPROVE"' in out and not sent, out)


def test_approve_pins_the_head_commit():
    sent = []
    out = run(["--approve", "--notes", write("n.json", NOTES)], sent=sent)
    check("approve pins the head commit it approved",
          len(sent) == 1 and sent[0].get("commit_id") == HEAD
          and sent[0]["event"] == "APPROVE", out)


def test_approve_with_no_notes_carries_no_body():
    sent = []
    out = run(["--approve"], sent=sent)
    check("approve with no notes carries no body at all",
          len(sent) == 1 and "body" not in sent[0], out)


def test_the_same_head_is_never_approved_twice():
    existing = [{"state": "APPROVED", "commit_id": HEAD,
                 "user": {"login": "revisora-ficticia"}}]
    sent = []
    out = run(["--approve", "--notes", write("n.json", NOTES)],
              reviews=existing, sent=sent)
    check("the same head commit is never approved twice",
          "already approved" in out and not sent, out)


def test_an_approval_by_someone_else_does_not_block_ours():
    existing = [{"state": "APPROVED", "commit_id": HEAD,
                 "user": {"login": "otra-cuenta-ficticia"}}]
    sent = []
    out = run(["--approve"], reviews=existing, sent=sent)
    check("another account's approval does not count as ours",
          len(sent) == 1, out)


def test_approve_carries_a_suggestion_inline():
    findings = write("f3.json", [{"path": "app/models/user.rb", "line": 51,
                                  "body": "🔵 Extrae el timeout a constante."}])
    sent = []
    out = run(["--approve", "--findings", findings], sent=sent)
    sole = sent[0] if sent else {}
    check("approve carries a suggestion inline",
          sole.get("event") == "APPROVE"
          and sole.get("comments", [{}])[0].get("line") == 51
          and sole.get("body") == (
              "Ronda 1 (abc1234). 1 comentario nuevo, ninguno bloquea el merge.\n\n"
              "Nuevos:\n- `app/models/user.rb:51` — sugerencia: "
              "Extrae el timeout a constante.\n\n✅ CI en verde · sin hilos abiertos · sin cambios pedidos"),
          out)


def test_approve_with_resolved_threads_lists_them():
    reviews = [{"state": "COMMENTED", "commit_id": "old1", "user": OURS,
                "body": "Ronda 1. 1 comentario nuevo, ninguno bloquea el merge."}]
    sent = []
    out = run(["--approve",
               "--summary", write("s5.json", {"resueltos": ["`a.rb:1` — N+1"]}),
               "--resolve", write("t3.json", ["T1"])],
              reviews=reviews, sent=sent, threads={"T1": thread()})
    review = next((item for item in sent if "event" in item), {})
    check("an approval after fixes names the round and what was resolved",
          review.get("event") == "APPROVE"
          and review.get("body") == ("Ronda 2 (abc1234). Sin comentarios nuevos.\n\n"
                                     "Resueltos desde la ronda anterior:\n"
                                     "- `a.rb:1` — N+1\n\n✅ CI en verde · sin hilos abiertos · sin cambios pedidos")
          and {"resolve": "T1"} in sent, out)


def test_approve_refuses_pending_threads():
    sent = []
    out = run(["--approve",
               "--summary", write("s6.json", {"pendientes": ["`a.rb:1` — x"]})],
              sent=sent)
    check("approve refuses a round with pending threads",
          "pending threads" in out and "EXIT 1" in out and not sent, out)


def test_approve_refuses_a_partial_round():
    sent = []
    out = run(["--approve", "--summary", write("s7.json", {"parcial": "verify"})],
              sent=sent)
    check("approve refuses a partial round",
          "partial round" in out and "EXIT 1" in out and not sent, out)


def test_approve_sends_the_reply_first():
    existing = [{"path": "app/models/user.rb", "line": 42, "id": 111,
                 "body": FINDING_BODY, "in_reply_to_id": None}]
    sent = []
    out = run(["--approve", "--replies",
               write("r3.json", [{"in_reply_to": 111, "body": REPLY_BODY}])],
              comments=existing, sent=sent)
    check("an owed reply goes out before the approval, in one run",
          len(sent) == 2 and "reply" in sent[0]
          and sent[1].get("event") == "APPROVE", out)


def test_approve_refuses_a_blocking_finding():
    findings = write("f4.json", [{"path": "app/models/user.rb", "line": 51,
                                  "body": "🟠 `user` puede ser nil."}])
    sent = []
    out = run(["--approve", "--findings", findings], sent=sent)
    check("approve refuses an important finding",
          "blocking severity" in out and "EXIT 1" in out and not sent, out)


def test_approve_refuses_a_finding_with_no_severity():
    findings = write("f5.json", [{"path": "app/models/user.rb", "line": 51,
                                  "body": "Extrae el timeout a constante."}])
    sent = []
    out = run(["--approve", "--findings", findings], sent=sent)
    check("approve refuses a finding with no severity marker",
          "no severity marker" in out and "EXIT 1" in out and not sent, out)


def test_approve_refuses_findings_and_notes_together():
    findings = write("f6.json", [{"path": "a.rb", "line": 1, "body": "🔵 x."}])
    sent = []
    out = run(["--approve", "--findings", findings,
               "--notes", write("n.json", NOTES)], sent=sent)
    check("approve takes findings or notes, not both",
          "not both" in out and "EXIT 1" in out and not sent, out)


def without_login(argv, reviews):
    """Run with the publishing account unreadable."""
    original, mod.viewer_login = mod.viewer_login, lambda: ""
    try:
        sent = []
        return run(argv, reviews=reviews, sent=sent), sent
    finally:
        mod.viewer_login = original


# --- authentication ------------------------------------------------------

def test_publishes_when_auth_status_fails_but_api_works():
    """Cloud sessions: `gh auth status` says invalid, `gh api user` answers."""
    findings = write("f_auth.json", [{"path": "app/models/user.rb", "line": 51,
                                      "body": "🔵 Extrae el timeout a constante."}])
    sent = []
    out = run(["--findings", findings], sent=sent)
    check("a failing `gh auth status` does not stop a review when `gh api user` works",
          "published as COMMENT" in out and len(sent) == 1, out)
    sent = []
    out = run(["--approve"], sent=sent)
    check("a failing `gh auth status` does not stop an approval when `gh api user` works",
          "published as APPROVE" in out and len(sent) == 1, out)


def test_aborts_when_api_user_fails():
    findings = write("f_auth2.json", [{"path": "app/models/user.rb", "line": 51,
                                       "body": "🔵 Extrae el timeout a constante."}])
    for argv, kind in ((["--findings", findings], "review"), (["--approve"], "approval")):
        sent = []
        out = run(argv, sent=sent, user="fails")
        check(f"a failing `gh api user` stops the {kind} with the auth message",
              "EXIT 1" in out and "gh is not authenticated" in out and not sent, out)


def test_unknown_login_sends_nothing():
    """Without our login, someone else's reviews would pass for ours."""
    theirs = [{"state": "APPROVED", "commit_id": HEAD,
               "user": {"login": "otra-cuenta-ficticia"}, "body": ""}]
    findings = write("f_login.json", [{"path": "app/models/user.rb", "line": 51,
                                       "body": "🟠 `user` puede ser nil."}])
    out, sent = without_login(["--findings", findings], theirs)
    check("an unknown login stops a review before sending",
          "EXIT 1" in out and "login" in out and not sent, out)
    out, sent = without_login(["--approve"], theirs)
    check("an unknown login stops an approval before sending",
          "EXIT 1" in out and "login" in out and not sent, out)


def test_notes_require_approve():
    out = run(["--notes", write("n.json", NOTES)])
    check("--notes without --approve is refused",
          "only meaningful with --approve" in out and "EXIT 1" in out, out)


# --- what --auto reads from the publisher ------------------------------
# An unattended run has no human to read the payload, so it acts on the exit
# code and the printed lines. These pin that contract.


def test_refused_approval_dry_run_sends_nothing():
    findings = write("f_auto1.json", [{"path": "app/models/user.rb", "line": 51,
                                       "body": "🔵 Extrae el timeout a constante."}])
    summary = write("s_auto1.json", {"pendientes": ["`a.rb:1` — x"]})
    sent = []
    out = run(["--approve", "--findings", findings, "--summary", summary,
               "--dry-run"], sent=sent)
    check("a refused approval fails its dry run before any write",
          "--approve refuses" in out and "EXIT 1" in out and not sent, out)


def test_refused_approval_falls_back_to_comment():
    findings = write("f_auto2.json", [{"path": "app/models/user.rb", "line": 51,
                                       "body": "🔵 Extrae el timeout a constante."}])
    summary = write("s_auto2.json", {"pendientes": ["`a.rb:1` — x"]})
    sent = []
    out = run(["--findings", findings, "--summary", summary], sent=sent)
    sole = sent[0] if sent else {}
    check("the same round without --approve goes out as COMMENT",
          len(sent) == 1 and sole.get("event") == "COMMENT"
          and sole.get("comments", [{}])[0].get("line") == 51
          and "EXIT" not in out, out)


def test_a_sent_review_prints_its_url():
    findings = write("f_auto3.json", [{"path": "app/models/user.rb", "line": 51,
                                       "body": "🔵 Extrae el timeout a constante."}])
    approved = run(["--approve", "--findings", findings])
    commented = run(["--findings", findings])
    check("an approval prints its round and url",
          "published as APPROVE" in approved and "round=1" in approved
          and "post_review: https://example.test/r/1" in approved, approved)
    check("a COMMENT round prints its round and url",
          "published as COMMENT" in commented and "round=1" in commented
          and "post_review: https://example.test/r/1" in commented, commented)


def test_nothing_new_at_head_exits_clean():
    at_head = [{"state": "COMMENTED", "commit_id": HEAD, "user": OURS,
                "body": "Ronda 1 (abc1234). Sin comentarios."}]
    sent = []
    out = run(["--summary", write("s_auto4.json", {})], reviews=at_head, sent=sent)
    check("nothing new at a head with a round exits 0 and says so",
          "No review created" in out and "EXIT" not in out and not sent, out)


# --- cloud sessions: REST reads, CCR threads ---------------------------
# Claude Code cloud sessions refuse GraphQL with a 403. Threads then come from
# the CCR route, which lists comment ids only; REST fills in the rest.

REST_COMMENTS = [
    {"id": 501, "path": "app/models/user.rb", "line": 51, "in_reply_to_id": None,
     "user": {"login": "revisora-ficticia"}, "body": FINDING_BODY,
     "created_at": "2026-01-02T10:00:00Z", "html_url": "https://example.test/c/501"},
    {"id": 502, "path": "app/models/user.rb", "line": 51, "in_reply_to_id": 501,
     "user": {"login": "autora-ficticia"}, "body": "Ya lo corregí.",
     "created_at": "2026-01-02T11:00:00Z", "html_url": "https://example.test/c/502"},
    {"id": 601, "path": "app/x.rb", "line": None, "in_reply_to_id": None,
     "user": {"login": "otra-cuenta-ficticia"}, "body": "Nombre poco claro.",
     "created_at": "2026-01-01T09:00:00Z", "html_url": "https://example.test/c/601"},
]

CCR_THREADS = [
    {"resolved": False, "outdated": False, "path": "app/models/user.rb",
     "line": 51, "comment_ids": [501, 502]},
    {"resolved": True, "outdated": True, "path": "app/x.rb", "line": None,
     "comment_ids": [601, 999]},
]

GRAPHQL_THREADS = [
    {"id": "PRRT_ficticio1", "isResolved": False, "isOutdated": False,
     "path": "app/models/user.rb", "line": 51,
     "comments": {"nodes": [{"databaseId": 501, "url": "https://example.test/c/501",
                             "author": {"login": "revisora-ficticia"},
                             "body": FINDING_BODY,
                             "createdAt": "2026-01-02T10:00:00Z"}]}},
]


def read_json_out(out):
    return json.loads(out[:out.rindex("}") + 1][out.index("{"):])


def test_threads_from_graphql():
    out = run([], sub="threads", review_threads=GRAPHQL_THREADS,
              comments=REST_COMMENTS, ccr=CCR_THREADS)
    data = read_json_out(out)
    first = data["threads"][0]
    check("threads read through GraphQL keep node ids and known resolution",
          data["source"] == "graphql" and data["resolution"] == "known"
          and first["id"] == "PRRT_ficticio1"
          and first["comments"][0] == {"id": 501, "author": "revisora-ficticia",
                                       "body": FINDING_BODY,
                                       "createdAt": "2026-01-02T10:00:00Z",
                                       "url": "https://example.test/c/501"}, out)


def test_threads_from_ccr_when_graphql_is_refused():
    out = run([], sub="threads", graphql="blocked",
              comments=REST_COMMENTS, ccr=CCR_THREADS)
    data = read_json_out(out)
    live, outdated = data["threads"]
    check("a refused GraphQL takes the CCR route, filled in from REST",
          data["source"] == "ccr" and data["resolution"] == "known"
          and live["id"] == "comment:501" and live["isResolved"] is False
          and [c["author"] for c in live["comments"]]
          == ["revisora-ficticia", "autora-ficticia"]
          and live["comments"][1]["body"] == "Ya lo corregí.", out)
    check("an outdated CCR thread keeps line null and drops an unknown id",
          outdated["line"] is None and outdated["isOutdated"] is True
          and [c["id"] for c in outdated["comments"]] == [601]
          and "[999]" in out and "EXIT" not in out, out)


def test_threads_fall_to_rest_when_ccr_fails():
    out = run([], sub="threads", graphql="blocked", comments=REST_COMMENTS)
    data = read_json_out(out)
    first = data["threads"][0]
    check("CCR failing too falls back to REST with resolution unknown",
          data["source"] == "rest" and data["resolution"] == "unknown"
          and "resolution state unknown" in out
          and first["id"] is None and first["isResolved"] is False
          and [c["id"] for c in first["comments"]] == [501, 502], out)


def test_other_graphql_errors_skip_ccr():
    out = run([], sub="threads", graphql="error",
              comments=REST_COMMENTS, ccr=CCR_THREADS)
    check("a GraphQL failure that is not the session 403 goes straight to REST",
          read_json_out(out)["source"] == "rest", out)


def test_a_ccr_thread_is_resolved_through_ccr():
    sent = []
    out = run(["--resolve", write("t_ccr.json", ["comment:501", "comment:601"])],
              sent=sent, graphql="blocked", comments=REST_COMMENTS, ccr=CCR_THREADS)
    check("a CCR thread of ours is resolved through ccr/comments/<id>/resolve",
          [item for item in sent if "ccr_resolve" in item] == [{"ccr_resolve": "501"}]
          and not any("resolve" in item for item in sent)
          and "resolve=1" in out, out)


def test_pages_are_requested_one_by_one():
    full = [{"id": n} for n in range(mod.PER_PAGE)]
    pages = {1: full, 2: [{"id": "last"}]}
    asked = []

    def fake_gh(args, stdin=None):
        assert "--paginate" not in args, args
        endpoint, _, query = args[1].partition("?")
        params = dict(pair.split("=", 1) for pair in query.split("&"))
        asked.append((endpoint, params))
        return json.dumps(pages.get(int(params["page"]), []))

    original, mod.gh = mod.gh, fake_gh
    try:
        items = mod.gh_pages("repos/o/n/pulls/1/comments")
    finally:
        mod.gh = original
    check("a full page asks for the next one and a short page ends the list",
          len(items) == mod.PER_PAGE + 1 and items[-1] == {"id": "last"}
          and [p["page"] for _, p in asked] == ["1", "2"]
          and all(p["per_page"] == str(mod.PER_PAGE) for _, p in asked)
          and all(e == "repos/o/n/pulls/1/comments" for e, _ in asked), asked)


def test_pr_and_diff_read_through_rest():
    meta = read_json_out(run([], sub="pr"))
    patch = run([], sub="diff")
    check("pr prints the REST metadata, normalized",
          meta["headSha"] == HEAD and meta["author"] == "autora-ficticia"
          and meta["base"] == "main" and meta["files"] == ["app/models/user.rb"],
          json.dumps(meta))
    check("diff prints the patch from the REST diff media type",
          patch == DIFF, patch)


# --- what withholds an approval ----------------------------------------


def gql_thread(author, path="app/models/user.rb", line=49, resolved=False,
               outdated=False, cid=700):
    return {"id": f"PRRT_ajeno{cid}", "isResolved": resolved, "isOutdated": outdated,
            "path": path, "line": line,
            "comments": {"nodes": [{"databaseId": cid, "author": {"login": author},
                                    "body": "Esto puede fallar con nil.",
                                    "createdAt": "2026-01-03T10:00:00Z",
                                    "url": f"https://example.test/c/{cid}"}]}}


def verdict(login, state, at, bot=False):
    return {"user": {"login": login, "type": "Bot" if bot else "User"},
            "state": state, "body": "", "commit_id": HEAD, "submitted_at": at,
            "html_url": f"https://example.test/review/{login}"}


OPEN_THEIRS = [gql_thread("copilot-pull-request-reviewer[bot]", cid=701),
               gql_thread("revisor-ajeno", path="app/x.rb", line=3, cid=702),
               gql_thread("revisor-ajeno", path="app/y.rb", line=8, cid=703)]


def test_approve_refuses_open_threads_of_others():
    sent = []
    out = run(["--approve"], review_threads=OPEN_THEIRS, sent=sent)
    check("open threads of others, bots included, withhold the approval",
          "--approve refuses" in out and "3 review thread(s) are open" in out
          and "EXIT 1" in out and not sent, out)
    pending = json.loads(out[out.index('{"pendientes"'):out.rindex("}") + 1])["pendientes"]
    check("the refusal lists them as pendientes, grouped by author with links",
          pending == ["`revisor-ajeno`: `app/x.rb:3` (https://example.test/c/702), "
                      "`app/y.rb:8` (https://example.test/c/703)",
                      "`copilot-pull-request-reviewer[bot]`: `app/models/user.rb:49` "
                      "(https://example.test/c/701)"], pending)
    dry = run(["--approve", "--dry-run"], review_threads=OPEN_THEIRS)
    check("the dry run refuses too, so --auto falls back before sending",
          "--approve refuses" in dry and "EXIT 1" in dry, dry)


def test_approve_allows_outdated_or_resolved_threads():
    sent = []
    settled = [gql_thread("revisor-ajeno", outdated=True, cid=704),
               gql_thread("coderabbitai[bot]", resolved=True, cid=705)]
    out = run(["--approve"], review_threads=settled, sent=sent)
    check("outdated or resolved threads of others leave the approval available",
          len(sent) == 1 and sent[0]["event"] == "APPROVE", out)


def test_approve_refuses_a_standing_change_request():
    sent = []
    standing = [verdict("revisor-ajeno", "CHANGES_REQUESTED", "2026-01-03T10:00:00Z"),
                verdict("revisor-ajeno", "COMMENTED", "2026-01-03T11:00:00Z")]
    out = run(["--approve"], reviews=standing, sent=sent)
    check("a person whose latest verdict is CHANGES_REQUESTED withholds it",
          "--approve refuses" in out and "revisor-ajeno is CHANGES_REQUESTED" in out
          and "`revisor-ajeno` pidió cambios (https://example.test/review/revisor-ajeno)"
          in out and not sent, out)
    sent = []
    later = standing + [verdict("revisor-ajeno", "APPROVED", "2026-01-03T12:00:00Z"),
                        verdict("coderabbitai[bot]", "CHANGES_REQUESTED",
                                "2026-01-03T13:00:00Z", bot=True)]
    out = run(["--approve"], reviews=later, sent=sent)
    check("a later approval by that person, or a bot's change request, does not",
          len(sent) == 1 and sent[0]["event"] == "APPROVE", out)


def test_approve_refuses_unknown_resolution():
    sent = []
    out = run(["--approve"], graphql="error", comments=[], sent=sent)
    check("thread resolution unknown (REST without state) withholds the approval",
          "--approve refuses" in out and "resolution is unknown" in out
          and "EXIT 1" in out and not sent, out)


def test_auto_approval_always_has_a_body():
    sent = []
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD], sent=sent)
    check("an --auto approval with nothing to say still carries its round line",
          len(sent) == 1 and sent[0].get("body") == "Ronda 1 (abc1234). Sin comentarios nuevos.\n\n✅ CI en verde · sin hilos abiertos · sin cambios pedidos",
          out)
    sent = []
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD,
               "--findings", write("fa.json", [
        {"path": "app/models/user.rb", "line": 49,
         "body": "🔵 Conviene extraer el aviso a un método."}])], sent=sent)
    check("an --auto approval with findings keeps its usual body",
          len(sent) == 1 and sent[0]["body"].startswith("Ronda 1 (abc1234). 1 comentario nuevo"),
          out)


def test_blockers_lists_what_withholds_an_approval():
    out = run([], sub="blockers", review_threads=OPEN_THEIRS,
              reviews=[verdict("revisor-ajeno", "CHANGES_REQUESTED", "2026-01-03T10:00:00Z")])
    data = read_json_out(out)
    check("blockers prints open threads, change requests, and pendientes lines",
          data["resolution"] == "known" and data["openThreads"] == 3
          and data["changesRequested"] == ["revisor-ajeno"]
          and len(data["pendientes"]) == 3, out)


# --- publishing only on the reviewed commit ----------------------------

MOVED = "fedcba9" + "1" * 33


def test_auto_requires_the_reviewed_sha():
    sent = []
    out = run(["--approve", "--auto"], sent=sent)
    check("--auto without --reviewed-sha is refused before anything is read",
          "--auto requires --reviewed-sha" in out and "EXIT 1" in out
          and not sent, out)
    out = run(["--approve", "--reviewed-sha", "abc1234"], sent=sent)
    check("a short --reviewed-sha is refused",
          "full 40-character sha" in out and "EXIT 1" in out and not sent, out)


def test_a_moved_head_writes_nothing():
    findings = write("fm.json", [{"path": "app/models/user.rb", "line": 49,
                                  "body": FINDING_BODY}])
    replies = write("rm.json", [{"in_reply_to": 111, "body": REPLY_BODY}])
    for argv in (["--findings", findings, "--replies", replies,
                  "--resolve", write("res_m.json", ["PRRT_ours"])],
                 ["--approve", "--auto"]):
        sent = []
        out = run(argv + ["--reviewed-sha", HEAD], heads=[MOVED], sent=sent,
                  threads={"PRRT_ours": thread()})
        check(f"a head already moved at the start writes nothing, exit 5 ({argv[0]})",
              not sent and "EXIT 5" in out
              and "head moved: abc1234 → fedcba9" in out, out)


def test_a_head_that_moves_mid_run_stops_the_next_write():
    """The head is read before every write, not once at the start."""
    replies = write("rm2.json", [{"in_reply_to": 111, "body": REPLY_BODY}])
    sent = []
    # start check, first reply's check: HEAD; the review's check: moved.
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD, "--replies", replies],
              heads=[HEAD, HEAD, MOVED], sent=sent)
    check("a push between the reply and the approval stops the approval",
          sent == [{"reply": {"body": REPLY_BODY}}] and "EXIT 5" in out
          and "already published before the move: reply to comment 111" in out, out)


def test_commit_id_is_the_reviewed_sha():
    sent = []
    out = run(["--findings", write("fc.json", [{"path": "app/models/user.rb",
                                                "line": 49, "body": FINDING_BODY}]),
               "--reviewed-sha", HEAD], sent=sent)
    check("the round's commit_id is --reviewed-sha",
          len(sent) == 1 and sent[0]["commit_id"] == HEAD, out)


# --- CI withholds an approval ------------------------------------------


def run_check(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion}


GREEN = [run_check("build"), run_check("lint", conclusion="skipped")]


def test_green_ci_approves():
    sent = []
    out = run(["--approve"], checks=GREEN, sent=sent)
    check("a green CI lets the approval through",
          len(sent) == 1 and sent[0]["event"] == "APPROVE"
          and "approval withheld" not in out, out)


def test_red_ci_withholds_the_approval():
    sent = []
    checks = GREEN + [run_check("tests", conclusion="failure")]
    statuses = [{"context": "ci/legacy", "state": "error"}]
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD], checks=checks,
              statuses=statuses, sent=sent)
    body = sent[0]["body"] if sent else ""
    check("a red CI turns the approval into a COMMENT round with the CI line",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and sent[0]["commit_id"] == HEAD
          and body.startswith("Ronda 1 (abc1234). Sin comentarios")
          and body.endswith("**Para aprobar falta:**\n"
                            "- CI en verde: falla `ci/legacy`, `tests`")
          and "approval withheld: CI failure (ci/legacy, tests)" in out
          and "ci=failure" in out and "EXIT" not in out, out)


def test_pending_ci_withholds_the_approval():
    sent = []
    checks = GREEN + [run_check("deploy-preview", status="in_progress", conclusion=None)]
    findings = write("fci.json", [{"path": "app/models/user.rb", "line": 49,
                                   "body": "🔵 Conviene extraer el aviso a un método."}])
    out = run(["--approve", "--findings", findings], checks=checks, sent=sent)
    check("a pending CI turns it into a COMMENT round, suggestions inline",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and len(sent[0]["comments"]) == 1
          and sent[0]["body"].endswith("**Para aprobar falta:**\n"
                                       "- CI en verde: sigue corriendo `deploy-preview`")
          and mod.waits_only_for_ci(sent[0]["body"])
          and "approval withheld: CI pending" in out, out)
    dry = run(["--approve", "--dry-run"],
              statuses=[{"context": "ci/legacy", "state": "pending"}])
    check("the dry run shows the withheld approval before anything is sent",
          '"event": "COMMENT"' in dry and "approve=blocked-ci" in dry, dry)


def test_unreadable_ci_withholds_the_approval():
    sent = []
    out = run(["--approve"], ci="fails", sent=sent)
    check("a CI that cannot be read withholds the approval",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and "no se pudo leer el CI" in sent[0]["body"], out)


def test_a_ci_wait_is_not_repeated_at_the_same_head():
    sent = []
    at_head = [{"state": "COMMENTED", "commit_id": HEAD, "user": OURS,
                "body": "Ronda 1 (abc1234). Sin comentarios.\n\n"
                        "**Para aprobar falta:**\n- CI en verde: sigue corriendo `tests`"}]
    out = run(["--approve"], reviews=at_head, sent=sent,
              checks=[run_check("tests", status="queued", conclusion=None)])
    check("a second run while CI still waits sends no second round",
          not sent and "No review created" in out and "EXIT" not in out, out)


# --- retracting our approval ------------------------------------------

OUR_APPROVAL = {"id": 9001, "state": "APPROVED", "commit_id": "0ld" + "0" * 37,
                "user": OURS, "body": "Ronda 1 (0ld0000). Sin comentarios nuevos.",
                "submitted_at": "2026-01-02T10:00:00Z"}


def test_an_important_finding_retracts_our_approval():
    sent = []
    findings = write("fd.json", [{"path": "app/models/user.rb", "line": 49,
                                  "body": FINDING_BODY}])
    out = run(["--findings", findings, "--reviewed-sha", HEAD],
              reviews=[OUR_APPROVAL], sent=sent)
    dismissals = [item for item in sent if "dismiss" in item]
    check("a round with a 🟠 dismisses our standing approval after it is out",
          len(sent) == 2 and sent[0].get("event") == "COMMENT"
          and dismissals == [{"dismiss": 9001, "event": "DISMISS",
                              "message": "Retiro mi aprobación: la Ronda 2 encontró "
                                         "un problema crítico o importante. "
                                         "https://example.test/r/1"}]
          and "dismiss=1" in out and "EXIT" not in out, out)


def test_a_rejected_dismissal_leaves_the_approval_standing():
    sent = []
    findings = write("fd2.json", [{"path": "app/models/user.rb", "line": 49,
                                   "body": FINDING_BODY}])
    out = run(["--findings", findings], reviews=[OUR_APPROVAL], sent=sent,
              dismiss="fails")
    check("a dismissal GitHub rejects does not fail the run",
          len(sent) == 1 and sent[0].get("event") == "COMMENT"
          and "approval still standing" in out and "EXIT" not in out, out)


def test_open_threads_retract_our_approval():
    sent = []
    out = run(["--summary", write("sd.json", {"pendientes": ["`revisor-ajeno`: x"]})],
              reviews=[OUR_APPROVAL], review_threads=OPEN_THEIRS, sent=sent)
    check("a summary round while threads are open dismisses our approval",
          [item.get("dismiss") for item in sent] == [None, 9001]
          and "tiene pendientes que impiden aprobar" in sent[-1]["message"], out)


def test_a_suggestion_round_keeps_our_approval():
    sent = []
    findings = write("fd3.json", [{"path": "app/models/user.rb", "line": 49,
                                   "body": "🔵 Conviene extraer el aviso a un método."}])
    out = run(["--findings", findings], reviews=[OUR_APPROVAL], sent=sent)
    check("a round with only 🔵 and nothing open keeps our approval",
          len(sent) == 1 and "dismiss=0" in out, out)
    sent = []
    dismissed = {**OUR_APPROVAL, "state": "DISMISSED"}
    out = run(["--findings", write("fd4.json", [{"path": "app/models/user.rb",
                                                 "line": 49, "body": FINDING_BODY}])],
              reviews=[dismissed], sent=sent)
    check("an approval already dismissed is not dismissed again",
          len(sent) == 1 and "dismiss=0" in out, out)


# --- what a round lacks to be approved ---------------------------------


def gaps_of(body):
    _, _, tail = body.partition("**Para aprobar falta:**\n")
    return [line[2:] for line in tail.splitlines() if line.startswith("- ")]


def test_a_blocked_round_lists_every_gap_in_order():
    sent = []
    findings = write("fg.json", [{"path": "app/models/user.rb", "line": 49,
                                  "body": FINDING_BODY},
                                 {"path": "app/models/user.rb", "line": 50,
                                  "body": "🔵 Conviene extraer el aviso a un método."}])
    standing = [verdict("revisor-ajeno", "CHANGES_REQUESTED", "2026-01-03T10:00:00Z")]
    out = run(["--findings", findings, "--reviewed-sha", HEAD], sent=sent,
              reviews=standing, review_threads=OPEN_THEIRS,
              checks=GREEN + [run_check("tests", conclusion="failure")])
    body = sent[0]["body"] if sent else ""
    check("a 🟠, red CI, open threads and a change request list in order",
          body.startswith("Ronda 1 (abc1234). 2 comentarios nuevos, 1 importante.")
          and gaps_of(body) == [
              "Resolver 1 comentario crítico/importante de esta ronda",
              "CI en verde: falla `tests`",
              "3 hilos abiertos: `revisor-ajeno` (https://example.test/c/702), "
              "`revisor-ajeno` (https://example.test/c/703), "
              "`copilot-pull-request-reviewer[bot]` (https://example.test/c/701)",
              "Cambios pedidos por @revisor-ajeno sin atender"]
          and not mod.waits_only_for_ci(body), out)


def test_pending_ci_alone_is_one_gap():
    sent = []
    out = run(["--summary", write("sg.json", {"resueltos": ["`a.rb:1` — N+1"]})],
              sent=sent, checks=[run_check("tests", status="queued", conclusion=None)])
    body = sent[0]["body"] if sent else ""
    check("a round held only by a running CI has one gap",
          gaps_of(body) == ["CI en verde: sigue corriendo `tests`"]
          and mod.waits_only_for_ci(body), out)


def test_more_than_five_threads_are_cut():
    sent = []
    many = [gql_thread(f"revisor-{n}", cid=710 + n) for n in range(7)]
    out = run(["--summary", write("sm.json", {"resueltos": ["`a.rb:1` — N+1"]})],
              sent=sent, review_threads=many)
    gaps = gaps_of(sent[0]["body"]) if sent else []
    check("more than five open threads list five and +N más",
          len(gaps) == 1 and gaps[0].startswith("7 hilos abiertos: `revisor-0` (")
          and gaps[0].count("https://example.test/c/") == 5
          and gaps[0].endswith(") +2 más"), out)


def test_more_than_five_checks_are_cut():
    names = [f"e2e-reserva-{n}" for n in range(8)]
    listed = ", ".join(f"`{name}`" for name in names[:5])
    for conclusion, verb, status in (("failure", "falla", "completed"),
                                     (None, "sigue corriendo", "in_progress")):
        for count, tail in ((5, ""), (8, " +3 más")):
            sent = []
            checks = [run_check(n, status=status, conclusion=conclusion)
                      for n in names[:count]]
            out = run(["--summary", write("sc.json", {"resueltos": ["`a.rb:1` — N+1"]})],
                      sent=sent, checks=checks)
            gaps = gaps_of(sent[0]["body"]) if sent else []
            check(f"{count} checks that {verb} list five at most",
                  gaps == [f"CI en verde: {verb} {listed}{tail}"], out)


def test_only_suggestions_leave_no_gaps():
    sent = []
    findings = write("fs.json", [{"path": "app/models/user.rb", "line": 49,
                                  "body": "🔵 Conviene extraer el aviso a un método."}])
    out = run(["--findings", findings], sent=sent, checks=GREEN)
    body = sent[0]["body"] if sent else ""
    check("a round with only 🔵 says none blocks and lists no gaps",
          "1 comentario nuevo, ninguno bloquea el merge." in body
          and "Para aprobar falta" not in body, out)


def test_unknown_resolution_is_a_gap():
    sent = []
    out = run(["--summary", write("su.json", {"resueltos": ["`a.rb:1` — N+1"]})],
              sent=sent, graphql="error", comments=[])
    gaps = gaps_of(sent[0]["body"]) if sent else []
    check("thread resolution unknown is the last gap",
          gaps == ["Estado de los hilos sin verificar"], out)


# --- only the base's required checks gate ------------------------------


def ruleset(*contexts):
    return [{"type": "pull_request", "parameters": {}},
            {"type": "required_status_checks", "parameters": {
                "required_status_checks": [{"context": c} for c in contexts]}}]


def protected(*contexts):
    return {"name": "main", "protected": True, "protection": {
        "enabled": True, "required_status_checks": {"contexts": list(contexts)}}}


UNPROTECTED = {"name": "main", "protected": False}
REQUIRED = {"rules": ruleset("tests-required"), "branch": protected("rubocop")}


def test_a_red_required_check_withholds_the_approval():
    sent = []
    checks = [run_check("tests-required", conclusion="failure"), run_check("rubocop"),
              run_check("e2e-opcional", conclusion="failure")]
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD], checks=checks,
              sent=sent, **REQUIRED)
    body = sent[0]["body"] if sent else ""
    check("a red required check withholds it; the gap names only required ones",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and gaps_of(body) == ["CI en verde: falla `tests-required`"]
          and "ℹ️ CI: falla `e2e-opcional` (no requeridos)" in body, out)


def test_a_pending_required_check_withholds_the_approval():
    sent = []
    checks = [run_check("tests-required"),
              run_check("rubocop", status="in_progress", conclusion=None)]
    out = run(["--approve"], checks=checks, sent=sent, **REQUIRED)
    check("a required check still running withholds it",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and gaps_of(sent[0]["body"]) == ["CI en verde: sigue corriendo `rubocop`"], out)
    sent = []
    out = run(["--approve"], checks=[run_check("tests-required")], sent=sent, **REQUIRED)
    check("a required check with no run yet is pending",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and gaps_of(sent[0]["body"]) == ["CI en verde: sigue corriendo `rubocop`"], out)


def test_only_non_required_failures_still_approve():
    sent = []
    checks = [run_check("tests-required"), run_check("rubocop")] + [
        run_check(f"e2e-{n}", conclusion="failure") for n in range(7)]
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD], checks=checks,
              sent=sent, **REQUIRED)
    body = sent[0]["body"] if sent else ""
    check("non-required failures approve with a capped ℹ️ line",
          len(sent) == 1 and sent[0]["event"] == "APPROVE"
          and "ℹ️ CI: falla `e2e-0`, `e2e-1`, `e2e-2`, `e2e-3`, `e2e-4` +2 más "
              "(no requeridos)" in body
          and body.endswith("✅ CI requerido en verde · sin hilos abiertos · "
                            "sin cambios pedidos"), out)
    sent = []
    out = run(["--approve"], checks=checks, sent=sent, **REQUIRED)
    check("the ℹ️ line keeps a body on an approval that had nothing else to say",
          len(sent) == 1 and "ℹ️ CI" in sent[0].get("body", ""), out)


def test_a_base_with_no_required_checks_never_gates():
    sent = []
    checks = [run_check("tests", conclusion="failure"),
              run_check("lint", status="queued", conclusion=None)]
    out = run(["--approve", "--auto", "--reviewed-sha", HEAD], checks=checks,
              sent=sent, rules=[], branch=UNPROTECTED)
    body = sent[0]["body"] if sent else ""
    check("no required checks: the CI never withholds, ✅ leaves CI out",
          len(sent) == 1 and sent[0]["event"] == "APPROVE"
          and body.endswith("\n\n✅ sin hilos abiertos · sin cambios pedidos")
          and "warning" not in out, out)


def test_rulesets_and_classic_protection_combine():
    for name, answer in (("only rulesets", {"rules": ruleset("tests-required"),
                                            "branch": None}),
                         ("only protection", {"rules": None,
                                              "branch": protected("tests-required")})):
        sent = []
        out = run(["--approve"], checks=[run_check("tests-required", conclusion="failure"),
                                         run_check("rubocop", conclusion="failure")],
                  sent=sent, **answer)
        check(f"one readable source is enough ({name})",
              len(sent) == 1 and gaps_of(sent[0]["body"])
              == ["CI en verde: falla `tests-required`"] and "warning" not in out, out)
    sent = []
    out = run(["--approve"], checks=[run_check("tests-required"),
                                     run_check("rubocop", conclusion="failure")],
              sent=sent, **REQUIRED)
    check("both sources are required together",
          len(sent) == 1 and gaps_of(sent[0]["body"]) == ["CI en verde: falla `rubocop`"],
          out)


def test_unreadable_required_checks_gate_on_every_check():
    sent = []
    out = run(["--approve"], checks=[run_check("e2e-opcional", conclusion="failure")],
              sent=sent)
    check("neither source readable: any red check withholds it, with a warning",
          len(sent) == 1 and sent[0]["event"] == "COMMENT"
          and gaps_of(sent[0]["body"]) == ["CI en verde: falla `e2e-opcional`"]
          and "warning: could not read the checks main requires" in out, out)


def test_a_cancelled_rerun_does_not_hide_the_finished_run():
    sent = []
    runs = [{**run_check("Clasifica el riesgo"), "id": 1,
             "started_at": "2026-03-10T21:56:00Z"},
            {**run_check("Clasifica el riesgo", conclusion="cancelled"), "id": 2,
             "started_at": "2026-03-10T22:01:00Z"}]
    out = run(["--approve"], checks=runs, sent=sent)
    check("success at 21:56 then cancelled at 22:01 counts as success",
          len(sent) == 1 and sent[0]["event"] == "APPROVE", out)
    sent = []
    out = run(["--approve"], checks=[{**r, "conclusion": "cancelled"} for r in runs],
              sent=sent)
    check("a check whose runs were all cancelled is pending, never red",
          len(sent) == 1 and gaps_of(sent[0]["body"])
          == ["CI en verde: sigue corriendo `Clasifica el riesgo`"], out)


def main():
    print("post_review.py")
    for name, test in sorted(globals().items()):
        if name.startswith("test_") and callable(test):
            test()
    print()
    if failures:
        print(f"{len(failures)} failed: {', '.join(failures)}")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
