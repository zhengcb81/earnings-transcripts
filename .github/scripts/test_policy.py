"""Fast tests for change selection and prior release evidence."""

import importlib.util
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest


def load(name):
    path = Path(__file__).resolve().with_name(name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ci = load("ci_scope")
receipts = load("receipt")


class ModulePolicy(unittest.TestCase):
    def test_ci_receipt_change_does_not_select_business_receipt_tests(self):
        from unittest.mock import patch

        files = b".github/scripts/test_policy.py\0tests/test_business_receipt.py\0"
        with patch.object(ci, "git", return_value=files), patch.object(
            ci, "diff", return_value=[".github/scripts/receipt.py"]
        ):
            self.assertEqual(ci.module_plan("main", []), [".github/scripts/test_policy.py"])

    def test_references_and_explicit_paths(self):
        from unittest.mock import patch

        tracked = ["tests/test_render.py", "tests/test_taxes.py"]
        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(
                Path,
                "read_text",
                autospec=True,
                side_effect=lambda p, **kw: (
                    "from owner.invoice_lines import price"
                    if p.name == "test_taxes.py"
                    else "from owner.ui import draw"
                ),
            ),
        ):
            self.assertEqual(
                ci.select(["src/owner/invoice_lines.py"], tracked, []), [tracked[1]]
            )
            self.assertEqual(
                ci.select(
                    ["tests/test_render.py"], tracked, [tracked[0] + "::test_one"]
                ),
                [tracked[0]],
            )
        with self.assertRaises(ValueError):
            ci.select([], tracked, ["../external.py"])

    def test_release_inputs_include_changes_to_assets_tests_and_locks(self):
        self.assertTrue(ci.planning("docs/plans/card/progress.md"))
        self.assertFalse(ci.planning("tests/fixtures/spec.md"))
        self.assertFalse(ci.planning("skills/module/SKILL.md"))
        self.assertFalse(ci.planning("docs/plans/card/probe.py"))
        with tempfile.TemporaryDirectory() as folder:

            def fingerprint():
                script = Path(ci.__file__).resolve()
                return subprocess.check_output(
                    [sys.executable, "-B", str(script), "version"], cwd=folder
                )

            def commit(p, content):
                f = Path(folder) / p
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(content, encoding="utf-8")
                subprocess.run(["git", "add", "--", p], cwd=folder, check=True)
                subprocess.run(
                    [
                        "git",
                        "-c",
                        "user.name=CI",
                        "-c",
                        "user.email=ci@local.test",
                        "-c",
                        "commit.gpgsign=false",
                        "commit",
                        "-qm",
                        "case",
                    ],
                    cwd=folder,
                    check=True,
                )

            subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
            commit("source.py", "pass")
            orig = fingerprint()
            commit("docs/plans/sample/progress.md", "reviewed")
            self.assertEqual(orig, fingerprint())
            for path in [
                "uv.lock",
                "tests/test_contract.py",
                ".github/workflows/ci.yml",
            ]:
                commit(path, "changed")
                new = fingerprint()
                self.assertNotEqual(orig, new)
                orig = new

    def test_only_successful_full_job_in_matching_workflow_counts(self):
        env = {
            "GITHUB_REPOSITORY": "owner/project",
            "GITHUB_REF_NAME": "main",
            "GITHUB_RUN_ID": "99",
            "GITHUB_WORKFLOW_REF": "owner/project/.github/workflows/ci.yml@refs/heads/main",
        }
        base = {
            "id": 1,
            "conclusion": "success",
            "head_branch": "main",
            "head_repository": {"full_name": "owner/project"},
            "path": ".github/workflows/ci.yml",
            "html_url": "https://example.test/runs/1",
        }
        for name, status, expected in [
            ("Release verified abc", "success", base["html_url"]),
            ("Release verified abc", "cancelled", None),
            ("Release verified abc", "failure", None),
            ("Release verified abc", "skipped", None),
            ("Module tests", "success", None),
            ("Release verified old", "success", None),
        ]:

            def fetch(route):
                if "/jobs?" in route:
                    return {"jobs": [{"name": name, "conclusion": status}]}
                self.assertIn("event=workflow_dispatch&status=completed", route)
                return {"workflow_runs": [base]}

            self.assertEqual(receipts.previous("abc", env, fetch), expected)
        for change in [
            {"id": 99},
            {"head_repository": {"full_name": "fork/project"}},
            {"path": "other.yml"},
        ]:
            self.assertIsNone(
                receipts.previous(
                    "abc", env, lambda _route: {"workflow_runs": [base | change]}
                )
            )


if __name__ == "__main__":
    unittest.main()
