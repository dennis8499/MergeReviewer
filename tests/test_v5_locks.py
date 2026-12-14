"""Lock extraction remains conservative and works on both Python versions."""
import unittest
from types import SimpleNamespace
from tests.fixtures import ReviewFixture, api, git, workspace_report
import dependency_locks as locks
import review_dependencies
import review_policy
from review_validation import fixed_dependency_version


def samples(version):
    table = '[[package]]\nname = "a"\nversion = "' + version + '"\n'
    return {"Cargo.lock": table + 'source = "registry+https://example.invalid"\n',
            "uv.lock": table + 'source = { registry = "https://example.invalid" }\n',
            "poetry.lock": table + 'description = "numbers"\n',
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\npackages:\n  '@org/a@" + version + "':\n    resolution: {}\n",
            "yarn.lock": '"a@^1.0.0":\n  version "' + version + '"\n',
            "go.mod": "module m\n\ngo 1.20\nrequire (\n  example.org/a v" + version + " // indirect\n)\n",
            "go.sum": "example.org/a v" + version + "/go.mod h1:abc=\n"}


class LockFormats(unittest.TestCase):
    def test_only_extracted_tokens_are_exempt_from_manual_review(self):
        def snapshot(body):
            return SimpleNamespace(raw=lambda _: body.encode("utf-8"))
        for name, old in samples("1.0.0").items():
            new = samples("1.2.0")[name]
            with self.subTest(name=name):
                rows, residual = locks.changes(name, snapshot(old), snapshot(new))
                self.assertEqual(1, len(rows))
                self.assertFalse(residual)
                mixed = {
                    "Cargo.lock": new.replace("example.invalid", "mirror.invalid"),
                    "uv.lock": new.replace("example.invalid", "mirror.invalid"),
                    "poetry.lock": new.replace("numbers", "changed"),
                    "pnpm-lock.yaml": new.replace("resolution: {}", "resolution: {integrity: sha512-changed}"),
                    "yarn.lock": new.replace("^1.0.0", "^1.2.0"),
                    "go.mod": new.replace("go 1.20", "go 1.21"),
                    "go.sum": new.replace("abc=", "def="),
                }[name]
                combined, residual = locks.changes(name, snapshot(old), snapshot(mixed))
                self.assertEqual(rows, combined)
                self.assertTrue(residual)

    def test_versions_and_non_registry_fallbacks(self):
        for path, value in samples("1.0.0").items():
            with self.subTest(path=path):
                result = locks.inventory(path, value.encode())
                expected = "v1.0.0" if path.startswith("go.") else "1.0.0"
                self.assertEqual([expected], list(result.values()))
        berry = '__metadata:\n  version: 8\n\n"@org/a@npm:^2":\n  version: 2.1.1\n'
        self.assertEqual({"@org/a": "2.1.1"}, locks.inventory("yarn.lock", berry.encode()))
        for name, body in (("go.mod", samples("1.0.0")["go.mod"] + "replace x => ./local"),
                           ("yarn.lock", "a@workspace:foo:\n  version 1.2.3\n"),
                           ("yarn.lock", "alias@npm:foo@^1:\n  version 1.0.0\n"),
                           ("yarn.lock", 'a@owner/repo#main:\n  version "1.0.0"\n  resolved "git+https://example.invalid/repo.git#a1b2c3"\n'),
                           ("yarn.lock", 'a@^1:\n  version "1.0.0"\n  resolved "git+https://example.invalid/repo.git#a1b2c3"\n'),
                           ("poetry.lock", samples("1.2.x")["poetry.lock"]),
                           ("pnpm-lock.yaml", samples("1.2.x")["pnpm-lock.yaml"]),
                           ("pnpm-lock.yaml", "packages:\n  x@1.0.0:\n    resolution: {tarball: file:local.tgz}\n"),
                           ("poetry.lock", samples("1.0.0")["poetry.lock"] + '[package.source]\ntype = "git"\n'),
                           ("uv.lock", samples("1.0.0")["uv.lock"] + samples("1.0.1")["uv.lock"]),
                           ("pnpm-lock.yaml", "packages:\n  x@latest:\n"),
                           ("Cargo.lock", '[[package]]\nname = "x"\nversion = "1.0.0"\n')):
            with self.subTest(name=name), self.assertRaises(ValueError):
                locks.inventory(name, body.encode())


class FixedLocks(ReviewFixture):
    def test_new_and_previous_policies_rederive_different_obligations(self):
        git(self.repo, "switch", "main")
        for version in ("1.0.0", "1.2.0"):
            for name, value in samples(version).items():
                (self.repo / name).write_text(value, encoding="utf-8")
            git(self.repo, "add", ".")
            git(self.repo, "commit", "-m", "lock")
            if version == "1.0.0":
                git(self.repo, "switch", "feature")
                git(self.repo, "merge", "--ff-only", "main")
        ctx, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        candidates = manifest["dependency_candidates"]
        self.assertEqual(7, len(candidates))
        for row in candidates:
            self.assertEqual("package", row["kind"], row)
            self.assertEqual(None if row["ecosystem"] == "go" else "1.2.0", fixed_dependency_version(row["after"]))
        review_dependencies.verify(ctx, manifest, api)
        legacy = dict(manifest, review_policy={"version": review_policy.EVIDENCE_VERSION})
        prior = review_dependencies.candidates(ctx, legacy, api)
        self.assertEqual(4, len(prior))
        self.assertTrue(all(row["kind"] == "file" for row in prior))
        self.assertFalse(workspace_report.validate(self.draft(ctx, manifest), manifest, ctx)["review_complete"])
