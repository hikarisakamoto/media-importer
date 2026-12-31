"""The page's tables of plain words, checked against the codes the server can send.

`inbox.js` writes its tables as JSON object literals (`const STATES = {...};`). This test reads them out
of the served file and compares them with the server's own lists, so a new state or reason code fails
here until the page has words for it.
"""

import ast
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from media_inbox import auth, db, health, inventory, organise, server
from media_inbox.organise import Organiser

PACKAGE = Path(db.__file__).resolve().parent
PAGE = (PACKAGE / "inbox.js").read_text(encoding="utf-8")

# Reply codes the page answers with its words for the HTTP status rather than a sentence of their own:
# they say only that the request was malformed, refused, unknown, out of date or not possible now.
GENERIC = {"bad-request", "unauthorized", "forbidden", "not-found", "invalid-state",
           "unavailable", "unsupported", "account-request-denied"}


# Controls the server's table allows in a state but request_control() then refuses for every job the
# server leaves in that state: "verifying" always, "waiting-library" because organising wrote the job's
# library plan (rows in `files` with a final path) before it had to wait.
REFUSED = {"cancel": {"verifying", "waiting-library"}}
# Review and quarantine: refused while the job is held for the owner's check (it has a snapshot of its
# files: the organiser sets one with every reason it gives, and organising keeps it, so `duplicate`,
# `alternate-version` and `placement-failed` are held too), accepted when the job was set aside without
# one: with no reason (engine, provider, cancel?keep=1) or with a code passed to Queue.review_dispatch.
# The page cannot see the snapshot: it offers Cancel to a review with no reason or a reason in its
# SET_ASIDE list, and Inspect to the others.
UNCHECKED = {"cancel": {"review", "quarantine"}}


def table(name):
    """The JSON object literal assigned to `const <name>` in inbox.js."""
    match = re.search(rf"^const {name} = ", PAGE, re.MULTILINE)
    if not match:
        raise AssertionError(f"inbox.js has no table {name}")
    value, _ = json.JSONDecoder().raw_decode(PAGE, match.end())
    return value


def source(module_name):
    return ast.parse((PACKAGE / f"{module_name}.py").read_text(encoding="utf-8"))


def text(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def called(tree, names):
    """First string argument of every call to one of `names` (a class or function name)."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name in names and node.args and text(node.args[0]):
                found.add(text(node.args[0]))
    return found


def constants(tree):
    """Module-level names bound to a string, such as `PAUSED_BY_INBOX = "paused-by-inbox"`."""
    return {target.id: text(node.value) for node in tree.body if isinstance(node, ast.Assign) and text(node.value)
            for target in node.targets if isinstance(target, ast.Name)}


def keywords(tree, names):
    """String values passed as one of the keyword arguments `names`, written out or as a module constant."""
    bound = constants(tree)
    values = [kw.value for node in ast.walk(tree) if isinstance(node, ast.Call)
              for kw in node.keywords if kw.arg in names]
    return {text(value) or (bound.get(value.id) if isinstance(value, ast.Name) else None)
            for value in values} - {None}


def assigned(tree, name):
    """String constants assigned to a local variable `name`."""
    return {text(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets) and text(node.value)}


def function(tree, name):
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def strings(node):
    return {text(n) for n in ast.walk(node) if text(n)}


def coded_methods():
    """Queue methods that store a code their caller passes: {name: position of `code` after self}."""
    found = {}
    for node in ast.walk(source("db")):
        if isinstance(node, ast.FunctionDef):
            names = [arg.arg for arg in node.args.args][1:]
            if "code" in names:
                found[node.name] = names.index("code")
    return found


def passed(methods):
    """String constants passed as the `code` of one of `methods` anywhere in the package."""
    codes = set()
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in methods):
                at = methods[node.func.attr]
                args = [*node.args[at:at + 1], *(kw.value for kw in node.keywords if kw.arg == "code")]
                codes |= {text(arg) for arg in args if text(arg)}
    return codes


def job_codes():
    """Every fixed code the server stores on a job as `last_error_code` or `review_reason`."""
    codes = set(inventory.REVIEW | inventory.QUARANTINE)
    queue = source("db")
    codes |= keywords(queue, {"last_error_code"})
    # reject_source() stores only the codes of its allow-list.
    allowed = [node for node in ast.walk(function(queue, "reject_source")) if isinstance(node, ast.Set)]
    codes |= set().union(*(strings(node) for node in allowed))
    # Codes passed as plain arguments, such as review_dispatch(jid, "dispatch-refused").
    codes |= passed(coded_methods())
    for name in ("organise", "imports"):
        codes |= keywords(source(name), {"review_reason"})
    organise = source("organise")
    scan = function(organise, "_scan")
    codes |= assigned(scan, "reason")
    for node in ast.walk(scan):  # return "review", "<reason>", files
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and len(node.value.elts) == 3:
            if text(node.value.elts[0]) == "review":
                codes |= strings(node.value.elts[1])
    codes |= {text(node.value) for node in ast.walk(function(source("imports"), "_duplicate"))
              if isinstance(node, ast.Return) and node.value is not None and text(node.value)}
    validation = source("validation")
    codes |= called(validation, {"Validation"}) | assigned(validation, "stage")
    codes |= called(source("naming"), {"Plan", "_Review"}) | called(organise, {"Plan"})
    return codes


def reply_codes():
    """Every fixed code the server can put in a reply's "error" or "reason"."""
    codes = set()
    for name in ("server", "listener"):
        for node in ast.walk(source(name)):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if key is not None and text(key) in {"error", "reason"}:
                        # A literal, a {status: code}[status] lookup or DENIALS.get(status, "denied").
                        codes |= strings(value)
            elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
                # A reply written out as bytes, such as the listener's busy answer.
                codes |= {code.decode() for code in re.findall(rb'"(?:error|reason)"\s*:\s*"([a-z-]+)"', node.value)}
    # Codes held in the server's own tables, and those passed to Refused.
    codes |= set(server.REFUSALS) | set(server.DENIALS.values()) | called(source("server"), {"Refused"})
    codes |= called(source("db"), {"Capacity"})
    for name in ("direct", "torbox", "torbox_http"):
        codes |= called(source(name), {"Rejected"})
    codes |= called(source("security"), {"DestinationError"})
    codes |= called(source("inputs"), {"ValueError"})
    return codes


def offered(controls, action, state, reason, code=None):
    """The page's rule, as inbox.js `allowed()` states it."""
    set_aside = not reason or reason in table("SET_ASIDE")
    return (state in controls[action] or (action == "cancel" and state in UNCHECKED["cancel"] and set_aside)
            or (action == "pause" and state == "paused" and code in table("INBOX_PAUSED")))


class PageTables(unittest.TestCase):
    def test_every_health_check_has_a_name(self):
        # Jobs.handle answers {"configured": False} when no health checker is wired.
        self.assertEqual(set(table("CHECKS")), set(health.CHECKS) | {"configured"})

    def test_controls_match_the_server_table(self):
        controls = {action: set(states) for action, states in table("CONTROLS").items()}
        routed = re.search(r"\(([a-z|]+)\)\)\?$", server.JOB.pattern)[1].split("|")
        self.assertEqual(set(controls), set(routed))
        for action, states in controls.items():
            with self.subTest(action=action):
                refused, unchecked = REFUSED.get(action, set()), UNCHECKED.get(action, set())
                self.assertEqual(states | refused | unchecked, set(db._CONTROLS[action]))
                self.assertFalse(states & (refused | unchecked))

    def test_controls_match_what_the_server_accepts(self):
        controls = {action: set(states) for action, states in table("CONTROLS").items()}
        # Each state as the server leaves a job in it. Review and quarantine: set aside with no reason,
        # held with a snapshot (as the organiser and a failed placement leave it), and every code
        # review_dispatch() gives, made by calling it.
        dispatched = passed({"review_dispatch": coded_methods()["review_dispatch"]})
        cases = [(state, None) for state in sorted(db.STATES) if state not in {"review", "quarantine"}]
        cases += [(state, reason) for state in ("review", "quarantine") for reason in (None, "title")]
        cases += [("review", "placement-failed")] + [("review", code) for code in sorted(dispatched)]
        with tempfile.TemporaryDirectory() as folder:
            queue = db.Queue(Path(folder) / "inbox.sqlite")
            for n, (state, reason) in enumerate(cases):
                for action in controls:
                    job = queue.submit(f"example-{n}-{action}", submitter="test")
                    with queue._write() as conn:
                        if reason in dispatched:
                            conn.execute("UPDATE jobs SET state='resolving' WHERE id=?", (job,))
                        else:
                            conn.execute("UPDATE jobs SET state=?, review_reason=?, review_snapshot=? WHERE id=?",
                                         (state, reason, reason and "0" * 64, job))
                        if state == "waiting-library":
                            conn.execute("INSERT INTO files(job_id,path_in_job,final_path,role,size,state) "
                                         "VALUES(?,'media.mkv','Example (2001)/Example (2001).mkv','video',1,'planned')",
                                         (job,))
                    if reason in dispatched:
                        self.assertTrue(queue.review_dispatch(job, reason))
                    try:
                        queue.request_control(job, action)
                        accepted = True
                    except db.Conflict:
                        accepted = False
                    with self.subTest(action=action, state=state, reason=reason):
                        self.assertEqual(offered(controls, action, state, reason), accepted)
                    with queue._write() as conn:  # only one job may be organising at a time
                        conn.execute("UPDATE jobs SET state='cancelled', control=NULL WHERE id=?", (job,))

    def test_a_job_the_inbox_paused_offers_what_the_server_accepts(self):
        # The page knows such a job by its code (INBOX_PAUSED): the code the queue stores when the
        # engine poll pauses a download because a gate closed. A person's Pause then keeps it paused.
        controls = {action: set(states) for action, states in table("CONTROLS").items()}
        codes = set()
        with tempfile.TemporaryDirectory() as folder:
            queue = db.Queue(Path(folder) / "inbox.sqlite")
            for n, action in enumerate(sorted(controls)):
                job, key = queue.submit(f"example-held-{action}", submitter="test"), f"{n:016x}"
                with queue._write() as conn:
                    conn.execute("UPDATE jobs SET state='downloading', aria2_gid=?, dispatch_key=?, "
                                 "dispatch_status='confirmed' WHERE id=?", (key, key, job))
                queue.hold(job, key)
                row = queue.get(job)
                codes.add(row["last_error_code"])
                try:
                    queue.request_control(job, action)
                    accepted = True
                except db.Conflict:
                    accepted = False
                with self.subTest(action=action):
                    self.assertEqual(row["state"], "paused")
                    self.assertEqual(offered(controls, action, "paused", None, row["last_error_code"]), accepted)
        self.assertEqual(set(table("INBOX_PAUSED")), codes)

    def test_set_aside_reviews_are_the_ones_without_a_snapshot(self):
        dispatched = passed({"review_dispatch": coded_methods()["review_dispatch"]})
        self.assertIn("dispatch-refused", dispatched)  # the scan itself still finds the call
        self.assertEqual(set(table("SET_ASIDE")), dispatched)
        with tempfile.TemporaryDirectory() as folder:
            queue = db.Queue(Path(folder) / "inbox.sqlite")
            organiser = Organiser(SimpleNamespace(queue=queue, storage=SimpleNamespace(root=Path(folder))))
            for code in sorted(dispatched):
                with self.subTest(code=code):
                    job = queue.submit(f"example-{code}", submitter="test")
                    queue.transition(job, "resolving")
                    self.assertTrue(queue.review_dispatch(job, code))
                    row = queue.get(job)
                    self.assertEqual((row["state"], row["review_reason"], row["review_snapshot"]),
                                     ("review", code, None))
                    with self.assertRaises(db.Conflict):  # Inspect: POST /jobs/<id>/inspect answers 409
                        organiser.held(job)
                    queue.request_control(job, "cancel")

    def test_check_again_and_add_anyway_are_offered_where_the_server_accepts_them(self):
        self.assertEqual(set(table("RECHECK")), organise.RECHECK)
        self.assertEqual(set(table("ANYWAY")), organise.ANYWAY)
        self.assertLessEqual(organise.ANYWAY, organise.RECHECK)
        self.assertFalse(organise.RECHECK & set(table("SET_ASIDE")))
        self.assertTrue(server.REVIEW.fullmatch("/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/recheck"))
        self.assertIn("recheck", auth.DEVICE_ACTIONS)            # the page offers it to every device
        self.assertNotIn("fix", auth.DEVICE_ACTIONS)             # and this to the owner alone
        for reason in organise.ANYWAY:
            organise._fix({"title": "Example Film", "anyway": reason})
        label, advice = table("CHECKING")
        self.assertTrue(len(label) <= 30 and advice.endswith(".") and "owner" not in advice)

    def test_forget_is_offered_where_the_server_accepts_it_and_not_twice(self):
        # inbox.js offers Forget to the owner when the job's state is in FORGET and the server does not
        # report it "forgotten". The route is the server's own, and so is the flag it lists.
        self.assertTrue(server.FORGET.fullmatch("/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/forget"))
        forget = set(table("FORGET"))
        with tempfile.TemporaryDirectory() as folder:
            queue = db.Queue(Path(folder) / "inbox.sqlite")
            auth = SimpleNamespace(authorize=lambda request, action: "owner")
            api = server.Jobs(auth, SimpleNamespace(queue=queue), None, None)

            def listed(job):
                status, body = api.handle(None, "GET", "/api/v1/jobs/" + job)
                self.assertEqual(status, 200)
                return body["forgotten"]

            for state in sorted(db.STATES):
                job = queue.submit(f"example-forget-{state}", submitter="test")
                with queue._write() as conn:
                    conn.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
                with self.subTest(state=state):
                    self.assertFalse(listed(job))
                    status, _ = api.handle(None, "POST", f"/api/v1/jobs/{job}/forget")
                    self.assertEqual(state in forget, status == 200)
                    self.assertEqual(listed(job), status == 200)  # forgotten: the page offers it no more

    def test_every_state_has_a_label(self):
        states = table("STATES")
        self.assertEqual(set(states), set(db.STATES))
        for state, (label, advice) in states.items():
            with self.subTest(state=state):
                self.assertTrue(label and label != state and len(label) <= 30, label)
                self.assertTrue(advice == "" or (advice.endswith(".") and len(advice) <= 120), advice)

    def test_a_decided_job_has_its_own_words_in_the_states_that_can_be_decided(self):
        # server._shown says "decided" for these two states only; the page needs words for exactly them.
        decided, states = table("DECIDED"), table("STATES")
        shown = {state for state in db.STATES
                 if server._shown({"id": "J", "state": state, "cleared": 0, "title_hint": None,
                                   "review_action": "release"})["decided"]}
        self.assertEqual(set(decided), shown)
        for state, (label, advice) in decided.items():
            with self.subTest(state=state):
                self.assertTrue(label != states[state][0] and len(label) <= 30, label)
                self.assertTrue(advice.endswith(".") and len(advice) <= 120, advice)
                self.assertNotIn("owner", advice)  # nobody is asked for anything

    def test_every_job_code_has_a_sentence(self):
        reasons, codes = table("REASONS"), job_codes()
        self.assertGreater(len(codes), 50)  # the scan itself still finds the codes
        self.assertTrue({"retry-exhausted", "no-video", "head", "pack", "duplicate", "placement-held",
                         "provider-key-exposed", "confirmation-required", "dispatch-refused",
                         "placement-failed"} <= codes)
        self.assertEqual(sorted(codes - set(reasons)), [])
        self.assertEqual(sorted(set(reasons) - codes), [])
        for code, sentence in reasons.items():
            with self.subTest(code=code):
                self.assertTrue(sentence.endswith(".") and len(sentence) <= 120, sentence)

    def test_every_named_refusal_has_a_sentence(self):
        refusals, codes = table("REFUSALS"), reply_codes()
        self.assertTrue({"invalid-input", "rate-limit", "addon", "unsupported-source", "busy", "body-too-large",
                         "denied", "provider-disabled"} <= codes)
        self.assertEqual(sorted(codes - set(refusals) - GENERIC), [])
        self.assertEqual(sorted(set(refusals) & GENERIC), [])
        self.assertEqual(sorted(set(refusals) - codes), [])
        reasons = table("REASONS")
        for code, sentence in refusals.items():
            with self.subTest(code=code):
                self.assertTrue(sentence.endswith(".") and len(sentence) <= 120, sentence)
                # A code that is both a job reason and a refusal reads the same in both places.
                self.assertEqual(reasons.get(code, sentence), sentence)


if __name__ == "__main__":
    unittest.main()
