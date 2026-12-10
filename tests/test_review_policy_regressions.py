"""Regression cases for fixed evidence, dependency inputs and publication."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tests.fixtures import ReviewFixture, api, review_report, workspace, workspace_report
from tests.support import run_git as git, write_text
from tests.test_dependency_policy import maven_driver, maven_pom, maven_reactor_upgrade, nuget_project

import dependency_formats
import report_receipt
import review_authoring
import review_coordinator as coordinator
import review_dependencies
import review_flow
import review_policy
import review_runtime


def citation(manifest, source, path):
    seed = workspace.repository(manifest, manifest["selected_repo"])
    return {"repo": seed["id"], "source": source, "path": path, "ref": seed["sources"][source]["ref"]}


@mock.patch.object(review_policy, "VERSION", review_policy.OVERRIDE_VERSION)
class ReviewPolicyRegressions(ReviewFixture):
    """Replay captured v2 dependency obligations and decisions."""
    def write_commit(self, files, message):
        for name, value in files.items():
            if value is None:
                (self.repo / name).unlink()
            elif isinstance(value, bytes):
                (self.repo / name).write_bytes(value)
            else:
                write_text(self.repo / name, value)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", message)

    def change_inputs(self, before, after):
        git(self.repo, "switch", "main")
        self.write_commit(before, "Initial review inputs")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.write_commit(after, "Change review inputs")

    def start_session(self):
        args = review_flow.parser().parse_args(
            ["start", "--workspace", str(self.repo), "--project", str(self.repo),
             "--base", "main", "--head", "feature", "--runtime-root", str(self.root / "r"), "--no-fetch"]
        )
        value = review_flow.start(args)
        context = Path(value["context_dir"])
        return context, Path(value["runtime_root"]), value["request_id"], workspace.load(context)

    def manual_capture(self):
        return self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")

    def manual_publish(self, context, draft):
        path = context / "draft.json"
        coordinator.atomic(path, draft)
        return review_report.publish_report(context, path, self.root / "manual-reports", cleanup_context=False)

    def make_draft(self, context, manifest):
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        return draft

    def dependency_review(self, manifest, candidate, *, status="reviewed"):
        row = {"candidate_id": candidate["id"], "status": status, "reason": "Compared the fixed inputs."}
        if status == "reviewed":
            row.update(method="local", evidence=[citation(manifest, candidate["sources"][-1], candidate["paths"][0])])
            if candidate["kind"] == "file":
                row["package_changes"] = [{"package": "fixture-package", "before_version": "1.0", "after_version": "2.0",
                                           "reason": "Verified in the fixed declaration."}]
            else:
                for side in ("before", "after"):
                    fixed = candidate[side]
                    if fixed and fixed["basis"] == "declared" and not fixed.get("local_path"):
                        row[side + "_version"] = fixed["version"]
        return row

    def pending_confirmation(self, index, candidate):
        return {"id": f"Q-{index:03}", "title": "Verify the dependency", "reason": "Upstream evidence is pending.",
                "missing_evidence": "Release notes", "verification": "Review the package release.",
                "owner": "開發", "dependency_candidate_id": candidate["id"],
                "related_changes": candidate["related_changes"]}

    def test_maven_reactor_version_decisions_reach_both_publishers(self):
        before, after = maven_reactor_upgrade()
        self.change_inputs(before, after)
        path, = after
        config = "reactor/.mvn/maven.config"
        pipeline = ".gitlab-ci.yml"

        def draft_with_decision(context, manifest):
            candidate, = manifest["dependency_candidates"]
            self.assertEqual(("maven", "file", path, [path]),
                             (candidate["ecosystem"], candidate["kind"], candidate["target"], candidate["paths"]))
            repo = workspace.repository(manifest, manifest["selected_repo"])
            for side, value in (("base", "1.0.0"), ("merge-preview", "2.0.0")):
                self.assertIn(f"<driver.version>{value}</driver.version>".encode(),
                              workspace.fixed_bytes(context, repo, side, path, api))
                self.assertIn(b"-Ddriver.version=3.0.0", workspace.fixed_bytes(context, repo, side, config, api))
                self.assertIn(b"- cd reactor\n    - mvn package", workspace.fixed_bytes(context, repo, side, pipeline, api))
            draft = self.make_draft(context, manifest)
            draft["dependency_reviews"] = [{
                "candidate_id": candidate["id"], "status": "unchanged",
                "reason": "CI 的根入口套用固定設定，生效版本為 3.0.0 → 3.0.0。",
                "evidence": [citation(manifest, side, item) for side in ("base", "merge-preview")
                             for item in (path, config, pipeline)],
            }]
            return draft, candidate

        context, runtime, request, manifest = self.start_session()
        draft, candidate = draft_with_decision(context, manifest)
        pending = self.pending_confirmation(1, candidate)
        pending.update(reason="需要確認 Maven 建置入口。", missing_evidence="實際建置工作目錄。",
                       verification="核對固定 CI 工作目錄與 Maven 設定。")
        unresolved = {**draft, "pending_confirmations": [pending],
                      "dependency_reviews": [self.dependency_review(manifest, candidate, status="pending")]}
        coordinator.atomic(context / "draft.json", unresolved)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(3, code, checked)
        self.assertEqual(1, checked["remaining_counts"]["pending_confirmation_count"])
        self.assertFalse(workspace_report.validate(unresolved, manifest, context)["review_complete"])
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(0, code, checked)
        published, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, published)
        self.assertTrue(published["review_outcome"]["review_complete"])

        manual_context, manual = self.manual_capture()
        manual_draft, manual_candidate = draft_with_decision(manual_context, manual)
        self.assertEqual(candidate, manual_candidate)
        manual_report = self.manual_publish(manual_context, manual_draft)
        for report in (Path(published["report_path"]), manual_report):
            contents = report.read_text(encoding="utf-8")
            self.assertIn("3.0.0 → 3.0.0", contents)
            self.assertIn(f"- {candidate['id']} ", contents)

    def test_stale_reactor_candidates_require_fresh_session_and_manual_capture(self):
        before, after = maven_reactor_upgrade()
        self.change_inputs(before, after)
        recognize = review_dependencies.candidates

        def previous_candidates(*args, **kwargs):
            row, = recognize(*args, **kwargs)
            stale = {key: value for key, value in row.items() if key != "reason"}
            stale.update(kind="package", package="org.demo:driver", group="compile/jar",
                         before={"version": "1.0.0", "basis": "pinned"},
                         after={"version": "2.0.0", "basis": "pinned"})
            return [stale]

        # Capture the pre-fix result through both entry points so their saved input hashes agree.
        with mock.patch.object(review_dependencies, "candidates", side_effect=previous_candidates):
            old_context, runtime, old_request, old_manifest = self.start_session()
            old_manual, old_manual_manifest = self.manual_capture()

        def save_draft(context, manifest):
            candidate, = manifest["dependency_candidates"]
            draft = self.make_draft(context, manifest)
            draft["dependency_reviews"] = [{
                **self.dependency_review(manifest, candidate, status="reviewed"),
                "before_version": "1.0.0", "after_version": "2.0.0",
            }]
            return draft

        coordinator.atomic(old_context / "draft.json", save_draft(old_context, old_manifest))
        with self.assertRaisesRegex(ValueError, "Frozen dependency candidates differ"):
            review_flow.finish(runtime, old_request)
        with self.assertRaisesRegex(ValueError, "Frozen dependency candidates differ"):
            self.manual_publish(old_manual, save_draft(old_manual, old_manual_manifest))

        new_context, _, new_request, new_manifest = self.start_session()
        new_manual, new_manual_manifest = self.manual_capture()
        self.assertNotEqual(old_request, new_request)
        self.assertNotEqual(old_context, new_context)
        self.assertNotEqual(old_manual, new_manual)
        self.assertEqual(new_manifest["dependency_candidates"], new_manual_manifest["dependency_candidates"])
        current, = new_manifest["dependency_candidates"]
        self.assertEqual(("file", list(after)), (current["kind"], current["paths"]))

    def test_workspace_package_version_cannot_be_overridden(self):
        member = "packages/sample/package.json"
        self.change_inputs({"package.json": '{"workspaces":["packages/*"]}',
                            member: '{"name":"sample","version":"1.0.0"}'},
                           {member: '{"name":"sample","version":"2.0.0"}'})
        context, runtime, request, manifest = self.start_session()
        candidate, = manifest["dependency_candidates"]
        self.assertEqual(member, candidate["after"]["local_path"])
        draft = self.make_draft(context, manifest)
        for status in ("reviewed", "pending"):
            with self.subTest(status=status):
                row = self.dependency_review(manifest, candidate, status=status)
                draft["pending_confirmations"] = [self.pending_confirmation(1, candidate)] if status == "pending" else []
                for field in ("before_version", "after_version"):
                    with self.subTest(field=field):
                        supplied = {**row, "before_version": "1.0.0", "after_version": "2.0.0"}
                        supplied[field] = "999.0.0"
                        draft["dependency_reviews"] = [supplied]
                        coordinator.atomic(context / "draft.json", draft)
                        checked, code = review_flow.check(runtime, request)
                        self.assertEqual(3, code, checked)
                        self.assertTrue(any(error["path"].endswith(field) for error in checked["errors"]), checked)
                        with self.assertRaisesRegex(workspace_report.DraftValidationError, field):
                            workspace_report.validate(draft, manifest, context)
                draft["dependency_reviews"] = [row]
                validated = workspace_report.validate(draft, manifest, context)
                self.assertEqual(status == "reviewed", validated["review_complete"])
                self.assertIn("`1.0.0` → `2.0.0`", workspace_report.render(validated, manifest))

    def test_review_inputs_gate_each_candidate_in_both_publishers(self):
        pins = "python/pins/pinned-packages.txt"
        gradle_lock = "gradle/locks/pins.txt"
        asset_props = "nuget-assets/Defaults.props"
        restore_project = "nuget-restore/App.csproj"
        extension = "maven-extension/.mvn/extensions.xml"
        optional_pom = "maven-optional/pom.xml"
        optional = "<optional>" + "$" + "{driver.optional}</optional>"

        def bom(name):
            return (f"<dependency><groupId>org.demo</groupId><artifactId>{name}</artifactId>"
                    "<version>1.0</version><type>pom</type><scope>import</scope></dependency>")

        def bom_pom(order):
            managed = "".join(bom(name) for name in order)
            return maven_pom("app", f"<dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>"
                                   f"<dependencies>{maven_driver()}</dependencies>")

        bom_path = "maven-boms/pom.xml"
        maven_config = "maven-cli/.mvn/maven.config"
        maven_config_pom = "maven-cli/pom.xml"
        download_props = "nuget-download/Directory.Build.props"
        download_project = "nuget-download/App.csproj"
        catalog = "gradle-tools/gradle/tools.versions.toml"
        encoded_requirements = "encoded/requirements.txt"
        encoded_include = "encoded/conf/pins.txt"
        before = {
            "python/requirements.txt": "-r pins/pinned-\\\npackages.txt\n",
            pins: "library==1.0\n",
            "gradle/build.gradle": 'dependencyLocking { lockAllConfigurations(); lockFile = rootProject.file("locks/pins.txt") }',
            gradle_lock: "org.demo:leaf:1.0=runtimeClasspath\n",
            "nuget-assets/App.csproj": nuget_project().replace("<Project>", '<Project><Import Project="Defaults.props" />'),
            asset_props: ("<Project><PropertyGroup><DefaultAssets>none</DefaultAssets></PropertyGroup>"
                          "<ItemDefinitionGroup><PackageReference><ExcludeAssets>$(DefaultAssets)</ExcludeAssets>"
                          "</PackageReference></ItemDefinitionGroup></Project>"),
            restore_project: nuget_project("<RestoreAdditionalProjectFallbackFolders>$(MSBuildProjectDirectory)/offline-a"
                                           "</RestoreAdditionalProjectFallbackFolders>"),
            "maven-extension/pom.xml": maven_pom("app", ""),
            extension: ("<extensions><extension><groupId>org.demo</groupId><artifactId>extension</artifactId>"
                        "<version>1.0</version></extension></extensions>"),
            optional_pom: maven_pom("app", "<properties><driver.optional>true</driver.optional></properties>"
                                    f"<dependencies>{maven_driver(optional)}</dependencies>"),
            bom_path: bom_pom(("first-bom", "second-bom")),
            maven_config_pom: maven_pom("app", "<dependencies>" + maven_driver().replace(
                "<version>1.0</version>", "<version>$" + "{driver.version}</version>") + "</dependencies>"),
            maven_config: "-Ddriver.version=1.0\n",
            download_project: ('<Project><ItemGroup><PackageDownload Include="Example.Tool" '
                               'version="[$(ToolVersion)]" /></ItemGroup></Project>'),
            download_props: "<Project><PropertyGroup><ToolVersion>1.0.0</ToolVersion></PropertyGroup></Project>",
            "gradle-tools/settings.gradle.kts": (
                'dependencyResolutionManagement { versionCatalogs { create("tools") {'
                ' from(files("gradle/tools.versions.toml")) } } }'
            ),
            catalog: '[versions]\nchecker = "1.0.0"\n[libraries]\n'
                     'checker = { module = "org.demo:checker", version.ref = "checker" }\n',
            encoded_include: "encoded-leaf==1.0\n",
            encoded_requirements: "-r conf/pins.txt\n".encode("utf-16"),
        }
        after = {
            pins: "library==2.0\n",
            gradle_lock: "org.demo:leaf:2.0=runtimeClasspath\n",
            asset_props: before[asset_props].replace(">none<", ">runtime<"),
            restore_project: before[restore_project].replace("offline-a", "offline-b"),
            extension: before[extension].replace(">1.0<", ">2.0<"),
            optional_pom: before[optional_pom].replace(">true<", ">false<"),
            bom_path: bom_pom(("second-bom", "first-bom")),
            maven_config: "-Ddriver.version=2.0\n",
            download_props: before[download_props].replace("1.0.0", "2.0.0"),
            catalog: before[catalog].replace("1.0.0", "2.0.0"),
            encoded_include: "encoded-leaf==2.0\n",
        }
        expected = [
            ("python", "package", "python/requirements.txt", [pins]),
            ("gradle", "package", gradle_lock, [gradle_lock]),
            ("nuget", "file", "nuget-assets/App.csproj", [asset_props]),
            ("nuget", "file", restore_project, [restore_project]),
            ("maven", "file", "maven-extension/pom.xml", [extension]),
            ("maven", "package", optional_pom, [optional_pom]),
            ("maven", "file", bom_path, [bom_path]),
            ("maven", "file", maven_config_pom, [maven_config]),
            ("nuget", "file", download_project, [download_props]),
            ("gradle", "file", "gradle-tools", [catalog]),
            ("python", "package", encoded_requirements, [encoded_include]),
        ]
        self.change_inputs(before, after)
        manual, captured = self.manual_capture()
        candidates = captured["dependency_candidates"]
        self.assertCountEqual(expected, [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in candidates])
        self.assertTrue(all(row["sources"] == ["base", "merge-preview"] for row in candidates), candidates)
        versions = {row["target"]: (row["before"]["version"], row["after"]["version"])
                    for row in candidates if row["kind"] == "package"}
        self.assertEqual({gradle_lock: ("1.0", "2.0"), "python/requirements.txt": ("1.0", "2.0"),
                          optional_pom: ("1.0", "1.0"), encoded_requirements: ("1.0", "2.0")}, versions)
        manual_draft = self.make_draft(manual, captured)
        for missing in candidates:
            with self.subTest(ecosystem=missing["ecosystem"], target=missing["target"]):
                context, runtime, request, manifest = self.start_session()
                self.assertEqual(candidates, manifest["dependency_candidates"])
                draft = self.make_draft(context, manifest)
                draft["dependency_reviews"] = [self.dependency_review(manifest, row) for row in candidates if row != missing]
                coordinator.atomic(context / "draft.json", draft)
                checked, code = review_flow.check(runtime, request)
                self.assertEqual(3, code, checked)
                self.assertEqual([("dependency", missing["id"])],
                                 [(gap["kind"], gap["id"]) for gap in checked["blocking_gaps"]])
                self.assertEqual(1, checked["remaining_counts"]["dependencies"])
                result, code = review_flow.finish(runtime, request)
                self.assertEqual(0, code, result)
                self.assertFalse(result["review_outcome"]["review_complete"])
                self.assertIn("審查未完成", Path(result["report_path"]).read_text(encoding="utf-8"))
                manual_draft["dependency_reviews"] = [self.dependency_review(captured, row) for row in candidates if row != missing]
                manual_report = self.manual_publish(manual, manual_draft).read_text(encoding="utf-8")
                self.assertIn("審查未完成", manual_report)
                self.assertRegex(manual_report, rf"{missing['id']}.*尚未查核")
        context, runtime, request, manifest = self.start_session()
        draft = self.make_draft(context, manifest)
        draft["dependency_reviews"] = [self.dependency_review(manifest, row) for row in candidates]
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(0, code, checked)
        result, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, result)
        self.assertTrue(result["review_outcome"]["review_complete"])
        manual_draft["dependency_reviews"] = [self.dependency_review(captured, row) for row in candidates]
        self.assertIn("可以合併", self.manual_publish(manual, manual_draft).read_text(encoding="utf-8"))

    def test_effective_dependency_inputs_gate_session_and_manual_reports(self):
        props = '<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>'
        props += '</PropertyGroup><ItemGroup><PackageVersion Include="Example" Version="[1.0.0]" /></ItemGroup></Project>'
        central = nuget_project().replace(' Version="1.0.0"', "")
        build = ('<Project><PropertyGroup><DirectoryPackagesPropsPath>$(MSBuildThisFileDirectory)versions.props'
                 '</DirectoryPackagesPropsPath></PropertyGroup></Project>')
        disabled = build.replace("</PropertyGroup>",
                                 "<ImportDirectoryPackagesProps>false</ImportDirectoryPackagesProps></PropertyGroup>")
        import_project = nuget_project().replace(
            "<Project>", '<Project><Import Project="deps/**/*.props" />'
        )
        inactive_catalog = "[versions]\nother = '1.0'\n"
        catalog = "[versions]\nexample = '1.0'\n"
        basedir = "$" + "{project.basedir}"
        jar_property = "$" + "{jar.path}"

        def system_pom(value):
            dependency = maven_driver(f"<scope>system</scope><systemPath>{jar_property}</systemPath>")
            return maven_pom("app", f"<properties><jar.path>{value}</jar.path></properties>"
                                    f"<dependencies>{dependency}</dependencies>")

        before = {
            "central/App.csproj": central,
            "central/directory.packages.props": props,
            "redirect/App.csproj": central,
            "redirect/Directory.Build.props": build,
            "redirect/versions.props": props,
            "redirect/Directory.Packages.props": props,
            "disabled/App.csproj": nuget_project(),
            "disabled/Directory.Build.props": disabled,
            "disabled/versions.props": props,
            "disabled/Directory.Packages.props": props,
            "case/App.csproj": nuget_project(version="[1.0.0]").replace("PackageReference", "packagereference"),
            "case-ref/App.csproj": nuget_project().replace(
                "</ItemGroup>", '<projectreference Include="Old.csproj" /></ItemGroup>'
            ),
            "wildcard/App.csproj": import_project,
            "wildcard/deps/change.props": "<Project />",
            "wildcard/deps/old.props": "<Project />",
            "wildcard/elsewhere/ignored.props": "<Project />",
            "groovy/settings.gradle": (
                "dependencyResolutionManagement { versionCatalogs { sample {"
                " from files('gradle/custom.versions.toml') } } }\n"
            ),
            "groovy/gradle/custom.versions.toml": catalog,
            "groovy/gradle/unused.versions.toml": inactive_catalog,
            "maven/pom.xml": system_pom(basedir + "/lib/a.jar"),
            "equivalent/pom.xml": system_pom(basedir + "/lib/a.jar"),
        }
        after = {
            **{f"{directory}/{name}": props.replace("[1.0.0]", "[2.0.0]")
               for directory, name in (("central", "directory.packages.props"), ("redirect", "versions.props"),
                                       ("redirect", "Directory.Packages.props"), ("disabled", "versions.props"),
                                       ("disabled", "Directory.Packages.props"))},
            "case/App.csproj": before["case/App.csproj"].replace("1.0.0", "2.0.0"),
            "case-ref/App.csproj": before["case-ref/App.csproj"].replace("Old.csproj", "New.csproj"),
            "wildcard/deps/change.props": "<Project><PropertyGroup /></Project>",
            "wildcard/deps/deep/add.props": "<Project />",
            "wildcard/deps/old.props": None,
            "wildcard/elsewhere/ignored.props": "<Project><PropertyGroup /></Project>",
            "groovy/gradle/custom.versions.toml": catalog.replace("1.0", "2.0"),
            "groovy/gradle/unused.versions.toml": inactive_catalog.replace("1.0", "2.0"),
            "maven/pom.xml": system_pom(basedir + "/lib/b.jar"),
            "equivalent/pom.xml": system_pom("$" + "{basedir}/lib/a.jar"),
        }
        self.change_inputs(before, after)
        context, runtime, request, manifest = self.start_session()
        manual, captured = self.manual_capture()
        candidates = manifest["dependency_candidates"]
        self.assertEqual(candidates, captured["dependency_candidates"])
        self.assertCountEqual([
            ("central/App.csproj", "file", ["central/directory.packages.props"]),
            ("redirect/App.csproj", "package", ["redirect/versions.props"]),
            ("case/App.csproj", "package", ["case/App.csproj"]),
            ("case-ref/App.csproj", "file", ["case-ref/App.csproj"]),
            ("wildcard/App.csproj", "file",
             ["wildcard/deps/change.props", "wildcard/deps/deep/add.props", "wildcard/deps/old.props"]),
            ("groovy", "file", ["groovy/gradle/custom.versions.toml"]),
            ("maven/pom.xml", "file", ["maven/pom.xml"]),
        ], [(row["target"], row["kind"], row["paths"]) for row in candidates])
        versions = {row["target"]: (row["package"], row["before"]["version"], row["after"]["version"])
                    for row in candidates if row["kind"] == "package"}
        self.assertEqual({"redirect/App.csproj": ("example", "1.0.0", "2.0.0"),
                          "case/App.csproj": ("example", "1.0.0", "2.0.0")}, versions)

        draft = self.make_draft(context, manifest)
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(3, code, checked)
        self.assertCountEqual([row["id"] for row in candidates], [row["id"] for row in checked["blocking_gaps"]])
        result, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, result)
        self.assertFalse(result["review_outcome"]["review_complete"])
        manual_draft = self.make_draft(manual, captured)
        manual_report = self.manual_publish(manual, manual_draft)
        for path in (Path(result["report_path"]), manual_report):
            report = path.read_text(encoding="utf-8")
            self.assertIn("審查未完成", report)
            for row in candidates:
                self.assertRegex(report, rf"{row['id']}.*尚未查核")
        manual_draft["dependency_reviews"] = [self.dependency_review(captured, row) for row in candidates]
        self.assertIn("可以合併", self.manual_publish(manual, manual_draft).read_text(encoding="utf-8"))

    def test_pip_unknown_encoding_creates_file_candidate(self):
        path = "requirements.txt"
        self.change_inputs({path: "leaf==1.0\n"}, {path: "# coding: unknown-fixture\nleaf==2.0\n"})
        _, manifest = self.manual_capture()
        candidate, = manifest["dependency_candidates"]
        self.assertEqual(("python", "file", path, [path]),
                         (candidate["ecosystem"], candidate["kind"], candidate["target"], candidate["paths"]))
        self.assertIn("encoding", candidate["reason"])

    def test_npm_json_depth_errors_only_gate_affected_inputs(self):
        self.change_inputs({"package.json": '{"dependencies": {"sample": "1.0.0"}}'},
                           {"app.py": "contract = 'unrelated'\n"})
        document = review_dependencies.Snapshot.document

        def parse(snapshot, path):
            if path == "package.json" and snapshot.source == "base":
                raise RecursionError("Fixture JSON nesting limit")
            return document(snapshot, path)

        with mock.patch.object(review_dependencies.Snapshot, "document", parse):
            _, unrelated = self.manual_capture()
            self.assertEqual([], unrelated["dependency_candidates"])
            self.commit('{"dependencies": {"sample": "2.0.0"}}', "package.json")
            _, changed = self.manual_capture()
        candidate, = changed["dependency_candidates"]
        self.assertEqual(("npm", "file", ".", ["package.json"]),
                         (candidate["ecosystem"], candidate["kind"], candidate["target"], candidate["paths"]))

    def test_dependency_remaining_survives_check_cache_and_publication(self):
        self.change_inputs({"requirements.txt": "leaf==1.0\n"}, {"requirements.txt": "leaf==2.0\n"})
        context, runtime, request, manifest = self.start_session()
        candidate, = manifest["dependency_candidates"]
        missing = [{"id": candidate["id"], "reason": f"{candidate['id']} leaf 尚未查核。"}]
        draft = self.make_draft(context, manifest)
        draft_path = context / "draft.json"
        coordinator.atomic(draft_path, draft)
        live = review_flow.status(runtime, request)
        self.assertEqual(missing, live["resume"]["remaining"]["dependencies"])
        self.assertEqual(1, live["remaining_counts"]["dependencies"])

        with mock.patch.object(api, "run_git", side_effect=AssertionError("check and summary must use saved evidence")):
            checked, code = review_flow.check(runtime, request)
            self.assertEqual(3, code, checked)
            self.assertEqual(missing, checked["remaining"]["dependencies"])
            self.assertEqual([{"kind": "dependency", **missing[0]}], checked["blocking_gaps"])
            self.assertEqual(1, checked["remaining_counts"]["dependencies"])
            self.assertEqual(0, checked["git_commands"])
            summary = review_flow.status(runtime, request, summary=True)
            self.assertTrue(summary["check_current"])
            self.assertEqual(missing, summary["remaining"]["dependencies"])
            self.assertEqual(1, summary["remaining_counts"]["dependencies"])

        coordinator.atomic(draft_path, {**draft, "summary": ""})
        repair, code = review_flow.finish(runtime, request)
        self.assertEqual(3, code, repair)
        self.assertEqual(missing, repair["remaining"]["dependencies"])
        self.assertTrue(repair["context_retained"])

        coordinator.atomic(draft_path, {**draft, "dependency_reviews": [self.dependency_review(manifest, candidate)]})
        stale = review_flow.status(runtime, request, summary=True)
        self.assertFalse(stale["check_current"])
        self.assertNotIn("dependencies", stale["remaining_counts"])
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(0, code, checked)
        self.assertEqual(0, checked["remaining_counts"]["dependencies"])
        self.assertEqual(0, review_flow.status(runtime, request, summary=True)["remaining_counts"]["dependencies"])

        coordinator.atomic(draft_path, draft)
        published, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])
        self.assertEqual(missing, published["review_outcome"]["remaining"]["dependencies"])
        self.assertEqual([missing[0]["reason"]], published["review_outcome"]["gaps"])
        self.assertFalse(context.exists())
        summary = review_flow.status(runtime, request, summary=True)
        self.assertEqual(missing, summary["remaining"]["dependencies"])
        self.assertEqual(1, summary["remaining_counts"]["dependencies"])

    def test_dependency_scope_and_effective_values(self):
        gradle_lock = "gradle/locks/pins.txt"
        wrong_lock = "gradle/app/locks/pins.txt"
        defaults = "nuget/Defaults.props"
        inherited = "maven-inherit/child/pom.xml"
        redeclared = "maven-inherit/redeclared/pom.xml"
        managed = "maven-managed/pom.xml"
        optional = "<optional>" + "$" + "{driver.optional}</optional>"
        properties = "<properties><driver.optional>true</driver.optional></properties>"
        before = {
            "gradle/settings.gradle": "include 'app'\n",
            "gradle/app/build.gradle.kts": 'dependencyLocking { lockFile.set(rootProject.file("locks/pins.txt")) }',
            gradle_lock: "org.demo:leaf:1.0=runtimeClasspath\n",
            wrong_lock: "org.demo:wrong:1.0=runtimeClasspath\n",
            "nuget/App.csproj": nuget_project(metadata='ExcludeAssets="runtime"').replace(
                "<Project>", '<Project><Import Project="Defaults.props" />'
            ),
            defaults: ("<Project><ItemDefinitionGroup><PackageReference><ExcludeAssets>none</ExcludeAssets>"
                       "</PackageReference></ItemDefinitionGroup></Project>"),
            "maven-inherit/pom.xml": maven_pom("base", "<packaging>pom</packaging>" + properties
                                               + f"<dependencies>{maven_driver(optional)}</dependencies>"),
            inherited: maven_pom("child", properties, parent="base"),
            redeclared: maven_pom("redeclared", properties + f"<dependencies>{maven_driver()}</dependencies>", parent="base"),
            managed: maven_pom("app", properties +
                               f"<dependencyManagement><dependencies>{maven_driver(optional)}</dependencies></dependencyManagement>"
                               f"<dependencies>{maven_driver()}</dependencies>"),
        }
        after = {path: before[path].replace(":1.0", ":2.0") for path in (gradle_lock, wrong_lock)}
        after.update({defaults: before[defaults].replace(">none<", ">compile<"),
                      inherited: before[inherited].replace(">true<", ">false<"),
                      redeclared: before[redeclared].replace(">true<", ">false<"),
                      managed: before[managed].replace(">true<", ">false<")})
        for prop in ("RestoreFallbackFolders", "RestoreAdditionalProjectFallbackFoldersExcludes"):
            name = f"{prop}/App.csproj"
            before[name] = nuget_project(f"<{prop}>first;second</{prop}>")
            after[name] = nuget_project(f"<{prop}>second;first</{prop}>")
        self.change_inputs(before, after)
        _, manifest = self.manual_capture()
        self.assertCountEqual([
            ("gradle", "file", [gradle_lock]), ("maven", "package", [inherited]),
            ("nuget", "file", ["RestoreFallbackFolders/App.csproj"]),
            ("nuget", "file", ["RestoreAdditionalProjectFallbackFoldersExcludes/App.csproj"]),
        ], [(row["ecosystem"], row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_pending_report_links_package_and_file_candidates(self):
        self.change_inputs({"requirements.txt": "alpha==1.0\nbeta==1.0\n", ".mvn/settings.xml": "<settings />"},
                           {"requirements.txt": "alpha==2.0\nbeta==2.0\n",
                            ".mvn/settings.xml": "<settings><offline>true</offline></settings>"})
        context, runtime, request, manifest = self.start_session()
        candidates = list(reversed(manifest["dependency_candidates"]))
        self.assertCountEqual(["package", "package", "file"], [row["kind"] for row in candidates])
        draft = self.make_draft(context, manifest)
        draft["dependency_reviews"] = [self.dependency_review(manifest, row, status="pending") for row in candidates]
        draft["pending_confirmations"] = [self.pending_confirmation(index, row) for index, row in enumerate(candidates, 1)]
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, request)
        self.assertEqual(3, code, checked)
        self.assertEqual(0, checked["remaining_counts"]["dependencies"])
        self.assertEqual(3, checked["remaining_counts"]["pending_confirmation_count"])
        result, code = review_flow.finish(runtime, request)
        self.assertEqual(0, code, result)
        report = Path(result["report_path"])
        body = report.read_text(encoding="utf-8")
        for pending, candidate in zip(draft["pending_confirmations"], candidates):
            qid, did = pending["id"], candidate["id"]
            label = candidate.get("package") or "、".join(candidate["paths"])
            question = body.split(f'### {qid}｜', 1)[1].split("\n### ", 1)[0]
            dependency = next(line for line in body.splitlines() if line.startswith(f"- {did} "))
            self.assertIn(f'<a id="pending-{qid}"></a>', body)
            self.assertIn(f'[{did}](#dependency-{did}) {label}', question.replace("`", ""))
            self.assertIn(f'[{qid}](#pending-{qid})', dependency)
            self.assertIn(f'<a id="dependency-{did}"></a>', dependency)
        receipt = coordinator.read_json(review_flow.job_path(runtime, request))
        self.assertTrue(report_receipt.verify(receipt)["verified"])
        report.write_bytes(body.replace("- [ ] Q-001", "- [x] Q-001", 1).encode("utf-8"))
        self.assertTrue(report_receipt.verify(receipt)["manual_record_changed"])


class ReviewInputRegressions(unittest.TestCase):
    def test_xml_doctype_is_rejected_across_supported_encodings(self):
        for encoding, bom in (("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"),
                              ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
            with self.subTest(encoding=encoding, bom=bool(bom)):
                raw = bom + '<Project><!-- <!DOCTYPE Project> --><ItemGroup /></Project>'.encode(encoding)
                self.assertEqual("ItemGroup", dependency_formats.parse_xml(raw)[0].tag)
                raw = bom + "<!DOCTYPE Project><Project />".encode(encoding)
                with self.assertRaisesRegex(dependency_formats.UnsupportedInput, "XML declarations require manual review"):
                    dependency_formats.parse_xml(raw)

    def test_pip_decodes_boms_and_declared_encodings_before_reading_includes(self):
        directives = "-r conf/requirements.txt\n-c conf/constraints.in\n"
        inputs = {
            "utf-8 BOM": directives.encode("utf-8-sig"),
            "utf-16": directives.encode("utf-16"),
            "utf-32": directives.encode("utf-32"),
            "declared": ("# comment\n# -*- coding: cp1252 -*-\n# café\n" + directives).encode("cp1252"),
        }
        expected = (("requirement", "conf/requirements.txt"), ("constraint", "conf/constraints.in"))
        for name, raw in inputs.items():
            with self.subTest(encoding=name):
                self.assertEqual(expected, review_dependencies.requirement_events(raw))

    def test_pip_logical_lines_preserve_paths_and_comments(self):
        cases = (
            ("include", "-r pins/pinned-\\\npackages.txt\n", [("requirement", "pins/pinned-packages.txt")]),
            ("constraint-crlf", "-c pins/limits-\\\r\nprod.in\r\n", [("constraint", "pins/limits-prod.in")]),
            ("comment", "# notes \\\n-r other.txt\n", [("requirement", "other.txt")]),
            ("comment-ends-continuation", "-r pins/\\\n# note \\\n-r other.txt\n",
             [("requirement", "pins/"), ("requirement", "other.txt")]),
        )
        for name, value, expected in cases:
            with self.subTest(case=name):
                self.assertEqual(expected, list(dependency_formats.python_requirements(value)))

    def test_compact_citations_share_one_artifact_load_and_line_index(self):
        class CountedLines(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        with tempfile.TemporaryDirectory() as directory:
            context = Path(directory)
            read = {"repo": "repo-000", "source": "merge-preview", "ref": "a" * 40, "path": "package-lock.json",
                    "sha256": "b" * 64, "lines": [{"line": number, "text": "fixture"} for number in range(1, 6001)]}
            artifact = review_runtime.store_view(context, read)
            manifest = {"required_coverage": [], "operations": {f"read-{number}": {"artifact": artifact, "op": "read"}
                                                                 for number in (1, 2)}}
            draft = {"schema": review_authoring.SCHEMA, "dependency_reviews": [
                {"candidate_id": f"D-{number:04}", "evidence": [
                    {"read_id": f"read-{1 + number % 2}", "line_start": number, "line_end": number}
                ]} for number in range(1, 401)
            ]}
            counted = CountedLines(read["lines"])
            with mock.patch.object(review_runtime, "load_view", return_value={**read, "lines": counted}) as loads:
                expanded = review_authoring.expand(draft, manifest, context)
            self.assertEqual(400, len(expanded["dependency_reviews"]))
            first = expanded["dependency_reviews"][0]["evidence"][0]
            self.assertEqual(("package-lock.json", 1, 1), (first["path"], first["line_start"], first["line_end"]))
            last = expanded["dependency_reviews"][-1]["evidence"][0]
            self.assertEqual(("package-lock.json", 400, 400), (last["path"], last["line_start"], last["line_end"]))
            self.assertEqual(1, loads.call_count)
            self.assertEqual((context, artifact), loads.call_args.args)
            self.assertEqual(1, counted.scans)
            review_authoring.expand(draft, manifest, context)
            (context / "views" / (artifact + ".json")).write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                review_authoring.expand(draft, manifest, context)
