"""The page's tables of plain words, checked against the codes the server can send.

`inbox.js` writes its tables as JSON object literals (`const STATES = {...};`). This test reads them out
of the served file and compares them with the server's own lists, so a new state or reason code fails
here until the page has words for it.
"""

import ast
import json
import re
import unittest
from pathlib import Path

from media_inbox import db, inventory

PACKAGE = Path(db.__file__).resolve().parent
PAGE = (PACKAGE / "inbox.js").read_text(encoding="utf-8")

# Reply codes the page answers with its words for the HTTP status rather than a sentence of their own:
# they say only that the request was malformed, refused, unknown, out of date or not possible now.
GENERIC = {"bad-request", "unauthorized", "forbidden", "not-found", "invalid-state",
           "unavailable", "unsupported", "account-request-denied"}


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


class PageTables(unittest.TestCase):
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
