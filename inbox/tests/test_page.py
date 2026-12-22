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

from media_inbox import db, health, inventory, server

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
# Review and quarantine: refused while the job is held for the owner's check (the organiser sets a reason
# and a snapshot together), accepted when the job was set aside without either. The page offers Cancel
# only to the second kind, which it tells by the missing reason.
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


def keywords(tree, names):
    """String values passed as one of the keyword arguments `names`."""
    return {text(kw.value) for node in ast.walk(tree) if isinstance(node, ast.Call)
            for kw in node.keywords if kw.arg in names and text(kw.value)}


def assigned(tree, name):
    """String constants assigned to a local variable `name`."""
    return {text(node.value) for node in ast.walk(tree) if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == name for t in node.targets) and text(node.value)}


def function(tree, name):
    return next(node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name == name)


def strings(node):
    return {text(n) for n in ast.walk(node) if text(n)}


def job_codes():
    """Every fixed code the server stores on a job as `last_error_code` or `review_reason`."""
    codes = set(inventory.REVIEW | inventory.QUARANTINE)
    queue = source("db")
    codes |= keywords(queue, {"last_error_code"})
    # reject_source() stores only the codes of its allow-list.
    allowed = [node for node in ast.walk(function(queue, "reject_source")) if isinstance(node, ast.Set)]
    codes |= set().union(*(strings(node) for node in allowed))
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
                        if isinstance(value, ast.Subscript) and isinstance(value.value, ast.Dict):
                            value = value.value  # {400: "bad-request", ...}[status]
                        codes |= {text(value)} if text(value) else {
                            text(v) for v in getattr(value, "values", []) if text(v)}
            elif isinstance(node, ast.Constant) and isinstance(node.value, bytes):
                # A reply written out as bytes, such as the listener's busy answer.
                codes |= {code.decode() for code in re.findall(rb'"(?:error|reason)"\s*:\s*"([a-z-]+)"', node.value)}
    codes |= called(source("db"), {"Capacity"})
    for name in ("direct", "torbox", "torbox_http"):
        codes |= called(source(name), {"Rejected"})
    codes |= called(source("security"), {"DestinationError"})
    codes |= called(source("inputs"), {"ValueError"})
    return codes


def offered(controls, action, state, reason):
    """The page's rule, as inbox.js `allowed()` states it."""
    return state in controls[action] or (action == "cancel" and state in UNCHECKED["cancel"] and not reason)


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
        # Each state as the server leaves a job in it; review and quarantine both ways.
        cases = [(state, None) for state in sorted(db.STATES) if state not in {"review", "quarantine"}]
        cases += [(state, reason) for state in ("review", "quarantine") for reason in (None, "title")]
        with tempfile.TemporaryDirectory() as folder:
            queue = db.Queue(Path(folder) / "inbox.sqlite")
            for n, (state, reason) in enumerate(cases):
                for action in controls:
                    job = queue.submit(f"example-{n}-{action}", submitter="test")
                    with queue._write() as conn:
                        conn.execute("UPDATE jobs SET state=?, review_reason=?, review_snapshot=? WHERE id=?",
                                     (state, reason, reason and "0" * 64, job))
                        if state == "waiting-library":
                            conn.execute("INSERT INTO files(job_id,path_in_job,final_path,role,size,state) "
                                         "VALUES(?,'media.mkv','Example (2001)/Example (2001).mkv','video',1,'planned')",
                                         (job,))
                    try:
                        queue.request_control(job, action)
                        accepted = True
                    except db.Conflict:
                        accepted = False
                    with self.subTest(action=action, state=state, reason=reason):
                        self.assertEqual(offered(controls, action, state, reason), accepted)
                    with queue._write() as conn:  # only one job may be organising at a time
                        conn.execute("UPDATE jobs SET state='cancelled', control=NULL WHERE id=?", (job,))

    def test_every_state_has_a_label(self):
        states = table("STATES")
        self.assertEqual(set(states), set(db.STATES))
        for state, (label, advice) in states.items():
            with self.subTest(state=state):
                self.assertTrue(label and label != state and len(label) <= 30, label)
                self.assertTrue(advice == "" or (advice.endswith(".") and len(advice) <= 120), advice)

    def test_every_job_code_has_a_sentence(self):
        reasons, codes = table("REASONS"), job_codes()
        self.assertGreater(len(codes), 50)  # the scan itself still finds the codes
        self.assertTrue({"retry-exhausted", "no-video", "head", "pack", "duplicate", "placement-held",
                         "provider-key-exposed", "confirmation-required"} <= codes)
        self.assertEqual(sorted(codes - set(reasons)), [])
        self.assertEqual(sorted(set(reasons) - codes), [])
        for code, sentence in reasons.items():
            with self.subTest(code=code):
                self.assertTrue(sentence.endswith(".") and len(sentence) <= 120, sentence)

    def test_every_named_refusal_has_a_sentence(self):
        refusals, codes = table("REFUSALS"), reply_codes()
        self.assertTrue({"invalid-input", "rate-limit", "addon", "unsupported-source", "busy"} <= codes)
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
