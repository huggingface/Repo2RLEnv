from __future__ import annotations

import json
import shutil

import pytest

from repo2rlenv.cli import main
from repo2rlenv.emitter import HarborTask, write_harbor_task
from repo2rlenv.quality.instruction_leaks import find_leaks

PATCH = """\
diff --git a/shop/cart.py b/shop/cart.py
--- a/shop/cart.py
+++ b/shop/cart.py
@@ -10,9 +10,15 @@ class Cart:
     def total(self):
-        self.check_stock(self.items)
-        return sum(item.price for item in self.items)
+        coupons = usable(self.coupons)
+        while coupons:
+            queue = queue[1:]
+        self.check_stock(self.items)
+        return sum(item.price for item in self.items) - best_discount(coupons)
+
+    def apply_coupon(self, code: str) -> None:
+        # Raises ValueError (expired codes) before the total changes.
+        if isinstance(code, str):
+            self.coupons.append(code)
+            self.used_codes.add(code)
diff --git a/examples/shop.py b/examples/shop.py
--- a/examples/shop.py
+++ b/examples/shop.py
@@ -1 +1,2 @@
 cart = Cart()
+cart.pay_later(card_number="4242")
diff --git a/docs/cart.md b/docs/cart.md
--- a/docs/cart.md
+++ b/docs/cart.md
@@ -1 +1,2 @@
 # Cart
+Set `coupon_limit = 3` to cap the coupons per cart.
"""
TESTS = ["tests/test_cart.py::TestCart::test_total_with_coupons[two-coupons]"]
COPIED = "return sum(item.price for item in self.items) - best_discount(coupons)"


def matched(text, tests=TESTS):
    return [(leak["rule"], leak["level"], leak["line"]) for leak in find_leaks(text, PATCH, tests)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Totals are wrong.\n\n`test_total_with_coupons` fails.", ("hidden_test_name", "fail", 3)),
        (f"Try this:\n```python\n    {COPIED}\n```", ("copied_line", "fail", 3)),
        (f"```diff\n+        {COPIED}\n```", ("copied_line", "fail", 2)),
        # A line quoted in a sentence may be there to say that it is wrong.
        ("It isn't enough to call `self.coupons.append(code)`.", ("copied_line", "review", 1)),
        ("```python\nqueue = queue[1:]\n```", ("copied_line", "review", 2)),
        # Long enough, but any program could contain it.
        ("```python\nif isinstance(code, str):\n```", ("copied_line", "review", 2)),
        (
            "```python\ndef apply_coupon(self, code: str) -> None:\n```",
            ("copied_line", "review", 2),
        ),
        (
            "# Raises ValueError (expired codes) before the total changes.",
            ("copied_line", "review", 1),
        ),
        ("Carts need an `apply_coupon` method.", ("new_identifier", "review", 1)),
        (
            "Totals are wrong.\n## Proposed fix\nAdd the price of all items, then take off the coupons.",
            ("fix_section", "review", 2),
        ),
    ],
)
def test_each_rule(text, expected):
    assert matched(text) == [expected]


@pytest.mark.parametrize(
    "text",
    [
        "A cart with two coupons should cost 8, not 10.",
        "```python\ncart.coupons.append('SAVE2')\nassert cart.total() == 8\n```",
        # Example code uses the requested API, and removed code isn't the answer.
        "```python\ncart.apply_coupon('SAVE2')\n```",
        "`return sum(item.price for item in self.items)` ignores coupons.",
        "self.check_stock(self.items)",
        "## Changes\nCustomers can now pay less.",
        # Too short to mean anything: a line under 16 characters, words under 4.
        "```python\nwhile coupons:\n```",
        "## Fix\nUse sum() for this.",
        # Documentation and example programs aren't the answer.
        "Set `coupon_limit = 3` to cap the coupons per cart.",
        '```python\ncart.pay_later(card_number="4242")\n```',
        "test_total_with_coupons_and_tax already passes.",
        "See tests/test_total_with_coupons.py for examples.",
        "",
    ],
)
def test_legitimate_text_is_not_reported(text):
    assert matched(text) == []


@pytest.mark.parametrize(
    ("test", "text", "level"),
    [
        ("tests/test_cart.py::test_total[a > b]", "test_total fails", "fail"),
        ("example.com/shop::TestTotal/two_coupons", "TestTotal fails", "fail"),
        ("tests.test_cart.CartTests.test_total", "test_total fails", "fail"),
        ("shop/lib/shop::tests::total_with_coupons", "total_with_coupons fails", "fail"),
        (
            "src/cart.test.ts > Cart > applies the best coupon",
            "It applies the best coupon.",
            "review",
        ),
    ],
)
def test_test_id_formats(test, text, level):
    assert matched(text, tests=[test]) == [("hidden_test_name", level, 1)]


@pytest.fixture
def add_task(tmp_path):
    pytest.importorskip("harbor")

    def add(name, instruction="A cart with two coupons should cost 8."):
        return write_harbor_task(
            HarborTask(
                name=name,
                org="tests",
                description="Example",
                instruction=instruction,
                oracle_diff=PATCH,
                repo2env={},
                environment_dockerfile="FROM python:3.12-slim\n",
                test_script="#!/bin/bash\nexit 0\n",
                aux_files={"tests/f2p.json": json.dumps(TESTS)},
            ),
            tmp_path / "dataset",
        )

    return add


def run(capsys, dataset, *flags):
    code = main(["quality", "instruction-leaks", str(dataset), *flags])
    return code, capsys.readouterr().out


def test_report_hides_the_matched_text_by_default(add_task, capsys):
    dataset = add_task("leak", f"test_total_with_coupons fails.\n\n    {COPIED}").parent
    code, output = run(capsys, dataset)
    row = json.loads(output)["tasks"][0]
    assert code == 1
    assert (row["task"], row["status"], row["not_checked"]) == ("tests/leak", "fail", [])
    assert row["checksum"]
    assert row["findings"][1] == {
        "rule": "copied_line",
        "level": "fail",
        "file": "instruction.md",
        "line": 3,
    }
    assert "best_discount" not in output
    assert "test_total_with_coupons" not in output

    code, output = run(capsys, dataset, "--show-excerpts")
    assert code == 1
    excerpts = [leak["excerpts"] for leak in json.loads(output)["tasks"][0]["findings"]]
    assert excerpts == [["test_total_with_coupons"], [COPIED], ["best_discount"]]


def test_only_failures_and_unchecked_tasks_set_the_exit_code(add_task, capsys):
    dataset = add_task("clean").parent
    add_task("ambiguous", "Carts need an `apply_coupon` method.")
    code, output = run(capsys, dataset)
    report = json.loads(output)
    assert code == 0
    assert (report["total"], report["review"], report["no_match"]) == (2, 1, 1)


@pytest.mark.parametrize(
    ("file", "content", "problem"),
    [
        ("instruction.md", None, "instruction.md is missing"),
        ("instruction.md", " \n", "instruction.md is empty"),
        ("solution/patch.diff", None, "solution/patch.diff is missing"),
        ("solution/patch.diff", "not a diff", "solution/patch.diff has no code changes to compare"),
        ("tests/f2p.json", None, "tests/f2p.json is missing"),
        ("tests/f2p.json", "[]", "tests/f2p.json does not list any test names"),
        ("tests/f2p.json", '["  "]', "tests/f2p.json does not list any test names"),
        ("tests/f2p.json", "{", "tests/f2p.json does not list any test names"),
    ],
)
def test_missing_evidence_is_not_reported_as_checked(add_task, capsys, file, content, problem):
    broken = add_task("broken")
    add_task("clean")
    (broken / file).unlink()
    if content is not None:
        (broken / file).write_text(content)
    code, output = run(capsys, broken.parent)
    report = json.loads(output)
    assert code == 1
    assert (report["incomplete"], report["no_match"]) == (1, 1)
    row = report["tasks"][0]
    assert row["status"] == "incomplete"
    assert problem in row["not_checked"]


def test_leaks_are_still_found_when_evidence_is_missing(add_task, capsys):
    task = add_task("leak", "test_total_with_coupons fails.")
    shutil.rmtree(task / "solution")
    row = json.loads(run(capsys, task)[1])["tasks"][0]
    assert row["status"] == "fail"
    assert row["not_checked"] == ["solution/patch.diff is missing"]


def test_malformed_task_does_not_stop_the_report(add_task, capsys):
    broken = add_task("broken")
    add_task("clean")
    (broken / "task.toml").write_text("task = 1\n")
    code, output = run(capsys, broken.parent)
    rows = json.loads(output)["tasks"]
    assert code == 1
    assert (rows[0]["task"], rows[0]["checksum"], rows[0]["status"]) == (
        "broken",
        None,
        "incomplete",
    )
    assert rows[1]["status"] == "no_match"


def test_directory_without_tasks(tmp_path, capsys):
    code, output = run(capsys, tmp_path)
    assert code == 1
    assert "No task.toml files" in json.loads(output)["error"]
