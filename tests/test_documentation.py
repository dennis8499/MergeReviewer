from __future__ import annotations
import json
from pathlib import Path
import re
import tempfile
import unittest
from urllib.parse import unquote
import zipfile
import shutil

from tests.support import load_module, run_git as git, run_python, write_text

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/merge-reviewer"


class DocumentationPackageTests(unittest.TestCase):
    def assert_markdown_links_resolve(self, documents):
        for document in documents:
            content = document.read_text(encoding="utf-8")
            for target in re.findall(r"\[[^\]]+\]\(([^)]+)\)", content):
                if target.startswith(("http:", "https:")):
                    continue
                relative, separator, anchor = target.partition("#")
                linked = document.parent / unquote(relative) if relative else document
                self.assertTrue(linked.is_file(), f"{document}: {target}")
                if not separator or linked.suffix.lower() != ".md":
                    continue
                headings = re.findall(r"^#{1,6} +(.+)$", linked.read_text(encoding="utf-8"), re.MULTILINE)
                anchors = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings}
                self.assertIn(unquote(anchor), anchors, f"{document}: {target}")

    def test_help_does_not_write_bytecode_into_the_installed_skill(self):
        with tempfile.TemporaryDirectory(prefix="reviewer-bytecode-") as name:
            skill = Path(name) / "merge-reviewer"
            shutil.copytree(SKILL, skill, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            for command in ("git_review_context.py", "review_workspace.py", "review_report.py"):
                result = run_python(skill / "scripts" / command, "--help")
                self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual([], list(skill.rglob("*.pyc")))

    def test_source_markdown_links_and_heading_anchors_resolve(self):
        self.assert_markdown_links_resolve([ROOT / "README.md", *SKILL.rglob("*.md")])

    def test_installable_zip_contains_guide_and_no_retired_modules_and_runs_branches(self):
        release = load_module("documentation_release", ROOT / "scripts/package_release.py")
        with tempfile.TemporaryDirectory(prefix="guide-package-test-") as name:
            root = Path(name).resolve()
            archive = release.build_release(tag="v" + (SKILL / "VERSION").read_text(encoding="utf-8").strip(), version_file=SKILL / "VERSION",
                                             skill_dir=SKILL, output_dir=root / "dist")
            with zipfile.ZipFile(archive) as zipped:
                names = set(zipped.namelist())
                for relative in ("references/usage.md", "references/report-style.md", "references/review-rules.md",
                                 "references/dependency-review.md",
                                 "references/workspace-review.md", "scripts/review_workspace.py", "scripts/workspace_report.py"):
                    self.assertIn("merge-reviewer/" + relative, names)
                self.assertFalse(any("receipt_runtime/" in n or "delivery_binding" in n or "legacy_group_review" in n for n in names))
                self.assertNotIn("merge-reviewer/references/claude-code-style.md", names)
                for module in ("review_flow.py", "review_coordinator.py", "contract_boundary.py",
                               "review_diagnostics.py", "review_authoring.py", "report_receipt.py"):
                    self.assertIn("merge-reviewer/scripts/" + module, names)
                self.assertIn("merge-reviewer/references/session-workflow.md", names)
                self.assertIn("merge-reviewer/references/contract-boundaries.md", names)
                zipped.extractall(root / "installed")
            self.assert_markdown_links_resolve((root / "installed").rglob("*.md"))
            repo = root / "OrderService"
            git(root, "init", "-b", "main", str(repo))
            git(repo, "config", "user.name", "Guide Test")
            git(repo, "config", "user.email", "guide@example.invalid")
            write_text(repo / "app.py", "ready = False\n")
            git(repo, "add", ".")
            git(repo, "commit", "-m", "baseline")
            git(repo, "switch", "-c", "feature/payment")
            write_text(repo / "app.py", "ready = True\n")
            git(repo, "add", ".")
            git(repo, "commit", "-m", "change")
            scripts = root / "installed/merge-reviewer/scripts"
            prepared = run_python(scripts / "git_review_context.py", "--workspace", str(repo),
                                  "--project", "OrderService", "--base", "main", "--head", "feature/payment", "--pretty")
            self.assertEqual(0, prepared.returncode, prepared.stderr)
            manifest = json.loads(prepared.stdout)
            owned = Path(manifest["context_dir"])
            try:
                self.assertFalse(manifest["extension_enabled"])
                self.assertEqual([manifest["selected_repo"]], manifest["seed_repos"])
                inventory = run_python(scripts / "review_workspace.py", "inventory", "--context-dir", str(owned))
                self.assertEqual(0, inventory.returncode, inventory.stderr)
                self.assertIn("app.py", inventory.stdout)
                seed = next(r for r in manifest["repositories"] if r["id"] == manifest["selected_repo"])
                requests = owned / "reads.json"
                write_text(requests, json.dumps([{"repo": seed["id"], "path": "app.py"}]))
                batch = run_python(scripts / "review_workspace.py", "batch-read", "--context-dir", str(owned),
                                   "--requests-file", str(requests))
                self.assertEqual(0, batch.returncode, batch.stderr)
                self.assertEqual(seed["sources"]["head"]["ref"], json.loads(batch.stdout)["reads"][0]["ref"])
                requests = owned / "searches.json"
                write_text(requests, json.dumps([{"query": "ready", "repo": [seed["id"]]}]))
                batch = run_python(scripts / "review_workspace.py", "batch-search", "--context-dir", str(owned),
                                   "--requests-file", str(requests))
                self.assertEqual(0, batch.returncode, batch.stderr)
                self.assertEqual("complete", json.loads(batch.stdout)["searches"][0]["status"])
                draft = {
                    "schema": "merge-reviewer-workspace-result/v3",
                    "summary": "已完成安裝套件的固定證據測試。",
                    "coverage": [{**row, "status": "reviewed", "evidence": [{
                        **row, "ref": seed["sources"][row["source"]]["ref"], "line_start": 1, "line_end": 1,
                    }]} for row in manifest["required_coverage"]],
                    "findings": [], "next_steps": [], "tests_executed": [],
                    "tests_not_executed": ["僅驗證 helper，未執行模型審查。"], "limitations": [],
                }
                draft["findings"] = [{
                    "id": "F-001", "priority": "P1", "title": "就緒狀態過早開啟",
                    "impact": "尚未準備完成就開始接收請求。", "trigger": "服務在初始化前讀取就緒狀態。",
                    "expected": "完成初始化後才開啟就緒狀態。", "actual": "就緒狀態在初始化前已開啟。",
                    "recommendation": "將狀態切換移至初始化完成後。", "owner": "開發",
                    "scenario_source": "code-derived", "evidence": [dict(draft["coverage"][0]["evidence"][0])],
                }]
                write_text(owned / "draft.json", json.dumps(draft, ensure_ascii=False))
                published = run_python(scripts / "review_report.py", "--context-dir", str(owned),
                                       "--result", str(owned / "draft.json"))
                self.assertEqual(0, published.returncode, published.stderr)
                markdown = Path(published.stdout.strip())
                self.assertTrue(markdown.is_file())
                self.assertEqual(repo / "review-reports", markdown.parent)
                self.assertEqual([markdown], list(markdown.parent.iterdir()))
                base, head = seed["sources"]["base"]["ref"], seed["sources"]["head"]["ref"]
                self.assertRegex(markdown.name, rf"^merge-review-\d{{8}}T\d{{12}}Z-{base[:8]}-{head[:8]}\.md$")
                text = markdown.read_text(encoding="utf-8")
                self.assertIn(f"| 基礎分支 | `main` | `refs/heads/main` | `{base[:8]}` |", text)
                self.assertIn(f"| 比較分支 | `feature/payment` | `refs/heads/feature/payment` | `{head[:8]}` |", text)
                self.assertNotIn("技術附錄", text)
                self.assertIn("逐檔覆蓋", text)
                self.assertIn("### F-001｜[P1] 就緒狀態過早開啟", text)
                self.assertEqual(["問題描述", "重現原因", "預期結果", "實際結果", "證據", "建議改善方式"],
                                 re.findall(r"^\*\*([^*]+)\*\*$", text, flags=re.MULTILINE))
                self.assertIn(f"`OrderService/app.py:1–1`（來源：`head`；固定版本：`{head}`）", text)
                self.assertIn("\n```\nready = True\n```\n", text)
                self.assertIn("依程式推導，未實際重現", text)
                self.assertIn("僅驗證 helper，未執行模型審查。", text)
            finally:
                if owned.exists():
                    cleaned = run_python(scripts / "review_session.py", "cleanup", "--context-dir", str(owned))
                    self.assertEqual(0, cleaned.returncode, cleaned.stderr)
            self.assertFalse(owned.exists())
