"""Fixed Git fixtures for package coverage and upstream review."""
from __future__ import annotations

import json
from pathlib import Path
import unittest
from unittest import mock

from tests.fixtures import ReviewFixture, api, review_report, workspace, workspace_report
from tests.support import run_git as git, write_text

import review_checkpoint
import review_coordinator as coordinator
import review_dependencies
import review_flow
import review_policy


def nuget_lock(direct, transitive):
    return json.dumps({"version": 1, "dependencies": {"net8.0": {
        "Example": {"type": "Direct", "requested": direct, "resolved": direct, "contentHash": "example"},
        "Leaf": {"type": "Transitive", "resolved": transitive, "contentHash": "leaf"},
    }}})


def npm_lock(transitive):
    return json.dumps({"lockfileVersion": 3, "packages": {
        "": {"dependencies": {"driver": "1.0.0"}},
        "node_modules/driver": {"version": "1.0.0", "dependencies": {"leaf-node": "^1.0.0"}},
        "node_modules/leaf-node": {"version": transitive},
    }})


def locked_npm(declarations, entries):
    return json.dumps({"lockfileVersion": 3, "packages": {"": {"dependencies": declarations}, **entries}})


def nuget_project(properties="", metadata="", version="1.0.0"):
    return (f'<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework>{properties}</PropertyGroup>'
            f'<ItemGroup><PackageReference Include="Example" Version="{version}" {metadata} /></ItemGroup></Project>')


def maven_pom(name, body, *, parent=None):
    inheritance = (f"<parent><groupId>org.demo</groupId><artifactId>{parent}</artifactId>"
                   "<version>1.0</version></parent>") if parent else ""
    return (f"<project><modelVersion>4.0.0</modelVersion>{inheritance}<groupId>org.demo</groupId>"
            f"<artifactId>{name}</artifactId><version>1.0</version>{body}</project>")


def maven_driver(exclusions=""):
    return ("<dependency><groupId>org.demo</groupId><artifactId>driver</artifactId>"
            f"<version>1.0</version>{exclusions}</dependency>")


def maven_reactor_upgrade():
    module = "reactor/worker/pom.xml"
    variable = "$" + "{driver.version}"
    worker = maven_pom("worker", "<properties><driver.version>1.0.0</driver.version></properties>"
                       "<dependencies>" + maven_driver().replace("1.0", f"[{variable}]") + "</dependencies>")
    return {
        ".gitlab-ci.yml": "build:\n  script:\n    - cd reactor\n    - mvn package\n",
        "reactor/pom.xml": maven_pom("reactor", "<packaging>pom</packaging><modules><module>worker</module></modules>"),
        "reactor/.mvn/maven.config": "-Ddriver.version=3.0.0\n",
        "reactor/worker/.mvn/maven.config": "-B\n",
        module: worker,
    }, {module: worker.replace("1.0.0", "2.0.0")}


GRADLE_PROPERTY_ROOT = (
    'rootProject.projectDir = settingsDir.resolve(providers.gradleProperty("appDir").get())\n'
)


def relocated_gradle_worker(root=GRADLE_PROPERTY_ROOT):
    return {
        "settings.gradle.kts": root + 'include("worker")\n',
        "app/worker/settings.gradle.kts": 'rootProject.name = "standalone"\n',
        "app/worker/build.gradle.kts": 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }\n',
        ".gitlab-ci.yml": "build:\n  script:\n    - gradle -p app -PappDir=app :worker:build\n",
    }


class DependencyRecognitionTests(ReviewFixture):
    def branch(self, before, after, *, name="packages"):
        repo = self.make_repo(name, before)
        git(repo, "switch", "-c", "feature")
        for path, body in after.items():
            if body is None:
                (repo / path).unlink()
            else:
                write_text(repo / path, body)
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "change")
        return repo

    def captured(self, repo):
        return self.capture("--no-fetch", workspace_root=repo, project=repo)

    def test_bom_order_applies_to_inheriting_modules(self):
        def bom(name):
            return (f"<dependency><groupId>org.demo</groupId><artifactId>{name}</artifactId>"
                    "<version>1.0</version><type>pom</type><scope>import</scope></dependency>")

        def parent(first, second):
            return maven_pom("parent", f"<packaging>pom</packaging><dependencyManagement><dependencies>"
                                      f"{bom(first)}{bom(second)}</dependencies></dependencyManagement>")

        child = maven_pom("consumer", f"<dependencies>{maven_driver()}</dependencies>", parent="parent")
        unchanged = maven_pom("formatting", f"<dependencyManagement><dependencies>{bom('example-bom')}"
                                           "</dependencies></dependencyManagement>")
        repo = self.branch({"pom.xml": parent("a", "b"), "app/pom.xml": child, "other/pom.xml": unchanged},
                           {"pom.xml": parent("b", "a"), "other/pom.xml": unchanged.replace("<dependencies>", "<dependencies>\n")})
        _, manifest = self.captured(repo)
        self.assertCountEqual([("pom.xml", "file", ["pom.xml"]), ("app/pom.xml", "file", ["pom.xml"])],
                              [(row["target"], row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_package_download_compares_effective_names_and_versions(self):
        props = ("<Project><PropertyGroup><Tool>Example.First</Tool>"
                 "<PinnedVersion>[1.0.0]</PinnedVersion></PropertyGroup></Project>")
        child = ('<Project><ItemGroup><PackageDownload Include="$(Tool)"><Version>$(PinnedVersion)</Version>'
                 '</PackageDownload></ItemGroup></Project>')
        attribute = '<Project><ItemGroup><PackageDownload Include="$(Tool)" version="$(PinnedVersion)" /></ItemGroup></Project>'
        before = {"app/App.csproj": child, "app/Directory.Build.props": props,
                  "style/App.csproj": attribute, "style/Directory.Build.props": props}
        repo = self.branch(before, {"app/Directory.Build.props": props.replace("Example.First", "Example.Second"),
                                    "style/App.csproj": child})
        _, manifest = self.captured(repo)
        candidate, = manifest["dependency_candidates"]
        self.assertEqual(("nuget", "file", "app/App.csproj", ["app/Directory.Build.props"]),
                         (candidate["ecosystem"], candidate["kind"], candidate["target"], candidate["paths"]))

    def test_nuget_restore_targets_with_package_items_require_fixed_review(self):
        project = ('<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework>'
                   '</PropertyGroup></Project>')
        items = {
            "direct": '<ItemGroup><PackageReference Include="Tool" Version="[1.0.0]" /></ItemGroup>',
            "lowercase": '<ItemGroup><packagereference Include="Tool" Version="[1.0.0]" /></ItemGroup>',
            "task-output": ('<CreateItem Include="Tool" AdditionalMetadata="Version=[1.0.0]">'
                            '<Output TaskParameter="Include" ItemName="PackageReference" /></CreateItem>'),
        }
        before, after, expected = {}, {}, []
        for name, item in items.items():
            project_path, targets_path = f"{name}/App.csproj", f"{name}/Directory.Build.targets"
            targets = ('<Project><Target Name="AddTool" BeforeTargets="CollectPackageReferences">'
                       f'{item}</Target></Project>')
            before.update({project_path: project, targets_path: targets})
            after[targets_path] = targets.replace("[1.0.0]", "[2.0.0]")
            expected.append(("nuget", "file", project_path, [targets_path]))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [(row["ecosystem"], row["kind"], row["target"], row["paths"])
                                         for row in manifest["dependency_candidates"]])

    def test_nuget_restore_targets_with_dynamic_item_names_require_fixed_review(self):
        def output(destination):
            return ('<CreateItem Include="Tool" AdditionalMetadata="Version=[1.0.0]">'
                    f'<Output TaskParameter="Include" {destination} /></CreateItem>')

        selected = "<PropertyGroup><RestoredItem>PackageReference</RestoredItem></PropertyGroup>"
        unrelated = selected.replace("PackageReference", "BuildArtifact")
        dynamic_item = output('ItemName="$(RestoredItem)"')
        before_target = '<Target Name="AddTool" BeforeTargets="Unrelated; collectpackagereferences ">'
        targets = {
            "target-local": before_target + selected + dynamic_item + "</Target>",
            "later-property": before_target + dynamic_item + "</Target>" + selected,
            "overridden-property": unrelated + '<Target Name="CollectPackageReferences">' + selected + dynamic_item
                                   + "</Target>",
            "after-target": '<Target Name="AddTool" AfterTargets="CollectPackageReferences">' + selected
                            + dynamic_item + "</Target>",
            "literal-package": before_target + output('ItemName="PackageReference"') + "</Target>",
            "literal-other": before_target + output('ItemName="BuildArtifact"') + "</Target>",
            "property-output": before_target + output('PropertyName="$(RestoredItem)"') + "</Target>",
            "build-only": '<Target Name="AddTool" BeforeTargets="Build">' + dynamic_item + "</Target>",
        }
        before, after = {}, {}
        for name, target in targets.items():
            path = f"{name}/Directory.Build.targets"
            before[f"{name}/App.csproj"] = nuget_project(version="[1.0.0]")
            before[path] = f"<Project>{target}</Project>"
            after[path] = before[path].replace("[1.0.0]", "[2.0.0]")
        _, manifest = self.captured(self.branch(before, after))
        expected = ("target-local", "later-property", "overridden-property", "after-target", "literal-package")
        self.assertCountEqual(
            [("nuget", "file", f"{name}/App.csproj", [f"{name}/Directory.Build.targets"]) for name in expected],
            [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_gradle_catalogs_bind_each_consumer_without_duplicate_default_candidate(self):
        catalog = "gradle/libs.versions.toml"
        tools = "gradle/tools.versions.toml"
        config = (
            "dependencyResolutionManagement { versionCatalogs { tools { from(files('gradle/tools.versions.toml')) }\n"
            "// ignored { from(files('ignored.versions.toml')) }\n"
            " second { from(files('./gradle/tools.versions.toml')) } } }\n"
        )
        nested = ('dependencyResolutionManagement { versionCatalogs { create("shared")'
                  ' { from(files("../gradle/libs.versions.toml")) } } }')
        version = '[versions]\nexample = "1.0"\n'
        before = {"settings.gradle": config, "nested/settings.gradle.kts": nested, catalog: version, tools: version,
                  "ignored.versions.toml": version}
        repo = self.branch(before, dict.fromkeys((catalog, tools, "ignored.versions.toml"), version.replace("1.0", "2.0")))
        _, manifest = self.captured(repo)
        self.assertCountEqual([(".", "file", [catalog]), (".", "file", [tools]), ("nested", "file", [catalog])],
                              [(row["target"], row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_gradle_catalog_imports_resolve_literal_settings_directories(self):
        script = ('dependencyResolutionManagement { versionCatalogs {\n'
                  '  create("first") { from(files("$rootDir/catalogs/app.toml")) }\n'
                  '  create("second") { from(files(rootDir.resolve("catalogs/shared.toml"))) }\n'
                  '  create("third") { from(files(settingsDir.resolve("catalogs/local.toml"))) }\n'
                  '} }')
        paths = [f"gradle-app/catalogs/{name}.toml" for name in ("app", "shared", "local")]
        version = '[versions]\ntool = "1.0.0"\n[libraries]\ntool = { module = "org.demo:tool", version.ref = "tool" }\n'
        _, manifest = self.captured(self.branch(
            {"gradle-app/settings.gradle.kts": script, **dict.fromkeys(paths, version)},
            dict.fromkeys(paths, version.replace("1.0.0", "2.0.0"))))
        self.assertCountEqual([("gradle-app", "file", [path]) for path in paths],
                              [(row["target"], row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_gradle_catalog_imports_follow_reassigned_project_directory(self):
        settings = ('dependencyResolutionManagement { versionCatalogs {'
                    '  create("app") { from(files(rootDir.resolve("catalogs/app.toml"))) }'
                    '  create("local") { from(files(settingsDir.resolve("catalogs/local.toml"))) }'
                    '} }')
        fixed = "fixed/app/catalogs/app.toml"
        dynamic = "configured/app/catalogs/configured.toml"
        local = "fixed/catalogs/local.toml"
        version = '[versions]\ntool = "1.0.0"\n'
        before = {
            "fixed/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("app")\n' + settings,
            "configured/settings.gradle.kts": ('rootProject.projectDir = settingsDir.resolve('
                                                'providers.gradleProperty("appDir").get())\n'
                                                + settings.replace("catalogs/app.toml", "catalogs/configured.toml")),
            fixed: version, dynamic: version, local: version, "unrelated.toml": version,
        }
        after = dict.fromkeys((fixed, dynamic, local, "unrelated.toml"), version.replace("1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("fixed", "file", [fixed]), ("fixed", "file", [local]),
                               ("configured", "file", [dynamic])],
                              [(row["target"], row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_gradle_catalog_import_before_root_reassignment_keeps_original_input(self):
        catalog = "gradle-app/catalogs/base.toml"
        settings = ('dependencyResolutionManagement { versionCatalogs {'
                    '  create("beforeMove") { from(files(rootDir.resolve("catalogs/base.toml"))) }'
                    '} }\nrootProject.projectDir = settingsDir.resolve("app")\n')
        _, manifest = self.captured(self.branch({"gradle-app/settings.gradle.kts": settings,
                                                 catalog: '[versions]\nleaf = "1.0.0"\n'},
                                                {catalog: '[versions]\nleaf = "2.0.0"\n'}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("gradle", "file", "gradle-app", [catalog]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))

    def test_unknown_xml_encoding_preserves_capture_and_manual_review(self):
        encoding = '<?xml version="1.0" encoding="fixture-unsupported"?>'
        inputs = {
            "java/pom.xml": encoding + "<project><artifactId>old</artifactId></project>",
            "dotnet/App.csproj": encoding + "<Project><PropertyGroup><Version>old</Version></PropertyGroup></Project>",
        }
        _, unrelated = self.captured(self.branch({**inputs, "app.py": "value = 1\n"},
                                                   {"app.py": "value = 2\n"}, name="unrelated-xml"))
        self.assertEqual([], unrelated["dependency_candidates"])

        updated = {path: xml.replace(">old<", ">new<") for path, xml in inputs.items()}
        _, changed = self.captured(self.branch(inputs, updated, name="changed-xml"))
        rows = changed["dependency_candidates"]
        self.assertCountEqual([("maven", "file", "java/pom.xml", ["java/pom.xml"]),
                               ("nuget", "file", "dotnet/App.csproj", ["dotnet/App.csproj"])],
                              [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in rows])
        for row in rows:
            self.assertIn("XML encoding", row["reason"])

    def test_recognizes_common_formats_and_scoped_transitive_changes(self):
        project = """<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>
                     <ItemGroup><PackageReference Include="Example" /></ItemGroup></Project>"""
        props = """<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally></PropertyGroup>
                  <ItemGroup><PackageVersion Include="Example" Version="{version}" /></ItemGroup></Project>"""
        pom = """<project><properties><driver.version>{version}</driver.version></properties>
                 <dependencies><dependency><groupId>org.demo</groupId><artifactId>driver</artifactId>
                 <version>${{driver.version}}</version></dependency></dependencies></project>"""
        before = {"service.csproj": project, "Directory.Packages.props": props.format(version="1.0.0"),
                  "packages.lock.json": nuget_lock("1.0.0", "1.2.0"),
                  "maven/pom.xml": pom.format(version="1.0.0"),
                  "gradle/gradle.lockfile": "org.demo:leaf:1.1.0=runtimeClasspath\n",
                  "web/package.json": '{"dependencies":{"driver":"1.0.0"}}',
                  "web/package-lock.json": npm_lock("1.1.0"),
                  "api/requirements.txt": "Example_Py==1.0; python_version >= '3.10'\n"}
        after = {"Directory.Packages.props": props.format(version="2.0.0"),
                 "packages.lock.json": nuget_lock("2.0.0", "1.3.0"),
                 "maven/pom.xml": pom.format(version="2.0.0"),
                 "gradle/gradle.lockfile": "org.demo:leaf:1.2.0=runtimeClasspath\n",
                 "web/package-lock.json": npm_lock("1.2.0"),
                 "api/requirements.txt": "example-py==2.0; python_version >= '3.10'\n"}
        repo = self.branch(before, after)
        context, manifest = self.captured(repo)
        rows = review_dependencies.candidates(context, manifest, api)
        actual = {(row["ecosystem"], row["package"], row["after"]["version"]) for row in rows}
        self.assertEqual({("nuget", "example", "2.0.0"), ("nuget", "leaf", "1.3.0"),
                          ("maven", "org.demo:driver", "2.0.0"), ("gradle", "org.demo:leaf", "1.2.0"),
                          ("npm", "leaf-node", "1.2.0"), ("python", "example-py", "2.0")}, actual)
        by_ecosystem = {row["ecosystem"]: row for row in rows}
        self.assertEqual("service.csproj", by_ecosystem["nuget"]["target"])
        self.assertEqual("net8.0", by_ecosystem["nuget"]["group"])
        self.assertEqual("declared", by_ecosystem["maven"]["after"]["basis"])
        self.assertEqual("runtimeClasspath", by_ecosystem["gradle"]["group"])
        self.assertEqual("node_modules/leaf-node", by_ecosystem["npm"]["group"])
        self.assertEqual(["", "python_version >= '3.10'"], by_ecosystem["python"]["group"])
        self.assertTrue(all(row["sources"] == ["base", "merge-preview"] for row in rows))

    def test_inactive_lock_base_only_update_and_formatting_are_ignored(self):
        project = '<Project><ItemGroup><PackageReference Include="Example" Version="[1.0.0]"/></ItemGroup></Project>'
        pom = ('<project><dependencies><dependency><groupId>org.demo</groupId><artifactId>driver</artifactId>'
               '<version>1.0.0</version></dependency></dependencies></project>')
        before = {"package.json": '{"dependencies":{"driver":"1.0.0"}}',
                  "package-lock.json": npm_lock("1.1.0"), "npm-shrinkwrap.json": npm_lock("1.1.0"),
                  "requirements.txt": "library==1.0\n", "gradle.lockfile": "org.demo:lib:1.0=compileClasspath\n",
                  "requirements-dev.txt": "tool==1.0\n", "service.csproj": project, "maven/pom.xml": pom}
        repo = self.branch(before, {"package-lock.json": npm_lock("1.2.0"),
                                    "requirements-dev.txt": "# no version change\ntool == 1.0\n",
                                    "service.csproj": project.replace("<ItemGroup>", "\n    <ItemGroup>"),
                                    "maven/pom.xml": pom.replace("<dependencies>", "\n  <!-- comment -->\n<dependencies>"),
                                    "package.json": '{ "dependencies": { "driver": "1.0.0" } }\n',
                                    "gradle.lockfile": "# reordered comments\norg.demo:lib:1.0=compileClasspath\n"})
        git(repo, "switch", "main")
        self.commit("library==2.0\n", "requirements.txt", repository=repo)
        context, manifest = self.captured(repo)
        self.assertEqual([], review_dependencies.candidates(context, manifest, api))

    def test_stale_locks_and_floating_requirements_need_file_review(self):
        project = """<Project><PropertyGroup><TargetFramework>net8.0</TargetFramework></PropertyGroup>
                     <ItemGroup><PackageReference Include="Example" Version="{version}" /></ItemGroup></Project>"""
        before = {"service.csproj": project.format(version="1.0.0"), "packages.lock.json": nuget_lock("1.0.0", "1.2.0"),
                  "web/package.json": '{"dependencies":{"driver":"1.0.0"}}',
                  "web/package-lock.json": npm_lock("1.1.0"), "requirements.txt": "library==1.*\n"}
        repo = self.branch(before, {"service.csproj": project.format(version="0.9.0"),
                                    "web/package.json": '{"dependencies":{"driver":"^1.0.0"}}',
                                    "requirements.txt": "library==2.*\n"})
        context, manifest = self.captured(repo)
        rows = review_dependencies.candidates(context, manifest, api)
        self.assertEqual({("nuget", "file"), ("npm", "file"), ("python", "file")},
                         {(row["ecosystem"], row["kind"]) for row in rows})
        self.assertEqual(3, len(rows))

    def test_conflicted_preview_reports_branch_versions_and_keeps_gap(self):
        repo = self.branch({"requirements.txt": "library==1.0\n"}, {"requirements.txt": "library==3.0\n"})
        git(repo, "switch", "main")
        self.commit("library==2.0\n", "requirements.txt", repository=repo)
        context, manifest = self.captured(repo)
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(["merge-base", "head"], row["sources"])
        self.assertEqual(("1.0", "3.0"), (row["before"]["version"], row["after"]["version"]))
        self.assertTrue(any("衝突" in reason for reason in manifest["context_gaps"]))

    def test_maven_resolves_parent_property_management_and_project_version(self):
        version = "$" + "{driver.version}"
        parent = (f'<project><groupId>org.demo</groupId><artifactId>root</artifactId><version>1</version>'
                  '<packaging>pom</packaging><properties><driver.version>1.0.0</driver.version></properties>'
                  '<modules><module>app</module><module>override</module><module>independent</module></modules>'
                  '<dependencyManagement><dependencies><dependency><groupId>org.demo</groupId>'
                  f'<artifactId>managed</artifactId><version>{version}</version></dependency></dependencies>'
                  '</dependencyManagement></project>')
        child = ('<project><parent><groupId>org.demo</groupId><artifactId>root</artifactId><version>1</version>'
                 '</parent><artifactId>child</artifactId><dependencies><dependency><groupId>org.demo</groupId>'
                 f'<artifactId>driver</artifactId><version>{version}</version></dependency><dependency>'
                 '<groupId>org.demo</groupId><artifactId>managed</artifactId></dependency></dependencies></project>')
        override = child.replace('<dependencies>', '<properties><driver.version>1.0.0</driver.version></properties><dependencies>')
        independent = ('<project><groupId>org.demo</groupId><artifactId>independent</artifactId><version>1.0.0</version>'
                       '<dependencies><dependency><groupId>org.demo</groupId><artifactId>other</artifactId>'
                       '<version>1.0.0</version></dependency></dependencies></project>')
        own_version = independent.replace("<version>1.0.0</version></dependency>",
                                          "<version>" + "$" + "{project.version}</version></dependency>")
        repo = self.branch({"pom.xml": parent, "app/pom.xml": child, "override/pom.xml": override,
                            "independent/pom.xml": independent, "tools/pom.xml": own_version},
                           {"pom.xml": parent.replace("1.0.0", "2.0.0"),
                            "tools/pom.xml": own_version.replace("1.0.0", "2.0.0")})
        context, manifest = self.captured(repo)
        rows = review_dependencies.candidates(context, manifest, api)
        self.assertEqual({("pom.xml", None, ("pom.xml",)),
                          ("app/pom.xml", "org.demo:driver", ("pom.xml",)),
                          ("app/pom.xml", "org.demo:managed", ("pom.xml",)),
                          ("tools/pom.xml", "org.demo:other", ("tools/pom.xml",))},
                         {(row["target"], row.get("package"), tuple(row["paths"])) for row in rows})
        self.assertTrue(all((row["before"]["version"], row["after"]["version"]) == ("1.0.0", "2.0.0")
                            for row in rows if row["kind"] == "package"))

    def test_maven_command_line_property_keeps_pom_change_subject_to_fixed_review(self):
        path = "app/pom.xml"
        variable = "$" + "{driver.version}"
        pom = maven_pom("app", "<properties><driver.version>1.0.0</driver.version></properties>"
                        "<dependencies>" + maven_driver().replace("1.0", f"[{variable}]") + "</dependencies>")
        _, manifest = self.captured(self.branch(
            {"app/.mvn/maven.config": "-Ddriver.version=3.0.0\n", path: pom},
            {path: pom.replace("1.0.0", "2.0.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("maven", "file", path, [path]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))
        self.assertIn("command-line settings", row["reason"])

    def test_maven_active_profile_defers_an_unproven_fallback_version(self):
        path = "app/pom.xml"
        variable = "$" + "{driver.version}"
        pom = maven_pom("app", "<properties><driver.version>1.0.0</driver.version></properties>"
                        "<profiles><profile><id>driver</id><activation><activeByDefault>true</activeByDefault>"
                        "</activation><properties><driver.version>3.0.0</driver.version></properties>"
                        "</profile></profiles><dependencies>"
                        + maven_driver().replace("1.0", f"[{variable}]") + "</dependencies>")
        _, manifest = self.captured(self.branch({path: pom}, {path: pom.replace("1.0.0", "2.0.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("maven", "file", path, [path]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))
        self.assertIn("profiles", row["reason"])

    def test_maven_tracks_custom_cli_settings_from_project_root(self):
        path = "app/pom.xml"
        settings = "config/company-settings.xml"
        global_settings = "config/global settings.xml"
        settings_xml = ('<settings><activeProfiles><activeProfile>driver</activeProfile></activeProfiles>'
                        '<profiles><profile><id>driver</id><properties><driver.version>1.0.0</driver.version>'
                        '</properties></profile></profiles></settings>')
        variable = "$" + "{driver.version}"
        pom = maven_pom("app", "<dependencies>" + maven_driver().replace("1.0", f"[{variable}]") + "</dependencies>")
        before = {path: pom, ".mvn/maven.config": f"-s\n{settings}\n--global-settings={global_settings}\n",
                  settings: settings_xml, global_settings: settings_xml}
        _, manifest = self.captured(self.branch(
            before, dict.fromkeys((settings, global_settings), settings_xml.replace("1.0.0", "2.0.0"))))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("maven", "file", path, sorted([settings, global_settings])),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))

    def test_maven_uses_config_of_each_reactor_entry(self):
        before, after = maven_reactor_upgrade()
        module, = after
        independent = "reactor/independent/pom.xml"
        before[independent] = before[module].replace("<artifactId>worker</artifactId>", "<artifactId>independent</artifactId>")
        before["reactor/independent/.mvn/maven.config"] = "-B\n"
        after[independent] = before[independent].replace("1.0.0", "2.0.0")
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([("file", module, [module]), ("package", independent, [independent])],
                              [(row["kind"], row["target"], row["paths"]) for row in rows])
        package = next(row for row in rows if row["kind"] == "package")
        self.assertEqual(("org.demo:driver", "1.0.0", "2.0.0"),
                         (package["package"], package["before"]["version"], package["after"]["version"]))

    def test_maven_uses_config_of_profile_module_reactor(self):
        before, after = maven_reactor_upgrade()
        before["reactor/pom.xml"] = maven_pom("reactor", (
            "<packaging>pom</packaging><profiles><profile><id>default-build</id>"
            "<activation><activeByDefault>true</activeByDefault></activation>"
            "<modules><module>worker</module></modules></profile></profiles>"
        ))
        module, = after
        _, manifest = self.captured(self.branch(before, after))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("maven", "file", module, [module]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))

    def test_maven_reviews_config_selection_changes_at_mvn_boundaries(self):
        variable = "$" + "{driver.version}"
        pom = maven_pom("consumer", "<properties><driver.version>2.0.0</driver.version></properties>"
                        "<dependencies>" + maven_driver().replace("1.0", f"[{variable}]") + "</dependencies>")
        marker_contents = "wrapperVersion=3.3.2\n"
        added = "added/app/.mvn/wrapper/maven-wrapper.properties"
        removed = "removed/app/.mvn/wrapper/maven-wrapper.properties"
        reactor = "reactor/app/.mvn/wrapper/maven-wrapper.properties"
        stable = "stable/.mvn/wrapper/maven-wrapper.properties"
        without_config = "without-config/app/.mvn/wrapper/maven-wrapper.properties"
        before = {f"{group}/app/pom.xml": pom for group in ("added", "removed", "reactor", "stable", "without-config")}
        before.update({f"{group}/.mvn/maven.config": "-Ddriver.version=3.0.0\n"
                       for group in ("added", "removed", "reactor", "stable")})
        before.update({removed: marker_contents, stable: marker_contents,
                       "reactor/pom.xml": maven_pom("reactor", "<packaging>pom</packaging><modules><module>app</module></modules>")})
        after = {added: marker_contents, removed: None, reactor: marker_contents,
                 stable: "wrapperVersion=3.3.3\n", without_config: marker_contents}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(
            [("maven", "file", f"{group}/app/pom.xml", [marker])
             for group, marker in (("added", added), ("removed", removed), ("reactor", reactor))],
            [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_maven_resolves_shared_reactor_settings_from_every_entry_directory(self):
        root, nested, module = "pom.xml", "nested/pom.xml", "nested/worker/pom.xml"
        settings = "config/company-settings.xml"
        global_settings = "nested/config/global-settings.xml"
        profile = ("<settings><activeProfiles><activeProfile>driver</activeProfile></activeProfiles>"
                   "<profiles><profile><id>driver</id><properties><driver.version>1.0.0</driver.version>"
                   "</properties></profile></profiles></settings>")
        driver = maven_driver().replace("1.0", "[$" + "{driver.version}]")
        before = {
            root: maven_pom("root", "<packaging>pom</packaging><modules><module>nested/pom.xml</module></modules>"),
            nested: maven_pom("nested", "<packaging>pom</packaging><modules><module>worker</module></modules>"),
            module: maven_pom("worker", f"<dependencies>{driver}</dependencies>"),
            ".mvn/maven.config": "-s\nconfig/company-settings.xml\n-gs\nconfig/global-settings.xml\n",
            **dict.fromkeys((settings, global_settings, "config/global-settings.xml",
                             "nested/config/company-settings.xml"), profile),
        }
        for name, changed, projects in (("root", settings, (root, nested, module)),
                                        ("nested", global_settings, (nested, module))):
            with self.subTest(entry=name):
                _, manifest = self.captured(self.branch(before, {changed: profile.replace("1.0.0", "2.0.0")},
                                                         name=f"shared-settings-{name}"))
                self.assertCountEqual([("maven", "file", project, [changed]) for project in projects],
                                      [(row["ecosystem"], row["kind"], row["target"], row["paths"])
                                       for row in manifest["dependency_candidates"]])

    def test_maven_child_dependency_without_version_uses_its_management(self):
        declaration = "<groupId>org.demo</groupId><artifactId>driver</artifactId>"
        parent = maven_pom("parent", "<packaging>pom</packaging><dependencies>" + maven_driver() + "</dependencies>")
        path = "app/pom.xml"
        child = maven_pom("app", "<dependencyManagement><dependencies><dependency>" + declaration
                          + "<version>[2.0.0]</version></dependency></dependencies></dependencyManagement>"
                          + "<dependencies><dependency>" + declaration + "</dependency></dependencies>", parent="parent")
        _, manifest = self.captured(self.branch({"pom.xml": parent, path: child},
                                                  {path: child.replace("[2.0.0]", "[3.0.0]")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("package", path, "org.demo:driver", "2.0.0", "3.0.0"),
                         (row["kind"], row["target"], row["package"], row["before"]["version"], row["after"]["version"]))

    def test_maven_reviews_local_and_inherited_transitive_management(self):
        def dependency(name, version):
            return (f"<dependency><groupId>org.demo</groupId><artifactId>{name}</artifactId>"
                    f"<version>{version}</version></dependency>")

        def management(version):
            return ("<dependencyManagement><dependencies>" + dependency("leaf", version)
                    + "</dependencies></dependencyManagement>")

        def pom(name, extra):
            return (f"<project><groupId>org.demo</groupId><artifactId>{name}</artifactId>"
                    f"<version>1</version>{extra}</project>")

        driver = "<dependencies>" + dependency("driver", "1.0") + "</dependencies>"
        parent = ("<parent><groupId>org.demo</groupId><artifactId>parent</artifactId>"
                  "<version>1</version></parent>")
        before = {"pom.xml": pom("parent", "<packaging>pom</packaging>" + management("1.0")),
                  "inherited/pom.xml": pom("inherited", parent + driver),
                  "override/pom.xml": pom("override", parent + management("3.0") + driver),
                  "standalone/pom.xml": pom("standalone", management("1.0") + driver)}
        after = {path: before[path].replace(management("1.0"), management("2.0"))
                 for path in ("pom.xml", "standalone/pom.xml")}
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([("file", "pom.xml", ["pom.xml"]),
                               ("file", "inherited/pom.xml", ["pom.xml"]),
                               ("file", "standalone/pom.xml", ["standalone/pom.xml"])],
                              [(row["kind"], row["target"], row["paths"]) for row in rows])

    def test_maven_distinguishes_an_omitted_classifier_from_literal_default(self):
        def pom(unclassified, classified):
            variants = "".join(f'<dependency><groupId>org.demo</groupId><artifactId>driver</artifactId>'
                               f'<version>{version}</version>{classifier}</dependency>' for version, classifier in
                               ((unclassified, ""), (classified, "<classifier>default</classifier>")))
            return f"<project><dependencies>{variants}</dependencies></project>"

        _, manifest = self.captured(self.branch({"pom.xml": pom("1.0", "2.0")}, {"pom.xml": pom("1.0", "3.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("org.demo:driver", "compile/jar/default", "2.0", "3.0"),
                         (row["package"], row["group"], row["before"]["version"], row["after"]["version"]))

    def test_maven_plugin_dependencies_follow_module_properties_and_inheritance(self):
        version = "$" + "{checkstyle.version}"
        local_version = "$" + "{local.version}"

        def plugin(name, version, inheritance=""):
            return (f"<plugin><artifactId>{name}</artifactId>{inheritance}<dependencies><dependency>"
                    "<groupId>com.puppycrawl.tools</groupId><artifactId>checkstyle</artifactId>"
                    f"<version>{version}</version></dependency></dependencies></plugin>")

        root = ("<project><groupId>org.demo</groupId><artifactId>parent</artifactId><version>1</version>"
                "<properties><checkstyle.version>1.0</checkstyle.version><local.version>1.0</local.version></properties>"
                "<build><plugins>" + plugin("maven-checkstyle-plugin", version)
                + plugin("local-only", local_version, "<inherited>false</inherited>") + "</plugins></build></project>")

        def child(name, version, local):
            return ("<project><parent><groupId>org.demo</groupId><artifactId>parent</artifactId><version>1</version>"
                    f"</parent><artifactId>{name}</artifactId><properties><checkstyle.version>{version}</checkstyle.version>"
                    f"<local.version>{local}</local.version></properties></project>")

        before = {"pom.xml": root, "app/pom.xml": child("app", "2.0", "1.0"),
                  "tool/pom.xml": child("tool", "4.0", "1.0")}
        after = {"pom.xml": root.replace(">1.0</checkstyle.version>", ">1.1</checkstyle.version>"),
                 "app/pom.xml": child("app", "3.0", "1.0"), "tool/pom.xml": child("tool", "4.0", "2.0")}
        managed = (root.replace("<plugins>", "<pluginManagement><plugins>")
                   .replace("</plugins>", "</plugins></pluginManagement>"))
        before["managed/pom.xml"] = managed
        after["managed/pom.xml"] = managed.replace(">1.0</checkstyle.version>", ">1.2</checkstyle.version>")
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("pom.xml", "file", ["pom.xml"]),
                               ("app/pom.xml", "file", ["app/pom.xml", "pom.xml"]),
                               ("managed/pom.xml", "file", ["managed/pom.xml"])],
                              [(row["target"], row["kind"], row["paths"])
                               for row in manifest["dependency_candidates"]])

    def test_maven_inherited_compiler_execution_uses_changed_processor_version(self):
        version = "$" + "{processor.version}"
        parent = (
            "<project><groupId>org.demo</groupId><artifactId>parent</artifactId><version>1</version>"
            "<properties><processor.version>1.0.0</processor.version></properties>"
            "<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId>"
            "<executions><execution><id>compile-processors</id><configuration>"
            "<annotationProcessorPaths><path><groupId>org.demo</groupId><artifactId>processor</artifactId>"
            f"<version>{version}</version></path></annotationProcessorPaths>"
            "</configuration></execution></executions></plugin></plugins></build></project>"
        )
        child = ("<project><parent><groupId>org.demo</groupId><artifactId>parent</artifactId>"
                 "<version>1</version></parent><artifactId>child</artifactId></project>")
        override = child.replace("</project>",
                                 "<properties><processor.version>9.0.0</processor.version></properties></project>")
        _, manifest = self.captured(self.branch(
            {"pom.xml": parent, "child/pom.xml": child, "override/pom.xml": override},
            {"pom.xml": parent.replace("1.0.0", "2.0.0")}))
        self.assertCountEqual([("file", "pom.xml", ["pom.xml"]), ("file", "child/pom.xml", ["pom.xml"])],
                              [(row["kind"], row["target"], row["paths"])
                               for row in manifest["dependency_candidates"]])

    def test_npm_detects_direct_promotion_and_same_version_local_retarget(self):
        driver = {"driver": "1.0.0"}
        direct = {**driver, "leaf": "^1.0.0"}
        entries = {"node_modules/driver": {"version": "1.0.0", "dependencies": {"leaf": "^1.0.0"}},
                   "node_modules/leaf": {"version": "1.0.0"}}
        local = {"name": "local-demo", "version": "1.0.0", "private": True}

        def local_files(target):
            requirements = {"local-demo": "file:" + target}
            return {"app/package.json": json.dumps({"dependencies": requirements}),
                    "app/package-lock.json": locked_npm(requirements, {
                        "node_modules/local-demo": {"resolved": target, "link": True}, target: local})}

        repo = self.branch({"web/package.json": json.dumps({"dependencies": driver}),
                            "web/package-lock.json": locked_npm(driver, entries), **local_files("../first"),
                            "first/package.json": json.dumps(local), "second/package.json": json.dumps(local)},
                           {"web/package.json": json.dumps({"dependencies": direct}),
                            "web/package-lock.json": locked_npm(direct, entries), **local_files("../second")})
        context, manifest = self.captured(repo)
        rows = review_dependencies.candidates(context, manifest, api)
        self.assertEqual([("app", "local-demo"), ("web", "leaf")], [(row["target"], row.get("package")) for row in rows])
        source, direct = rows
        self.assertEqual(("first/package.json", "second/package.json"),
                         (source["before"]["local_path"], source["after"]["local_path"]))
        self.assertEqual(("1.0.0", "1.0.0"), (source["before"]["version"], source["after"]["version"]))
        self.assertEqual(["web/package.json", "dependencies"], direct["group"])
        self.assertIsNone(direct["before"])
        self.assertEqual("1.0.0", direct["after"]["version"])

    def test_npm_workspace_single_star_preserves_nested_install_root(self):
        nested = "packages/a/tools/b/"
        project = {"driver": "1.0.0"}

        def lock(leaf):
            return locked_npm(project, {
                "node_modules/driver": {"version": "1.0.0"}, "node_modules/leaf": {"version": leaf}})

        repo = self.branch({"package.json": '{"workspaces":["packages/*"]}', "packages/a/package.json": '{"name":"a"}',
                            nested + "package.json": json.dumps({"dependencies": project}),
                            nested + "package-lock.json": lock("1.0.0")},
                           {nested + "package-lock.json": lock("1.1.0")})
        context, manifest = self.captured(repo)
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual((nested[:-1], "leaf", "1.1.0"), (row["target"], row["package"], row["after"]["version"]))

    def test_npm_reviews_implicit_workspace_rename_and_same_version_retarget(self):
        def inputs(name, directory, *, lock=True):
            root = {"name": "root", "workspaces": ["packages/*"]}
            member = {"name": name, "version": "1.0.0"}
            files = {"package.json": json.dumps(root), directory + "/package.json": json.dumps(member)}
            if lock:
                files["package-lock.json"] = json.dumps({"lockfileVersion": 3, "packages": {
                    "": root, directory: member, "node_modules/" + name: {"resolved": directory, "link": True}}})
            return files

        first = "packages/first"
        second = "packages/second"
        repo = self.branch(inputs("old-name", first), inputs("new-name", first))
        _, manifest = self.captured(repo)
        rows = [item for item in manifest["dependency_candidates"] if item["kind"] == "package"]
        self.assertCountEqual([("old-name", first + "/package.json", None),
                               ("new-name", None, first + "/package.json")],
                              [(row["package"], (row["before"] or {}).get("local_path"),
                                (row["after"] or {}).get("local_path")) for row in rows])
        before = inputs("old-name", first)
        after = {first + "/package.json": inputs("new-name", first)[first + "/package.json"]}
        _, manifest = self.captured(self.branch(before, after, name="stale-workspace-lock"))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("file", [first + "/package.json"]), (row["kind"], row["paths"]))

        for lock in (True, False):
            with self.subTest(lock=lock):
                before, after = inputs("local", first, lock=lock), inputs("local", second, lock=lock)
                _, manifest = self.captured(self.branch(before, {**after, first + "/package.json": None},
                                                        name=f"retarget-{lock}"))
                row, = [item for item in manifest["dependency_candidates"] if item["kind"] == "package"]
                self.assertEqual(("local", first + "/package.json", second + "/package.json"),
                                 (row["package"], row["before"]["local_path"], row["after"]["local_path"]))
                self.assertEqual(("1.0.0", "1.0.0"), (row["before"]["version"], row["after"]["version"]))

        scoped = "packages/@scope/member/package.json"
        before = {"package.json": '{"workspaces":["packages/*/*"]}', scoped: '{"version":"1.0.0"}'}
        _, manifest = self.captured(self.branch(before, {scoped: '{"version":"2.0.0"}'}, name="scoped-member"))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("@scope/member", scoped, "2.0.0"),
                         (row["package"], row["after"]["local_path"], row["after"]["version"]))

    def test_npm_deduplicates_a_root_declaration_and_checks_workspace_lock_consistency(self):
        def inputs(version, lock_version):
            root = {"workspaces": ["packages/*"], "dependencies": {"local": "*"}}
            consumer = {"name": "consumer", "version": "1.0.0", "dependencies": {"local": "*"}}
            local = {"name": "local", "version": version}
            packages = {"": root, "packages/local": {**local, "version": lock_version},
                        "packages/consumer": consumer,
                        "node_modules/local": {"link": True, "resolved": "packages/local"},
                        "node_modules/consumer": {"link": True, "resolved": "packages/consumer"}}
            return {"package.json": json.dumps(root), "packages/local/package.json": json.dumps(local),
                    "packages/consumer/package.json": json.dumps(consumer),
                    "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": packages})}

        for lock_version in ("1.0.0", "2.0.0"):
            with self.subTest(lock_matches=lock_version == "2.0.0"):
                _, manifest = self.captured(self.branch(inputs("1.0.0", "1.0.0"), inputs("2.0.0", lock_version),
                                                        name=f"workspace-{lock_version}"))
                rows = manifest["dependency_candidates"]
                if lock_version == "1.0.0":
                    self.assertEqual([("file", ".")], [(row["kind"], row["target"]) for row in rows])
                else:
                    self.assertCountEqual([("package", ".", "local", "2.0.0"),
                                           ("package", "packages/consumer", "local", "2.0.0")],
                                          [(row["kind"], row["target"], row["package"], row["after"]["version"])
                                           for row in rows])

    def test_npm_and_nuget_reject_incompatible_resolved_ranges(self):
        before, after = ({"driver": "^" + version} for version in ("1.0.0", "2.0.0"))
        locked = {"node_modules/driver": {"version": "1.0.0"}}
        stale = json.loads(nuget_lock("1.0.0", "1.2.0"))
        stale["dependencies"]["net8.0"]["Example"]["requested"] = "[2.0.0,)"
        repo = self.branch({"web/package.json": json.dumps({"dependencies": before}),
                            "web/package-lock.json": locked_npm(before, locked),
                            "app.csproj": nuget_project(), "packages.lock.json": nuget_lock("1.0.0", "1.2.0")},
                           {"web/package.json": json.dumps({"dependencies": after}),
                            "web/package-lock.json": locked_npm(after, locked),
                            "app.csproj": nuget_project(version="2.0.0"), "packages.lock.json": json.dumps(stale)})
        context, manifest = self.captured(repo)
        rows = review_dependencies.candidates(context, manifest, api)
        self.assertEqual({("npm", "file"), ("nuget", "file")}, {(r["ecosystem"], r["kind"]) for r in rows})
        self.assertEqual(2, len(rows))
        self.assertTrue(all("contradicts" in row["reason"] for row in rows))

    def test_npm_hoisted_transitive_upgrade_keeps_install_root_candidate(self):
        root = {"workspaces": ["packages/*"]}
        prod = {"name": "prod", "version": "1.0.0", "dependencies": {"driver": "1.0.0"}}
        tools = {"name": "tools", "version": "1.0.0", "devDependencies": {"leaf": "^1.0.0"}}

        def lock(version):
            return json.dumps({"lockfileVersion": 3, "packages": {
                "": root, "packages/prod": prod, "packages/tools": tools,
                "node_modules/prod": {"link": True, "resolved": "packages/prod"},
                "node_modules/tools": {"link": True, "resolved": "packages/tools"},
                "node_modules/driver": {"version": "1.0.0", "dependencies": {"leaf": "^1.0.0"}},
                "node_modules/leaf": {"version": version},
            }})

        before = {"package.json": json.dumps(root), "packages/prod/package.json": json.dumps(prod),
                  "packages/tools/package.json": json.dumps(tools), "package-lock.json": lock("1.0.0")}
        _, manifest = self.captured(self.branch(before, {"package-lock.json": lock("1.1.0")}))
        self.assertCountEqual([(".", "leaf", "node_modules/leaf", "1.0.0", "1.1.0"),
                               ("packages/tools", "leaf", ["packages/tools/package.json", "devDependencies"],
                                "1.0.0", "1.1.0")],
                              [(row["target"], row["package"], row["group"], row["before"]["version"],
                                row["after"]["version"]) for row in manifest["dependency_candidates"]])

    def test_npm_disabled_or_unresolved_package_lock_keeps_lock_only_change_manual(self):
        declarations = {"leaf": "^1.0.0"}
        before, after = {}, {}
        for target, setting in (("disabled", "false"), ("dynamic", "$" + "{PACKAGE_LOCK}"), ("enabled", "true")):
            before[target + "/package.json"] = json.dumps({"dependencies": declarations})
            before[target + "/.npmrc"] = "package-lock=" + setting + "\n"
            before[target + "/package-lock.json"] = locked_npm(declarations, {"node_modules/leaf": {"version": "1.0.0"}})
            after[target + "/package-lock.json"] = locked_npm(declarations, {"node_modules/leaf": {"version": "1.1.0"}})
        before["settings/package.json"] = before["enabled/package.json"]
        before["settings/package-lock.json"] = before["enabled/package-lock.json"]
        before["settings/.npmrc"] = "package-lock=true\n"
        after["settings/.npmrc"] = "package-lock=false\n"
        _, manifest = self.captured(self.branch(before, after))
        rows = {row["target"]: row for row in manifest["dependency_candidates"]}
        self.assertEqual(4, len(manifest["dependency_candidates"]))
        self.assertEqual({"disabled", "dynamic", "enabled", "settings"}, set(rows))
        for target in ("disabled", "dynamic"):
            self.assertEqual(("file", [target + "/package-lock.json"]), (rows[target]["kind"], rows[target]["paths"]))
        self.assertEqual(("package", "locked", "1.1.0"),
                         (rows["enabled"]["kind"], rows["enabled"]["after"]["basis"], rows["enabled"]["after"]["version"]))
        self.assertEqual(("file", ["settings/.npmrc"]), (rows["settings"]["kind"], rows["settings"]["paths"]))

    def test_nuget_restore_sources_are_reviewed_without_version_changes(self):
        names = ("RestoreSources", "RestoreAdditionalProjectSources", "RestoreConfigFile")
        before = {f"{name}/app.csproj": nuget_project(f"<{name}>old</{name}>") for name in names}
        after = {path: body.replace(">old<", ">new<") for path, body in before.items()}
        context, manifest = self.captured(self.branch(before, after))
        rows = review_dependencies.candidates(context, manifest, api)
        self.assertCountEqual([(path, "file", [path]) for path in before],
                              [(row["target"], row["kind"], row["paths"]) for row in rows])

    def test_nuget_runtime_delta_uses_framework_inheritance_and_checks_edges(self):
        def lock(leaf, runtime, *, framework="net8.0"):
            targets = {
                framework: {
                    "Example": {"type": "Direct", "requested": "1.0.0", "resolved": "1.0.0",
                                "dependencies": {"LEAF": "[1.0.0, 2.0.0)"}},
                    "Leaf": {"type": "Transitive", "resolved": leaf},
                },
            }
            if runtime is not None:
                targets["net8.0/win-x64"] = runtime
            return json.dumps({"version": 2, "dependencies": targets})

        def leaf(version):
            return {"Leaf": {"type": "Transitive", "resolved": version}}

        project = nuget_project("<RuntimeIdentifier>win-x64</RuntimeIdentifier>")
        cases = {
            "inherited": (lock("1.1.0", {}), lock("1.2.0", {})),
            "converged": (lock("1.1.0", leaf("1.2.0")), lock("1.2.0", {})),
            "dropped": (lock("1.1.0", {}), lock("1.1.0", {
                "Example": {"type": "Direct", "requested": "1.0.0", "resolved": "1.0.0"},
            })),
            "framework-range": (lock("1.1.0", {}), lock("2.0.0", {})),
            "runtime-range": (lock("1.1.0", {}), lock("1.1.0", leaf("2.0.0"))),
            "missing-framework": (lock("1.1.0", {}), lock("1.1.0", {}, framework="net9.0")),
            "missing-runtime": (lock("1.1.0", {}), lock("1.1.0", None)),
        }
        before = {f"{name}/App.csproj": project for name in cases}
        before.update({f"{name}/packages.lock.json": pair[0] for name, pair in cases.items()})
        after = {f"{name}/packages.lock.json": pair[1] for name, pair in cases.items()}
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([
            ("inherited/App.csproj", "net8.0", "leaf", "1.1.0", "1.2.0"),
            ("inherited/App.csproj", "net8.0/win-x64", "leaf", "1.1.0", "1.2.0"),
            ("converged/App.csproj", "net8.0", "leaf", "1.1.0", "1.2.0"),
            ("dropped/App.csproj", "net8.0/win-x64", "leaf", "1.1.0", None),
        ], [(row["target"], row["group"], row["package"], row["before"]["version"], (row["after"] or {}).get("version"))
            for row in rows if row["kind"] == "package"])
        reasons = {"framework-range": "contradicts example's range", "runtime-range": "contradicts example's range",
                   "missing-framework": "no matching framework", "missing-runtime": "missing declared runtime targets"}
        fallbacks = {row["target"]: row for row in rows if row["kind"] == "file"}
        self.assertEqual({f"{name}/App.csproj" for name in reasons}, set(fallbacks))
        for name, reason in reasons.items():
            row = fallbacks[f"{name}/App.csproj"]
            self.assertEqual([f"{name}/packages.lock.json"], row["paths"])
            self.assertIn(reason, row["reason"])

    def test_nuget_finds_changed_custom_lock_from_unchanged_project(self):
        configuration = "<NuGetLockFilePath>../locks/deps.lock.json</NuGetLockFilePath>"
        changed = "locks/deps.lock.json"
        repo = self.branch({"app/App.csproj": nuget_project(configuration), changed: nuget_lock("1.0.0", "1.2.0"),
                            "app/packages.lock.json": nuget_lock("1.0.0", "1.2.0")},
                           {changed: nuget_lock("1.0.0", "1.3.0"),
                            "app/packages.lock.json": nuget_lock("1.0.0", "1.9.0")})
        context, manifest = self.captured(repo)
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(("app/App.csproj", "leaf", [changed], "1.3.0"),
                         (row["target"], row["package"], row["paths"], row["after"]["version"]))

    def test_nuget_global_package_reference_child_version_uses_imported_property(self):
        before = {
            "App.csproj": "<Project />",
            "Directory.Packages.props": (
                '<Project><Import Project="Analyzer.props" /><ItemGroup>'
                '<GlobalPackageReference Include="Example.Analyzer"><Version>$(AnalyzerVersion)</Version>'
                "</GlobalPackageReference></ItemGroup></Project>"
            ),
            "Analyzer.props": "<Project><PropertyGroup><AnalyzerVersion>[1.0.0]</AnalyzerVersion></PropertyGroup></Project>",
        }
        _, manifest = self.captured(self.branch(before, {"Analyzer.props": before["Analyzer.props"].replace("1.0.0", "2.0.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("nuget", "file", "App.csproj", ["Analyzer.props"]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))

    def test_nuget_finds_custom_locks_from_nearest_build_props_and_project_overrides(self):
        def property_path(path):
            return f"<NuGetLockFilePath>{path}</NuGetLockFilePath>"

        def props(path):
            return f"<Project><PropertyGroup>{property_path(path)}</PropertyGroup></Project>"

        paths = ("locks/root.json", "locks/near.json", "locks/project.json")
        before = {"Directory.Build.props": props("../locks/root.json"), "services/Directory.Build.props":
                  props("../locks/near.json"), "tools/Tool.csproj": nuget_project(),
                  "services/Api.csproj": nuget_project(),
                  "services/Worker.csproj": nuget_project(property_path("../locks/project.json")),
                  **dict.fromkeys(paths, nuget_lock("1.0.0", "1.1.0"))}
        _, manifest = self.captured(self.branch(before, dict.fromkeys(paths, nuget_lock("1.0.0", "1.2.0"))))
        self.assertCountEqual([("tools/Tool.csproj", [paths[0]], "1.2.0"),
                               ("services/Api.csproj", [paths[1]], "1.2.0"),
                               ("services/Worker.csproj", [paths[2]], "1.2.0")],
                              [(row["target"], row["paths"], row["after"]["version"])
                               for row in manifest["dependency_candidates"]])

    def test_nuget_late_targets_bind_nearest_enabled_custom_lock(self):
        def targets(name):
            return f"<Project><PropertyGroup><NuGetLockFilePath>../locks/{name}.json</NuGetLockFilePath></PropertyGroup></Project>"

        before = {"Directory.Build.targets": targets("root"), "src/Directory.Build.targets": targets("near"),
                  "src/App.csproj": nuget_project("<NuGetLockFilePath>../locks/project.json</NuGetLockFilePath>"),
                  "worker/Worker.csproj": nuget_project(),
                  "opt-out/Directory.Build.targets": targets("ignored"),
                  "opt-out/Ignore.csproj": nuget_project("<ImportDirectoryBuildTargets>false</ImportDirectoryBuildTargets>")}
        paths = [f"locks/{name}.json" for name in ("near", "root", "project", "ignored")]
        before.update(dict.fromkeys(paths, nuget_lock("1.0.0", "1.2.0")))
        _, manifest = self.captured(self.branch(before, dict.fromkeys(paths, nuget_lock("1.0.0", "1.3.0"))))
        self.assertCountEqual([("src/App.csproj", ["locks/near.json"], "1.3.0"),
                               ("worker/Worker.csproj", ["locks/root.json"], "1.3.0")],
                              [(row["target"], row["paths"], row["after"]["version"])
                               for row in manifest["dependency_candidates"]])

    def test_nuget_conditional_targets_keep_literal_lock_as_manual_input(self):
        targets = ('<Project><Choose><When Condition="\'$(Configuration)\' == \'Release\'">'
                   '<PropertyGroup><NuGetLockFilePath>pins.json</NuGetLockFilePath></PropertyGroup>'
                   '</When></Choose></Project>')
        before = {"App.csproj": nuget_project(), "Directory.Build.targets": targets,
                  "pins.json": nuget_lock("1.0.0", "1.2.0")}
        _, manifest = self.captured(self.branch(before, {"pins.json": nuget_lock("1.0.0", "1.3.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("App.csproj", "file", ["pins.json"]), (row["target"], row["kind"], row["paths"]))

    def test_nuget_conditional_child_version_metadata_requires_file_review(self):
        for field in ("Version", "VersionOverride"):
            with self.subTest(metadata=field):
                declaration = ("<Project><ItemGroup><PackageReference Include='Example'>"
                               f"<{field}>[1.0.0]</{field}>"
                               f'<{field} Condition="\'$(Configuration)\' == \'Release\'">[2.0.0]</{field}>'
                               "</PackageReference></ItemGroup></Project>")
                path = f"app/{field}.csproj"
                _, manifest = self.captured(self.branch({path: declaration},
                                                        {path: declaration.replace("2.0.0", "3.0.0")}, name=field))
                row, = manifest["dependency_candidates"]
                self.assertEqual(("file", path, [path]), (row["kind"], row["target"], row["paths"]))

    def test_nuget_transitive_pins_distinguish_matching_missing_and_stale_locks(self):
        project = nuget_project().replace(' Version="1.0.0"', "")
        props_file = "Directory.Packages.props"
        props = ('<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>'
                 '<CentralPackageTransitivePinningEnabled>true</CentralPackageTransitivePinningEnabled></PropertyGroup>'
                 '<ItemGroup><PackageVersion Include="Example" Version="1.0.0" />'
                 '<PackageVersion Include="Leaf" Version="[{version}]" /></ItemGroup></Project>')

        def lock(leaf):
            document = json.loads(nuget_lock("1.0.0", leaf))
            document["dependencies"]["net8.0"]["Leaf"].update(type="CentralTransitive", requested=f"[{leaf}]")
            return json.dumps(document)

        for label in ("missing", "stale", "matching", "inactive"):
            with self.subTest(case=label):
                declaration = props.replace("Enabled>true", "Enabled>false") if label == "inactive" else props
                before = {"Api.csproj": project, props_file: declaration.format(version="1.2.0")}
                after = {props_file: declaration.format(version="1.3.0")}
                if label in ("stale", "matching"):
                    before["packages.lock.json"] = lock("1.2.0")
                if label == "matching":
                    after["packages.lock.json"] = lock("1.3.0")
                _, manifest = self.captured(self.branch(before, after, name=label))
                rows = manifest["dependency_candidates"]
                if label == "inactive":
                    self.assertEqual([], rows)
                elif label == "matching":
                    row, = rows
                    self.assertEqual(("package", "leaf", "1.2.0", "1.3.0"),
                                     (row["kind"], row["package"], row["before"]["version"], row["after"]["version"]))
                else:
                    self.assertEqual([("file", "Api.csproj", [props_file])],
                                     [(row["kind"], row["target"], row["paths"]) for row in rows])

    def test_nuget_canonicalizes_asset_metadata_and_detects_runtime_exclusion(self):
        variant = nuget_project(metadata='IncludeAssets="compile; runtime" PrivateAssets="all"')
        equivalent = (variant.replace(' IncludeAssets="compile; runtime" PrivateAssets="all" />',
                     '><IncludeAssets>runtime;compile</IncludeAssets><PrivateAssets>all</PrivateAssets></PackageReference>'))
        repo = self.branch({"src/App.csproj": nuget_project(), "tools/Tool.csproj": variant},
                           {"src/App.csproj": nuget_project(metadata='ExcludeAssets="runtime"'), "tools/Tool.csproj": equivalent})
        context, manifest = self.captured(repo)
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(("src/App.csproj", "file"), (row["target"], row["kind"]))

    def test_pip_discovers_nested_requirements_and_constraint_paths(self):
        files = {"requirements.txt": "-r inputs/stack.in\n", "inputs/stack.in": "--requirement ../deps/base.txt\n",
                 "deps/base.txt": "leaf==1.0\n", "tools/requirements.txt": "-c inputs/constraints.in\ndriver>=1\n",
                 "tools/inputs/constraints.in": "driver==1.0\n"}
        context, manifest = self.captured(self.branch(files, {"deps/base.txt": "leaf==2.0\n",
                                                               "tools/inputs/constraints.in": "driver==2.0\n"}))
        install, constraint = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(("requirements.txt", ["deps/base.txt"], "leaf", "2.0"),
                         (install["target"], install["paths"], install["package"], install["after"]["version"]))
        self.assertEqual(("tools/requirements.txt", ["tools/inputs/constraints.in"], "file"),
                         (constraint["target"], constraint["paths"], constraint["kind"]))

    def test_pip_preserves_source_options_in_include_traversal_order(self):
        index = "--index-url https://example.invalid/simple\n"
        extra = "--extra-index-url https://mirror.invalid/simple\n"
        content = "leaf==1.0\n"
        before = {"requirements.txt": index + "-r deps/sources.txt\n" + content, "deps/sources.txt": extra}
        after = {"requirements.txt": "-r deps/sources.txt\n" + index + content}
        context, manifest = self.captured(self.branch(before, after))
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(("file", "requirements.txt", ["requirements.txt"]), (row["kind"], row["target"], row["paths"]))

    def test_pip_repeated_includes_with_ordered_source_options_remain_manual(self):
        root = "requirements.txt"
        pinned = "inputs/lib.txt"
        before = {root: "-r inputs/lib.txt\n-r inputs/override.txt\n-r inputs/lib.txt\n",
                  pinned: "--index-url https://example.invalid/simple\nleaf==1.0\n",
                  "inputs/override.txt": "--index-url https://mirror.invalid/simple\n"}
        _, manifest = self.captured(self.branch(before, {pinned: before[pinned].replace("1.0", "2.0")}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("file", root, [pinned]), (row["kind"], row["target"], row["paths"]))
        self.assertIn("Repeated pip source options", row["reason"])

    def test_pip_diamond_include_visits_each_fixed_input_once(self):
        class CountingSnapshot:
            relative = staticmethod(review_dependencies.Snapshot.relative)

            def __init__(self, files):
                self.files = files
                self.visits = []

            def parse(self, path, parser):
                self.visits.append(path)
                return parser(self.files[path])

        count = 16
        files = {f"{index}.txt": (f"-r {index + 1}.txt\n-r {index + 2}.txt\n".encode()
                                  if index + 2 < count else b"leaf==1.0\n")
                 for index in range(count)}
        snapshot = CountingSnapshot(files)
        inputs, inventory, error = review_dependencies.pip_project(snapshot, "0.txt")
        self.assertIsNone(error)
        self.assertEqual(set(files), inputs)
        self.assertCountEqual(list(files), snapshot.visits)
        (package,) = inventory.packages.values()
        self.assertEqual("1.0", package.version)

    def test_pip_applies_nested_constraints_to_extras_without_using_host_markers(self):
        path = "requirements.txt"
        constraint = "rules/limit.in"
        for label, marker in (("unconditional", ""), ("disjoint", '; python_version < "3.10"'),
                              ("overlapping", '; python_version >= "3.11"')):
            with self.subTest(case=label):
                before = {path: "-r deps/run.in\n", "deps/run.in": "-c ../rules/include.in\n"
                          'Acme.Lib[extra]==1.0; python_version >= "3.10"\n',
                          "rules/include.in": "-c limit.in\n", constraint: "acme-lib==1.0" + marker + "\n"}
                after = {"deps/run.in": before["deps/run.in"].replace("==1.0", "==2.0")}
                _, manifest = self.captured(self.branch(before, after, name=label))
                row, = manifest["dependency_candidates"]
                self.assertEqual(path, row["target"])
                if label == "disjoint":
                    self.assertEqual(("package", "acme-lib", "1.0", "2.0"),
                                     (row["kind"], row["package"], row["before"]["version"], row["after"]["version"]))
                else:
                    self.assertEqual("file", row["kind"])

    def test_pip_public_and_local_pins_keep_constraint_applicability(self):
        before = {
            "public/requirements.txt": "-c limit.in\nlibrary==2.0+vendor\n",
            "public/limit.in": "library==2.0+vendor\n",
            "local/requirements.txt": "-c limit.in\nlibrary==2.0+old\n",
            "local/limit.in": "library==2.0\n",
        }
        after = {
            "public/requirements.txt": "-c limit.in\nlibrary==2.0\n",
            "local/requirements.txt": "-c limit.in\nlibrary==2.0+vendor\n",
        }
        _, manifest = self.captured(self.branch(before, after))
        rows = {row["target"]: row for row in manifest["dependency_candidates"]}
        self.assertEqual(set(after), set(rows))
        self.assertEqual("file", rows["public/requirements.txt"]["kind"])
        local = rows["local/requirements.txt"]
        self.assertEqual("package", local["kind"])
        self.assertEqual(("pinned", "2.0+old"), (local["before"]["basis"], local["before"]["version"]))
        self.assertEqual(("pinned", "2.0+vendor"), (local["after"]["basis"], local["after"]["version"]))

    def test_pip_pin_to_range_preserves_identity_and_independent_upgrades(self):
        before = {"requirements.txt": 'pkg[build]==1.0; python_version >= "3.10"\nother==2.0\nremoved==1.0\n'}
        after = {"requirements.txt": "Pkg[build]>=1.0; python_version>='3.10'\nother==3.0\n"}
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([("file", None), ("package", "other"), ("package", "removed")],
                              [(row["kind"], row.get("package")) for row in rows])
        packages = {row["package"]: row for row in rows if row["kind"] == "package"}
        self.assertEqual(("2.0", "3.0"), (packages["other"]["before"]["version"], packages["other"]["after"]["version"]))
        self.assertIsNone(packages["removed"]["after"])

    def test_gradle_legacy_lock_only_matters_for_unmigrated_configuration(self):
        prefix = "gradle/dependency-locks/"
        legacy = prefix + "runtimeClasspath.lockfile"
        shadowed = prefix + "compileClasspath.lockfile"
        empty = prefix + "ignoredClasspath.lockfile"
        before = {"gradle.lockfile": "org.demo:leaf:1.0=compileClasspath\nempty=ignoredClasspath\n",
                  "build.gradle": "dependencyLocking { lockAllConfigurations() }\n",
                  **dict.fromkeys((legacy, shadowed, empty), "org.demo:leaf:1.0\n")}
        context, manifest = self.captured(self.branch(before, dict.fromkeys((legacy, shadowed, empty), "org.demo:leaf:2.0\n")))
        row, = review_dependencies.candidates(context, manifest, api)
        self.assertEqual(("gradle", "file", [legacy]), (row["ecosystem"], row["kind"], row["paths"]))

    def test_gradle_distinguishes_empty_missing_populated_and_legacy_lock_states(self):
        legacy = "fallback/gradle/dependency-locks/runtimeClasspath.lockfile"
        before = {"strict/gradle.lockfile": "empty=compileClasspath,runtimeClasspath\n",
                  "populated/gradle.lockfile": "empty=runtimeClasspath\n",
                  "fallback/gradle.lockfile": "empty=runtimeClasspath\n",
                  legacy: "org.demo:leaf:1.0\n", "reordered/gradle.lockfile": "empty=api,test\n",
                  "combined/gradle.lockfile": "empty=runtimeClasspath,testRuntimeClasspath\n",
                  "combined/gradle/dependency-locks/runtimeClasspath.lockfile": "org.demo:leaf:1.0\n",
                  "legacy-only/gradle.lockfile": "empty=compileClasspath\n",
                  "legacy-only/gradle/dependency-locks/runtimeClasspath.lockfile": "org.demo:leaf:1.0\n"}
        after = {"strict/gradle.lockfile": "empty=compileClasspath\n",
                 "populated/gradle.lockfile": "org.demo:leaf:1.0=runtimeClasspath\nempty=\n",
                 "fallback/gradle.lockfile": "empty=\n", "reordered/gradle.lockfile": "empty=test,api\n",
                 "combined/gradle.lockfile": "empty=\n",
                 "legacy-only/gradle.lockfile": "# formatting\nempty=compileClasspath\n",
                 "legacy-only/gradle/dependency-locks/runtimeClasspath.lockfile": None}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("strict/gradle.lockfile", "file", ["strict/gradle.lockfile"], None),
                               ("populated/gradle.lockfile", "package", ["populated/gradle.lockfile"], "org.demo:leaf"),
                               (legacy, "file", ["fallback/gradle.lockfile"], None),
                               ("combined/gradle.lockfile", "file", ["combined/gradle.lockfile"], None),
                               ("combined/gradle/dependency-locks/runtimeClasspath.lockfile",
                                "file", ["combined/gradle.lockfile"], None),
                               ("legacy-only/gradle/dependency-locks/runtimeClasspath.lockfile", "file",
                                ["legacy-only/gradle.lockfile",
                                 "legacy-only/gradle/dependency-locks/runtimeClasspath.lockfile"], None)],
                              [(row["target"], row["kind"], row["paths"], row.get("package"))
                               for row in manifest["dependency_candidates"]])

    def test_pip_discovers_standalone_requirements_directory_files(self):
        before = {"requirements/prod.txt": "driver==1.0\n", "requirements/tools/lint.in": "linter==1.0\n",
                  "requirements/constraints.in": "driver==1.0\n", "requirements/dev.txt": "-c constraints.in\ndriver>=1\n"}
        after = {"requirements/prod.txt": "driver==2.0\n", "requirements/tools/lint.in": "linter==2.0\n",
                 "requirements/constraints.in": "driver==2.0\n"}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("requirements/prod.txt", "package", ["requirements/prod.txt"], "driver"),
                               ("requirements/tools/lint.in", "package", ["requirements/tools/lint.in"], "linter"),
                               ("requirements/dev.txt", "file", ["requirements/constraints.in"], None)],
                              [(row["target"], row["kind"], row["paths"], row.get("package"))
                               for row in manifest["dependency_candidates"]])

    def test_pip_keeps_install_root_when_another_root_includes_it(self):
        before = {"requirements.txt": "leaf==1.0\n", "requirements-dev.txt": "-r requirements.txt\n-c pins.in\n",
                  "pins.in": "leaf==1.0\n"}
        _, manifest = self.captured(self.branch(before, {"requirements.txt": "leaf==2.0\n"}))
        rows = {row["target"]: row for row in manifest["dependency_candidates"]}
        self.assertEqual({"requirements.txt", "requirements-dev.txt"}, set(rows))
        self.assertEqual(("package", "2.0"), (rows["requirements.txt"]["kind"], rows["requirements.txt"]["after"]["version"]))
        self.assertEqual(("file", ["requirements.txt"]), (rows["requirements-dev.txt"]["kind"], rows["requirements-dev.txt"]["paths"]))


    def test_nuget_evaluates_imported_versions_and_fixed_custom_locks(self):
        project = nuget_project(version="$(CopiedVersion)").replace(
            "<Project>", '<Project><Import Project="../config/entry.props" />')
        entry = '<Project><Import Project="nested/versions.props" /></Project>'
        versions = ('<Project><PropertyGroup><VersionValue>[1.0.0]</VersionValue>'
                    '<CopiedVersion>$(versionvalue)</CopiedVersion><VersionValue>[9.0.0]</VersionValue>'
                    '</PropertyGroup></Project>')
        pins = "worker/locks/pins.json"
        configuration = "<NuGetLockFilePath>$(MSBuildProjectDirectory)/locks/pins.json</NuGetLockFilePath>"
        before = {"app/App.csproj": project, "config/entry.props": entry, "config/nested/versions.props": versions,
                  "worker/Worker.csproj": nuget_project(configuration), pins: nuget_lock("1.0.0", "1.2.0"),
                  "worker/packages.lock.json": nuget_lock("1.0.0", "1.9.0")}
        after = {"config/nested/versions.props": versions.replace("[1.0.0]", "[2.0.0]"),
                 pins: nuget_lock("1.0.0", "1.3.0"), "worker/packages.lock.json": nuget_lock("1.0.0", "1.9.1")}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([
            ("app/App.csproj", ["config/nested/versions.props"], "example", "1.0.0", "2.0.0", "pinned"),
            ("worker/Worker.csproj", [pins], "leaf", "1.2.0", "1.3.0", "locked"),
        ], [(row["target"], row["paths"], row.get("package"), (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version"), (row.get("after") or {}).get("basis"))
            for row in manifest["dependency_candidates"]])

    def test_nuget_keeps_changed_inputs_when_evaluation_is_uncertain(self):
        conditional_import = """<Import Project="Dependency.props" Condition="'$(Configuration)' == 'Release'" />"""
        cycle = '<Import Project="Loop.props" />'
        property_group = ("""<PropertyGroup Condition="'$(Configuration)' == 'Release'">"""
                          '<SelectedVersion>[1.0.0]</SelectedVersion></PropertyGroup>')
        conditional_path = "conditional/Dependency.props"
        cycle_path = "cyclic/Dependency.props"
        property_path = "conditional-value/App.csproj"
        before = {
            "conditional/App.csproj": f"<Project>{conditional_import}</Project>",
            conditional_path: nuget_project(version="[1.0.0]"),
            "cyclic/App.csproj": f'<Project>{cycle}<Import Project="Dependency.props" /></Project>',
            "cyclic/Loop.props": f"<Project>{cycle}</Project>",
            cycle_path: nuget_project(version="[1.0.0]"),
            property_path: nuget_project(version="$(SelectedVersion)").replace("<Project>", "<Project>" + property_group),
        }
        after = {path: before[path].replace("[1.0.0]", "[2.0.0]")
                 for path in (conditional_path, cycle_path, property_path)}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([
            ("file", "conditional/App.csproj", [conditional_path]), ("file", "cyclic/App.csproj", [cycle_path]),
            ("file", property_path, [property_path]),
        ], [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_npm_checks_hoisted_transitive_ranges(self):
        declarations = {"driver": "1.0.0"}
        before, after = {}, {}
        for target in ("incompatible", "missing", "optional", "override"):
            driver = {"version": "1.0.0", "dependencies": {"leaf": "^1.0.0"}}
            project = {"dependencies": declarations}
            if target == "optional":
                driver["dependencies"]["leaf"] = "^2.0.0"
                driver["optionalDependencies"] = {"leaf": "^1.0.0", "uninstalled": "^1.0.0"}
            if target == "override":
                project["overrides"] = {"driver": {"leaf": "2.0.0"}}
            before[f"{target}/package.json"] = json.dumps(project)
            lock_path = f"{target}/package-lock.json"
            entries = {"node_modules/driver": driver, "node_modules/leaf": {"version": "1.1.0"}}
            before[lock_path] = locked_npm(declarations, entries)
            if target == "missing":
                entries.pop("node_modules/leaf")
            else:
                entries["node_modules/leaf"]["version"] = "1.2.0" if target == "optional" else "2.0.0"
            after[lock_path] = locked_npm(declarations, entries)

        _, manifest = self.captured(self.branch(before, after))
        rows = {row["target"]: row for row in manifest["dependency_candidates"]}
        self.assertEqual({"incompatible", "missing", "optional", "override"}, set(rows))
        self.assertEqual(4, len(manifest["dependency_candidates"]))
        for target, reason in (("incompatible", "contradicts"), ("missing", "no applicable installation"),
                               ("override", "override")):
            with self.subTest(target=target):
                row = rows[target]
                self.assertEqual(("file", [f"{target}/package-lock.json"]), (row["kind"], row["paths"]))
                self.assertIn(reason, row["reason"])
        optional = rows["optional"]
        self.assertEqual(("package", "leaf", "locked", "1.2.0"),
                         (optional["kind"], optional["package"], optional["after"]["basis"],
                          optional["after"]["version"]))

    def test_maven_reviews_bom_and_build_extensions(self):
        bom = ('<project><groupId>org.demo</groupId><artifactId>platform</artifactId><version>1</version>'
               '<packaging>pom</packaging><dependencyManagement><dependencies><dependency>'
               '<groupId>org.demo</groupId><artifactId>leaf</artifactId><version>1.0.0</version>'
               '</dependency></dependencies></dependencyManagement></project>')
        consumer = ('<project><dependencyManagement><dependencies><dependency>'
                    '<groupId>org.demo</groupId><artifactId>platform</artifactId><version>1</version>'
                    '<type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement>'
                    '<dependencies><dependency><groupId>org.demo</groupId><artifactId>leaf</artifactId>'
                    '</dependency></dependencies></project>')
        build = ('<project><properties><extension.version>1.0.0</extension.version></properties>'
                 '<build><extensions><extension><groupId>org.demo</groupId><artifactId>extension</artifactId>'
                 '<version>${extension.version}</version></extension></extensions></build></project>')
        before = {"platform/pom.xml": bom, "consumer/pom.xml": consumer, "build/pom.xml": build}
        after = {path: before[path].replace("1.0.0", "2.0.0") for path in ("platform/pom.xml", "build/pom.xml")}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("file", path, [path]) for path in after],
                              [(row["kind"], row["target"], row["paths"])
                               for row in manifest["dependency_candidates"]])

    def test_gradle_uses_the_configured_lock_and_legacy_fallback(self):
        configured = "gradle-app/locks/runtime.lockfile"
        default = "gradle-app/gradle.lockfile"
        classpath = "gradle-app/buildscript-gradle.lockfile"
        legacy = "gradle-app/gradle/dependency-locks/compileClasspath.lockfile"
        kotlin = "kotlin-app/locks/runtime.lockfile"
        before = {"gradle-app/build.gradle": "// lockFile = file('wrong.lockfile')\n"
                  "dependencyLocking {\n  lockAllConfigurations()\n  lockFile = file('locks/runtime.lockfile')\n}\n",
                  configured: "org.demo:leaf:1.0=runtimeClasspath\nempty=compileClasspath\n",
                  default: "org.demo:inactive:1.0=runtimeClasspath\nempty=compileClasspath\n",
                  classpath: "org.demo:plugin:1.0=classpath\n",
                  legacy: "org.demo:fallback:1.0\n",
                  "kotlin-app/build.gradle.kts": (
                      'dependencyLocking { lockAllConfigurations(); lockFile.set(project.file("locks/runtime.lockfile")) }'
                  ),
                  kotlin: "org.demo:kotlin:1.0=runtimeClasspath\n"}
        after = {configured: "org.demo:leaf:2.0=runtimeClasspath\nempty=\n",
                 default: "org.demo:inactive:2.0=runtimeClasspath\nempty=compileClasspath\n",
                 classpath: "org.demo:plugin:2.0=classpath\n",
                 kotlin: "org.demo:kotlin:2.0=runtimeClasspath\n"}
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([
            ("package", configured, [configured], "org.demo:leaf"),
            ("package", classpath, [classpath], "org.demo:plugin"),
            ("file", legacy, [configured], None),
            ("package", kotlin, [kotlin], "org.demo:kotlin"),
        ], [(row["kind"], row["target"], row["paths"], row.get("package")) for row in rows])
        versions = [(row["before"]["version"], row["after"]["version"]) for row in rows if row["kind"] == "package"]
        self.assertEqual([("1.0", "2.0")] * 3, versions)

    def test_gradle_qualified_lockfile_setter_binds_a_custom_extension(self):
        data = "org.demo:leaf:1.0.0=runtimeClasspath\nempty=\n"
        paths = ["simple/resolved-deps.lock", "conditional/resolved-deps.lock"]
        build = "plugins { java }\ndependencyLocking { lockAllConfigurations() }\n"
        setter = 'dependencyLocking.lockFile.set(file("resolved-deps.lock"))'
        _, manifest = self.captured(self.branch(
            {"simple/build.gradle.kts": build + setter,
             "conditional/build.gradle.kts": build + "if (flag) {\n" + setter + "\n}",
             **dict.fromkeys(paths, data)},
            dict.fromkeys(paths, data.replace("1.0.0", "2.0.0"))))
        precise = next(row for row in manifest["dependency_candidates"] if paths[0] in row["paths"])
        self.assertEqual(("package", paths[0], "1.0.0", "2.0.0"),
                         (precise["kind"], precise["target"], precise["before"]["version"], precise["after"]["version"]))
        uncertain = next(row for row in manifest["dependency_candidates"] if paths[1] in row["paths"])
        self.assertEqual(("file", "conditional/gradle.lockfile"), (uncertain["kind"], uncertain["target"]))

    def test_gradle_root_lock_follows_reassigned_project_directory(self):
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        build = 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
        declarations = {
            "kotlin/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("app")\n',
            "groovy/settings.gradle": "rootProject.projectDir = file('app')\n",
        }
        locks = [f"{target}/app/catalog/pins.txt" for target in ("kotlin", "groovy")]
        inactive = "kotlin/catalog/pins.txt"
        _, manifest = self.captured(self.branch(
            {**declarations, "kotlin/app/build.gradle.kts": build,
             "groovy/app/build.gradle": "dependencyLocking { lockFile = rootProject.file('catalog/pins.txt') }",
             **dict.fromkeys((*locks, inactive), data)},
            dict.fromkeys((*locks, inactive), data.replace("1.0.0", "2.0.0"))))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([("package", path, [path]) for path in locks],
                              [(row["kind"], row["target"], row["paths"]) for row in rows])
        for row in rows:
            self.assertEqual(("org.demo:leaf", "1.0.0", "2.0.0"),
                             (row["package"], row["before"]["version"], row["after"]["version"]))

    def test_gradle_nested_project_uses_relocated_root_lock(self):
        settings = "build/settings.gradle.kts"
        selected = "app/catalog/pins.txt"
        incorrect = "app/worker/catalog/pins.txt"
        independent = "app/local/catalog/pins.txt"
        build = 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        before = {
            settings: 'rootProject.projectDir = settingsDir.resolve("../app")\ninclude("worker")\n',
            "app/worker/build.gradle.kts": build,
            "app/local/settings.gradle.kts": 'rootProject.name = "independent"\n',
            "app/local/build.gradle.kts": build,
            **dict.fromkeys((selected, incorrect, independent), data),
        }
        _, manifest = self.captured(self.branch(before, dict.fromkeys((selected, incorrect, independent),
                                                                      data.replace("1.0.0", "2.0.0"))))
        self.assertCountEqual(
            [("gradle", "file", "app/worker/gradle.lockfile", [selected]),
             ("gradle", "package", independent, [independent])],
            [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_gradle_shared_build_keeps_all_fixed_settings_entries(self):
        build = 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        ordinary = "ordinary/catalog/pins.txt"
        relocated = "included/app/catalog/pins.txt"
        before = {
            "ordinary/settings.gradle.kts": 'include("app", "tools")\n',
            "ordinary/launcher/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("../app")\n',
            "ordinary/app/build.gradle.kts": build,
            "included/build/settings.gradle": "rootProject.projectDir = file('../app')\ninclude ':worker:leaf'\n",
            "included/app/worker/settings.gradle.kts": 'rootProject.name = "standalone"\n',
            "included/app/worker/build.gradle.kts": build,
            **dict.fromkeys((ordinary, relocated, "ordinary/app/catalog/pins.txt",
                             "included/app/worker/catalog/pins.txt"), data),
        }
        _, manifest = self.captured(self.branch(before, dict.fromkeys((ordinary, relocated),
                                                                      data.replace("1.0.0", "2.0.0"))))
        self.assertCountEqual(
            [("gradle", "file", "ordinary/app/gradle.lockfile", [ordinary]),
             ("gradle", "file", "included/app/worker/gradle.lockfile", [relocated])],
            [(row["ecosystem"], row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_gradle_shared_build_accepts_complete_literal_include_lists(self):
        examples = {
            "plain": ("include(['app'])", True),
            "qualified": ("settings.include(['app'])", True),
            "nested": ("include([\n    ':app:leaf', // module path\n    'tools',\n])", True),
            "varargs": ("include('app')", True),
            "mixed": ("include(['app', dynamicModule])", False),
            "interpolated": ('include(["app$variant", "app"])', False),
            "extended": ("include(['app'] + dynamicModules)", False),
            "incomplete": ("include(['app',", False),
        }
        before, after, expected = {}, {}, []
        for root, (include, associated) in examples.items():
            lock = f"{root}/catalog/pins.txt"
            before.update({
                f"{root}/settings.gradle": include + "\n",
                f"{root}/launcher/settings.gradle": "rootProject.projectDir = file('../app')\n",
                f"{root}/app/build.gradle": "dependencyLocking { lockFile = rootProject.file('catalog/pins.txt') }\n",
                lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
            })
            after[lock] = "org.demo:leaf:2.0.0=runtimeClasspath\n"
            if associated:
                expected.append(("file", f"{root}/app/gradle.lockfile", [lock]))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [(row["kind"], row["target"], row["paths"])
                                         for row in manifest["dependency_candidates"]])

    def test_gradle_unbound_root_matches_only_the_lock_under_the_module_root(self):
        lock = "app/catalog/pins.txt"
        unrelated = "other/catalog/pins.txt"
        standalone = "independent/gradle.lockfile"
        for case, root in (("provider", GRADLE_PROPERTY_ROOT),
                           ("literal", 'rootProject.projectDir = settingsDir.resolve("app")\n')):
            with self.subTest(root=case):
                before = {
                    **relocated_gradle_worker(root),
                    "other/worker-extra/settings.gradle.kts": 'rootProject.name = "lookalike"\n',
                    "other/worker-extra/build.gradle.kts": (
                        'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
                    ),
                    "independent/settings.gradle.kts": 'rootProject.name = "independent"\n',
                    "independent/build.gradle.kts": "dependencyLocking { lockAllConfigurations() }",
                    **dict.fromkeys((lock, unrelated, standalone), "org.demo:leaf:1.0.0=runtimeClasspath\n"),
                }
                after = dict.fromkeys((lock, unrelated, standalone), "org.demo:leaf:2.0.0=runtimeClasspath\n")
                _, manifest = self.captured(self.branch(before, after, name=case))
                self.assertCountEqual(
                    [("file", "app/worker/gradle.lockfile", [lock]), ("package", standalone, [standalone])],
                    [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
                )

    def test_gradle_shared_build_keeps_literal_members_in_mixed_varargs(self):
        settings = {
            "kotlin": ('settings.gradle.kts', 'val moduleName = "other"\ninclude("app", moduleName)\n'),
            "groovy": ('settings.gradle', "def moduleName = 'other'\ninclude 'app', moduleName\n"),
        }
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        before, after, expected = {}, {}, []
        for case, (script, source) in settings.items():
            path = f"{case}/catalog/pins.txt"
            before.update({
                f"{case}/{script}": source,
                f"{case}/launcher/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("../app")',
                f"{case}/app/build.gradle.kts": 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }',
                path: data,
            })
            after[path] = data.replace("1.0.0", "2.0.0")
            expected.append(("file", f"{case}/app/gradle.lockfile", [path]))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [(row["kind"], row["target"], row["paths"])
                                         for row in manifest["dependency_candidates"]])

    def test_gradle_unbound_root_respects_include_order_and_direct_lock_paths(self):
        lock = "app/catalog/pins.txt"
        computed = "app/catalog/computed.txt"
        before = {
            "settings.gradle": ("include ':existing:earlier', 'earlyOnly'\n"
                                "rootProject.projectDir = file(providers.gradleProperty('appDir').get())\n"
                                "include([':existing:later', ':fresh:leaf', 'computed'])\n"),
            lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
            computed: "org.demo:leaf:1.0.0=runtimeClasspath\n",
        }
        for module in ("existing/later", "earlyOnly", "fresh", "fresh/leaf", "computed"):
            directory = f"app/{module}"
            before[f"{directory}/settings.gradle"] = "rootProject.name = 'standalone'\n"
            expression = ("rootProject.file('catalog/computed.txt').parentFile" if module == "computed"
                          else "rootProject.file('catalog/pins.txt')")
            before[f"{directory}/build.gradle"] = f"dependencyLocking {{ lockFile = {expression} }}\n"
        _, manifest = self.captured(self.branch(
            before, dict.fromkeys((lock, computed), "org.demo:leaf:2.0.0=runtimeClasspath\n")))
        self.assertCountEqual(
            [("file", f"app/{module}/gradle.lockfile", [lock]) for module in ("fresh", "fresh/leaf")],
            [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_gradle_unbound_root_keeps_same_named_root_with_an_empty_include(self):
        lock = "app/worker/catalog/pins.txt"
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        assignments = {
            "provider": GRADLE_PROPERTY_ROOT,
            "literal-tail": GRADLE_PROPERTY_ROOT.rstrip() + '.resolve("worker")\n',
            "setter-tail": ('rootProject.setProjectDir(settingsDir.resolve(providers.gradleProperty("base").get())'
                            '.resolve("app/worker"))\n'),
        }
        for case, assignment in assignments.items():
            with self.subTest(assignment=case):
                before = {
                    "settings.gradle.kts": assignment + 'include("worker", "examples")\n',
                    "app/worker/build.gradle.kts": (
                        'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
                    ),
                    "app/worker/worker/build.gradle.kts": 'plugins { java }',
                    lock: data,
                }
                _, manifest = self.captured(self.branch(before, {lock: data.replace("1.0.0", "2.0.0")}, name=case))
                self.assertEqual([("file", "app/worker/gradle.lockfile", [lock])],
                                 [(row["kind"], row["target"], row["paths"])
                                  for row in manifest["dependency_candidates"]])

    def test_gradle_unbound_root_tail_excludes_a_module_under_another_root(self):
        selected = "app/catalog/pins.txt"
        unrelated = "other/catalog/pins.txt"
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        root = GRADLE_PROPERTY_ROOT.rstrip() + '.resolve("app")\n'
        before = {**relocated_gradle_worker(root), selected: data, unrelated: data}
        before["other/worker/build.gradle.kts"] = before["app/worker/build.gradle.kts"]
        before["other/catalog/settings.gradle.kts"] = 'rootProject.name = "standalone"'
        before["other/catalog/build.gradle.kts"] = 'dependencyLocking { lockFile.set(file("pins.txt")) }'
        _, manifest = self.captured(self.branch(before, dict.fromkeys((selected, unrelated),
                                                                      data.replace("1.0.0", "2.0.0"))))
        self.assertCountEqual([
            ("file", "app/worker/gradle.lockfile", [selected], None, None),
            ("package", unrelated, [unrelated], "1.0.0", "2.0.0"),
        ], [(row["kind"], row["target"], row["paths"], (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]])

    def test_gradle_unbound_root_scopes_the_nearest_settings_to_the_module_root(self):
        lock = "app/catalog/pins.txt"
        unrelated = "other/catalog/pins.txt"
        local = "app/worker/catalog/pins.txt"
        before = relocated_gradle_worker(
            'rootProject.projectDir = settingsDir.resolve(providers.gradleProperty("workspace").get()).resolve("app")\n'
        )
        del before["app/worker/settings.gradle.kts"]
        before[".gitlab-ci.yml"] = before[".gitlab-ci.yml"].replace("-PappDir=app", "-Pworkspace=.")
        before["app/worker/catalog/settings.gradle.kts"] = 'rootProject.name = "independent"\n'
        before["app/worker/catalog/build.gradle.kts"] = 'dependencyLocking { lockFile.set(file("pins.txt")) }\n'
        before.update(dict.fromkeys((lock, unrelated, local), "org.demo:leaf:1.0.0=runtimeClasspath\n"))
        module = ("file", "app/worker/gradle.lockfile", [lock])
        independent = ("package", local, [local])
        for case, paths, expected in (("all", (lock, unrelated, local), [module, independent]),
                                       ("unrelated-only", (unrelated,), []),
                                       ("independent-only", (local,), [independent])):
            with self.subTest(change=case):
                after = dict.fromkeys(paths, "org.demo:leaf:2.0.0=runtimeClasspath\n")
                _, manifest = self.captured(self.branch(before, after, name=case))
                self.assertCountEqual(expected, [(row["kind"], row["target"], row["paths"])
                                                 for row in manifest["dependency_candidates"]])

    def test_gradle_fixed_early_module_keeps_its_later_dynamic_root_lock(self):
        selected = "moved/catalog/pins.txt"
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        before = {
            "settings.gradle.kts": ('include("early")\n' + GRADLE_PROPERTY_ROOT.rstrip()
                                    + '.resolve("moved")\ninclude("late")\n'),
            "early/build.gradle.kts": 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }',
            "moved/late/build.gradle.kts": 'plugins { java }',
            selected: data,
            "other/catalog/pins.txt": data,
        }
        after = {path: data.replace("1.0.0", "2.0.0") for path in (selected, "other/catalog/pins.txt")}
        _, manifest = self.captured(self.branch(before, after))
        self.assertEqual([("file", "early/gradle.lockfile", [selected])],
                         [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_gradle_early_module_reads_other_snapshot_only_for_a_scoped_lock(self):
        settings = "settings.gradle.kts"
        script = "early/build.gradle.kts"
        lock = "moved/catalog/pins.txt"
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        fixed = 'include("early")\n'
        root = GRADLE_PROPERTY_ROOT.rstrip() + '.resolve("moved")\n'
        dynamic = fixed + root + 'include("late")\n'
        files = {
            script: 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }',
            "moved/late/build.gradle.kts": "plugins { java }",
        }
        cases = {
            "add": ({settings: dynamic}, {settings: fixed, lock: data}, [lock]),
            "delete": ({settings: fixed, lock: data}, {settings: dynamic, lock: None}, [lock]),
            "wrong-root": ({settings: dynamic}, {settings: fixed, "different/catalog/pins.txt": data}, []),
            "unknown-tail": ({settings: fixed + GRADLE_PROPERTY_ROOT},
                             {settings: fixed, "unrelated/catalog/pins.txt": data}, []),
            "no-fixed-member": ({settings: root},
                                {settings: fixed, "unrelated/moved/catalog/pins.txt": data}, []),
            "present-unrecognized": ({settings: dynamic, lock: "unrecognized\n"},
                                     {settings: fixed, lock: data}, []),
        }
        for name, (before, after, matched) in cases.items():
            with self.subTest(case=name):
                repo = self.branch({**files, **before}, after, name=name)
                _, manifest = self.captured(repo)
                row, = manifest["dependency_candidates"]
                paths = sorted([settings, *matched])
                self.assertEqual(("file", "early/gradle.lockfile", paths),
                                 (row["kind"], row["target"], row["paths"]))
                self.assertCountEqual(paths, [change["path"] for change in row["related_changes"]])

    def test_gradle_unbound_include_list_deduplicates_both_standard_lock_names(self):
        main_lock = "app/catalog/gradle.lockfile"
        script_lock = "app/catalog/buildscript-gradle.lockfile"
        same_script = "app/driver/buildscript-gradle.lockfile"
        independent_main = "app/independent/gradle.lockfile"
        independent_script = "app/independent/buildscript-gradle.lockfile"
        runtime = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        classpath = "org.demo:build-tool:1.0.0=classpath\n"
        before = {
            "settings.gradle": ("rootProject.projectDir = file(providers.gradleProperty('appDir').get())\n"
                                "settings.include(['worker', 'jobs', 'driver', 'processor', 'tool'])\n"),
            "app/catalog/build.gradle": (
                "buildscript { configurations.classpath.resolutionStrategy.deactivateDependencyLocking() }\n"
                "dependencyLocking { unlockAllConfigurations(); lockFile = project.file('gradle.lockfile') }\n"
            ),
            "app/independent/build.gradle": (
                "buildscript { configurations.classpath { resolutionStrategy.activateDependencyLocking() } }\n"
                "dependencyLocking { lockAllConfigurations() }\n"
            ),
            **dict.fromkeys((main_lock, same_script, independent_main), runtime),
            **dict.fromkeys((script_lock, independent_script), runtime + classpath),
        }
        assignments = (("worker", main_lock), ("jobs", script_lock), ("driver", same_script),
                       ("processor", independent_script), ("tool", independent_main))
        for module, lock in assignments:
            directory = f"app/{module}"
            before[f"{directory}/settings.gradle"] = f"rootProject.name = '{module}'\n"
            before[f"{directory}/build.gradle"] = (
                f"dependencyLocking {{ lockFile = rootProject.file('{lock.removeprefix('app/')}') }}\n"
            )
        after = {path: before[path].replace("1.0.0", "2.0.0") for _, path in assignments}
        _, manifest = self.captured(self.branch(before, after))
        expected = [("file", f"app/{module}/gradle.lockfile", [path], None) for module, path in assignments]
        expected += [("package", independent_main, [independent_main], "org.demo:leaf"),
                     ("package", independent_script, [independent_script], "org.demo:build-tool")]
        self.assertCountEqual(
            expected, [(row["kind"], row["target"], row["paths"], row.get("package"))
                       for row in manifest["dependency_candidates"]],
        )

    def test_gradle_shared_standard_locks_compare_only_confirmed_configurations(self):
        main_lock = "gradle.lockfile"
        script_lock = "buildscript-gradle.lockfile"
        activate = "buildscript { configurations.classpath { resolutionStrategy.activateDependencyLocking() } }\n"
        unrelated = 'if (false) { println("diagnostics") }\n'
        runtime = "configurations { runtimeClasspath { resolutionStrategy.activateDependencyLocking() } }\n"
        examples = {
            "unrelated-control": (script_lock, activate, activate + unrelated, "org.demo:build-tool"),
            "qualified-provider": (
                script_lock,
                "buildscript { configurations.classpath.get().resolutionStrategy.activateDependencyLocking() }\n",
                None, "org.demo:build-tool",
            ),
            "literal-lookup": (
                script_lock,
                'buildscript { configurations.getByName("classpath").resolutionStrategy.activateDependencyLocking() }\n',
                None, "org.demo:build-tool",
            ),
            "explicit-disabled": (
                script_lock,
                "buildscript { configurations.classpath { resolutionStrategy.activateDependencyLocking() }\n"
                'configurations.getByName("classpath").resolutionStrategy.deactivateDependencyLocking() }\n',
                None, None,
            ),
            "alternate-script-lock": (
                script_lock,
                "buildscript { configurations.classpath { resolutionStrategy.activateDependencyLocking() }\n"
                'dependencyLocking.lockFile.set(file("other/pins.txt")) }\n',
                None, None,
            ),
            "scoped-runtime": (main_lock, runtime, runtime + unrelated, "org.demo:leaf"),
            "conditionally-disabled": (
                script_lock, activate,
                "buildscript { configurations.classpath { resolutionStrategy.activateDependencyLocking() }\n"
                'if (providers.gradleProperty("skipLock").isPresent) {\n'
                'configurations.getByName("classpath").resolutionStrategy.deactivateDependencyLocking() } }\n',
                None,
            ),
        }
        lock_contents = ("org.demo:build-tool:1.0.0=classpath\n"
                         "org.demo:leaf:1.0.0=runtimeClasspath\n"
                         "org.demo:test-only:1.0.0=testRuntimeClasspath\n")
        before, after, expected = {}, {}, {}
        modules = []
        for index, (case, (basename, script, changed_script, package)) in enumerate(examples.items()):
            module = f"worker{index}"
            modules.append(module)
            lock = f"app/{case}/{basename}"
            build = f"app/{case}/build.gradle.kts"
            before.update({
                build: script,
                f"app/{case}/settings.gradle.kts": f'rootProject.name = "{case}"\n',
                f"app/{case}/other/pins.txt": "org.demo:other:1.0.0=classpath\n",
                f"app/{module}/settings.gradle.kts": f'rootProject.name = "{module}"\n',
                f"app/{module}/build.gradle.kts": (
                    f'dependencyLocking {{ lockFile.set(rootProject.file("{case}/{basename}")) }}\n'
                ),
                lock: lock_contents,
            })
            after[lock] = lock_contents.replace("1.0.0", "2.0.0")
            if changed_script is not None:
                after[build] = changed_script
            expected[lock] = [("file", f"app/{module}/gradle.lockfile", None, None, None)]
            if package:
                expected[lock].append(("package", lock, package, "1.0.0", "2.0.0"))
        arguments = ", ".join(f'"{module}"' for module in modules)
        before["settings.gradle.kts"] = GRADLE_PROPERTY_ROOT + f"include({arguments})\n"
        _, manifest = self.captured(self.branch(before, after))
        for lock, rows in expected.items():
            with self.subTest(path=lock):
                self.assertCountEqual(rows, [
                    (row["kind"], row["target"], row.get("package"),
                     (row.get("before") or {}).get("version"), (row.get("after") or {}).get("version"))
                    for row in manifest["dependency_candidates"] if lock in row["paths"]
                ])

    def test_gradle_shared_standard_lock_uses_effective_settings_entries(self):
        relocate = 'rootProject.projectDir = settingsDir.resolve("moved")\n'
        include = 'include("catalog")\n'
        activity = 'dependencyLocking { lockAllConfigurations() }'
        examples = {
            "stale-script": ("", activity, False, False),
            "stale-explicit": ("", activity + '\ndependencyLocking.lockFile.set(file("gradle.lockfile"))', False, False),
            "stale-legacy": ("", '', True, False),
            "fixed-include": (include, activity, False, True),
            "created-before-relocation": (include + relocate + include, activity, False, True),
            "created-after-relocation": (relocate + include, activity, False, False),
            "created-before-dynamic-root": (include + GRADLE_PROPERTY_ROOT + 'include("new-module")\n',
                                            activity, False, True),
        }
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        before, after, expected = {}, {}, []
        for case, (settings, script, legacy, active) in examples.items():
            lock = f"{case}/catalog/gradle.lockfile"
            before.update({
                f"{case}/settings.gradle.kts": settings,
                f"{case}/worker/build.gradle.kts": (
                    'if (enabled) { dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) } }'
                ),
                f"{case}/catalog/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("real")',
                f"{case}/catalog/build.gradle.kts": script,
                f"{case}/catalog/real/build.gradle.kts": 'dependencyLocking { unlockAllConfigurations() }',
                f"{case}/moved/catalog/build.gradle.kts": 'dependencyLocking { unlockAllConfigurations() }',
                lock: data,
            })
            if legacy:
                before[f"{case}/catalog/gradle/dependency-locks/runtimeClasspath.lockfile"] = 'org.demo:leaf:1.0.0\n'
            after[lock] = data.replace("1.0.0", "2.0.0")
            expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None))
            if active:
                expected.append(("package", lock, [lock], "1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]
        ])

    def test_gradle_shared_lock_uses_explicit_selection_only_from_an_effective_entry(self):
        before, after, expected = {}, {}, []
        for case in ("relocated", "active"):
            lock = f"{case}/catalog/gradle.lockfile"
            before.update({
                f"{case}/worker/build.gradle.kts": (
                    'if (enabled) { dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) } }'
                ),
                f"{case}/alias/settings.gradle.kts": ('rootProject.projectDir = settingsDir.resolve("real")'
                                                      if case == "relocated" else 'rootProject.name = "active"'),
                f"{case}/alias/build.gradle.kts": (
                    'dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")); lockAllConfigurations() }'
                ),
                f"{case}/alias/real/build.gradle.kts": 'dependencyLocking { unlockAllConfigurations() }',
                lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
            })
            after[lock] = before[lock].replace("1.0.0", "2.0.0")
            expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None))
            if case == "active":
                expected.append(("package", lock, [lock], "1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]
        ])

    def test_gradle_shared_explicit_lock_filters_configurations_and_deduplicates(self):
        choose = 'dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) }'
        enable_all = 'dependencyLocking { lockAllConfigurations() }'
        enable_runtime = 'configurations { named("runtimeClasspath") { resolutionStrategy.activateDependencyLocking() } }'
        disable_test = 'configurations { named("testRuntimeClasspath") { resolutionStrategy.deactivateDependencyLocking() } }'
        disable_all = 'dependencyLocking { unlockAllConfigurations() }'
        examples = {
            "disabled": (disable_all, None, (), ()),
            "scoped": (enable_runtime, None, (), ("runtimeClasspath",)),
            "later-disabled": (enable_all, enable_all + "\n" + disable_test, (), ("runtimeClasspath",)),
            "both-consumers": (enable_all, None, (enable_all, None), ("runtimeClasspath", "testRuntimeClasspath")),
            "consumer-switch": (enable_all, disable_all, (disable_all, enable_all), ()),
            "two-scripts": (enable_runtime, None, (), ("runtimeClasspath",)),
        }
        before, after, expected = {}, {}, []
        for case, (activity, new_activity, catalog, groups) in examples.items():
            lock = f"{case}/catalog/gradle.lockfile"
            alias = f"{case}/alias/build.gradle.kts"
            before.update({
                alias: choose + "\n" + activity,
                f"{case}/worker/build.gradle.kts": f"if (enabled) {{ {choose} }}",
                lock: "org.demo:live:1.0.0=runtimeClasspath\norg.demo:test:1.0.0=testRuntimeClasspath\n",
            })
            after[lock] = before[lock].replace("1.0.0", "2.0.0")
            if new_activity is not None:
                after[alias] = choose + "\n" + new_activity
            if catalog:
                catalog_script = f"{case}/catalog/build.gradle.kts"
                before[catalog_script] = catalog[0]
                if catalog[1] is not None:
                    after[catalog_script] = catalog[1]
            if case == "two-scripts":
                before[f"{case}/alias/build.gradle"] = choose + "\n" + enable_all
            for group in groups:
                package = "org.demo:live" if group == "runtimeClasspath" else "org.demo:test"
                expected.append((lock, [lock], package, group, "1.0.0", "2.0.0"))

        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual(expected, [
            (row["target"], row["paths"], row["package"], row["group"], row["before"]["version"], row["after"]["version"])
            for row in rows if row["kind"] == "package"
        ])
        expected_files = [(f"{case}/worker/gradle.lockfile", [f"{case}/catalog/gradle.lockfile"]) for case in examples]
        expected_files.append(("two-scripts/alias/gradle.lockfile", ["two-scripts/catalog/gradle.lockfile"]))
        expected_files.extend((path, [path]) for path in (
            "consumer-switch/alias/build.gradle.kts",
            "consumer-switch/catalog/build.gradle.kts",
            "later-disabled/alias/build.gradle.kts",
        ))
        self.assertCountEqual(expected_files, [(row["target"], row["paths"]) for row in rows if row["kind"] == "file"])

    def test_gradle_project_uses_its_own_configuration_scope_for_a_shared_buildscript_filename(self):
        lock = "catalog/buildscript-gradle.lockfile"
        choose = 'dependencyLocking { lockFile.set(file("../catalog/buildscript-gradle.lockfile")) }'
        before = {
            "alias/build.gradle.kts": choose + '\nconfigurations.named("runtimeClasspath") { '
                                     'resolutionStrategy.activateDependencyLocking() }',
            "catalog/build.gradle.kts": 'buildscript { configurations.classpath.resolutionStrategy.activateDependencyLocking() }',
            "worker/build.gradle.kts": f"if (enabled) {{ {choose} }}",
            lock: "org.demo:runtime:1.0.0=runtimeClasspath\norg.demo:script:1.0.0=classpath\n",
        }
        _, manifest = self.captured(self.branch(before, {lock: before[lock].replace("1.0.0", "2.0.0")}))
        self.assertCountEqual([
            ("file", "worker/gradle.lockfile", [lock], None, None),
            ("package", lock, [lock], "runtimeClasspath", "2.0.0"),
            ("package", lock, [lock], "classpath", "2.0.0"),
        ], [(row["kind"], row["target"], row["paths"], row.get("group"), (row.get("after") or {}).get("version"))
             for row in manifest["dependency_candidates"]])

    def test_gradle_sole_explicit_consumer_can_use_a_standard_lock_filename(self):
        lock = "catalog/gradle.lockfile"
        before = {
            "owner/build.gradle.kts": 'dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) }',
            lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
        }
        _, manifest = self.captured(self.branch(before, {lock: before[lock].replace("1.0.0", "2.0.0")}))
        self.assertEqual([("package", lock, [lock], "1.0.0", "2.0.0")], [
            (row["kind"], row["target"], row["paths"], row["before"]["version"], row["after"]["version"])
            for row in manifest["dependency_candidates"]
        ])

    def test_gradle_shared_lock_reports_legacy_migration_only_for_an_effective_entry(self):
        before, after, expected = {}, {}, []
        for case in ("relocated", "included"):
            lock = f"{case}/catalog/gradle.lockfile"
            legacy = f"{case}/catalog/gradle/dependency-locks/runtimeClasspath.lockfile"
            before.update({
                f"{case}/settings.gradle.kts": 'include("catalog")' if case == "included" else 'rootProject.name = "outer"',
                f"{case}/catalog/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve("real")',
                f"{case}/catalog/build.gradle.kts": 'dependencyLocking { lockAllConfigurations() }',
                f"{case}/catalog/real/build.gradle.kts": 'dependencyLocking { unlockAllConfigurations() }',
                f"{case}/worker/build.gradle.kts": (
                    'if (enabled) { dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) } }'
                ),
                lock: "empty=\n",
                legacy: "org.demo:leaf:1.0.0\n",
            })
            after[lock] = "org.demo:leaf:2.0.0=runtimeClasspath\n"
            expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None))
            if case == "included":
                expected.extend([("file", legacy, [lock], None, None), ("package", lock, [lock], None, "2.0.0")])
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]
        ])

    def test_gradle_shared_lock_accepts_literal_named_configuration_in_its_container(self):
        activate = 'resolutionStrategy.activateDependencyLocking()'
        examples = {
            "named": (f'configurations {{ named("runtimeClasspath") {{ {activate} }} }}', True),
            "direct": (f'configurations.getByName("runtimeClasspath").{activate}', True),
            "dynamic": (f'configurations {{ named(configurationName) {{ {activate} }} }}', False),
            "other-container": (f'tasks {{ named("runtimeClasspath") {{ {activate} }} }}', False),
            "conditional": (f'configurations {{ if (enabled) named("runtimeClasspath") {{ {activate} }} }}', False),
            "disabled": (f'configurations {{ named("runtimeClasspath") {{ {activate}; '
                         'resolutionStrategy.deactivateDependencyLocking() } }', False),
            "dynamic-disable": (f'configurations {{ named("runtimeClasspath") {{ {activate} }}\n'
                                'named(providers.gradleProperty("disabledConfiguration").get()) { '
                                'resolutionStrategy.deactivateDependencyLocking() } }', False),
            "qualified-dynamic-disable": (
                f'configurations {{ named("runtimeClasspath") {{ {activate} }} }}\n'
                'configurations.named(providers.gradleProperty("disabledConfiguration").get()) { '
                'resolutionStrategy.deactivateDependencyLocking() }', False),
            "provider-dynamic-disable": (
                f'configurations {{ named("runtimeClasspath") {{ {activate} }} }}\n'
                'configurations.named(providers.gradleProperty("disabledConfiguration").get()).get().'
                'resolutionStrategy.deactivateDependencyLocking()', False),
        }
        before, after, expected = {}, {}, []
        for case, (script, enabled) in examples.items():
            lock = f"{case}/catalog/gradle.lockfile"
            before.update({
                f"{case}/catalog/settings.gradle.kts": f'rootProject.name = "{case}"',
                f"{case}/catalog/build.gradle.kts": script,
                f"{case}/worker/build.gradle.kts": (
                    'if (enabled) { dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) } }'
                ),
                lock: "org.demo:leaf:1.0.0=runtimeClasspath\norg.demo:test-only:1.0.0=testRuntimeClasspath\n",
            })
            after[lock] = before[lock].replace("1.0.0", "2.0.0")
            expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None, None))
            if enabled:
                expected.append(("package", lock, [lock], "org.demo:leaf", "1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], row.get("package"), (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]
        ])

    def test_gradle_named_lock_operations_belong_to_their_project_receiver(self):
        name = 'providers.gradleProperty("config").orElse("runtimeClasspath").get()'
        lookup = f"named({name})"
        disable = "resolutionStrategy.deactivateDependencyLocking()"
        cases = {
            "foreign-chain": ("catalog", f'project(":library").configurations.{lookup}.get().{disable}', True),
            "same-chain": ("library", f'project(":library").configurations.{lookup}.get().{disable}', False),
            "foreign-named-block": ("catalog", f'project(":library").configurations.{lookup} {{ {disable} }}', True),
            "foreign-container": ("catalog", f'project(":library").configurations {{ {lookup} {{ {disable} }} }}', True),
            "foreign-project-block": ("catalog", f'project(":library") {{ configurations.{lookup}.get().{disable} }}',
                                      True),
            "same-project-block": ("library", f'project(":library") {{ configurations.{lookup}.get().{disable} }}',
                                   False),
            "same-local": ("catalog", f"configurations.{lookup}.get().{disable}", False),
            "unknown-project": ("catalog", 'project(providers.gradleProperty("target").get()).'
                                f"configurations.{lookup}.get().{disable}", False),
            "root-qualified-self": ("catalog", 'rootProject.project(":catalog").configurations.'
                                    f'named("runtimeClasspath").get().{disable}', False),
            "root-qualified-relative-self": ("catalog", 'rootProject.project("catalog").configurations.'
                                             f'named("runtimeClasspath").get().{disable}', False),
            "project-qualified-self": ("catalog", 'project.project(":catalog").configurations.'
                                       f'named("runtimeClasspath").get().{disable}', False),
            "root-qualified-foreign": ("catalog", 'rootProject.project(":library").configurations.'
                                       f'named("runtimeClasspath").get().{disable}', True),
            "unknown-root-qualified": ("catalog", 'rootProject.project(providers.gradleProperty("target").'
                                       'orElse(":catalog").get()).configurations.'
                                       f'named("runtimeClasspath").get().{disable}', False),
            "get-by-name-unknown": ("catalog", f"configurations.getByName({name}).{disable}", False),
            "get-by-name-other-group": ("catalog", f'configurations.getByName("compileClasspath").{disable}', True),
            "get-by-name-container": ("catalog", f"configurations {{ getByName({name}).{disable} }}", False),
            "get-by-name-foreign": ("catalog", f'project(":library").configurations.getByName({name}).{disable}', True),
            "get-by-name-block": ("catalog", f"configurations.getByName({name}) {{ {disable} }}", False),
            "unknown-index": ("catalog", f"configurations[{name}].{disable}", False),
            "fixed-index-other": ("catalog", f'configurations["compileClasspath"].{disable}', True),
        }
        enabled = "plugins { java }\ndependencyLocking { lockAllConfigurations() }\n"
        before, after, expected = {}, {}, []
        for case, (module, operation, exact) in cases.items():
            lock = f"{case}/{module}/gradle.lockfile"
            before.update({
                f"{case}/settings.gradle.kts": 'include("catalog", "library", "worker")',
                f"{case}/{module}/build.gradle.kts": enabled + operation,
                f"{case}/worker/build.gradle.kts": (
                    'if (providers.gradleProperty("usePins").isPresent) { '
                    f'dependencyLocking {{ lockFile.set(file("../{module}/gradle.lockfile")) }} }}'
                ),
                lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
            })
            if module != "library":
                before[f"{case}/library/build.gradle.kts"] = "plugins { java }\n"
            after[lock] = "org.demo:leaf:2.0.0=runtimeClasspath\n"
            expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None, None))
            if exact:
                expected.append(("package", lock, [lock], "runtimeClasspath", "1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], row.get("group"),
             (row.get("before") or {}).get("version"), (row.get("after") or {}).get("version"))
            for row in manifest["dependency_candidates"]
        ])

    def test_gradle_trailing_commas_preserve_lock_configuration_and_receiver(self):
        disable = "resolutionStrategy.deactivateDependencyLocking()"
        runtime = f'configurations.getByName("runtimeClasspath").{disable}'
        index = f'configurations["compileClasspath",].{disable}'
        foreign = 'evaluationDependsOn(":beta")\nrootProject.project'
        dynamic_name = 'providers.gradleProperty("configuration").orElse("runtimeClasspath").get()'
        dynamic_project = 'providers.gradleProperty("target").orElse(":alpha").get()'
        block = f"configurations {{\n    getByName({{argument}}) {{ {disable} }}\n}}\n"
        kotlin = {
            "other": (f'configurations.getByName("compileClasspath").{disable}', "package"),
            "other-comma": (f'configurations.getByName(\n    "compileClasspath", // one argument\n).{disable}', "package"),
            "self": (runtime, None),
            "self-comma": (f'configurations.getByName("runtimeClasspath",).{disable}', None),
            "block": (block.replace("{argument}", '"runtimeClasspath"'), None),
            "block-comma": (block.replace("{argument}", '"runtimeClasspath",'), None),
            "named": (f'configurations.named("compileClasspath").get().{disable}', "package"),
            "named-comma": (f'configurations.named("compileClasspath",).get().{disable}', "package"),
            "index": (f'configurations["compileClasspath"].{disable}', "package"),
            "index-comma": (index, "package"),
            "foreign": (f'{foreign}("beta").{runtime}', "package"),
            "foreign-comma": (f'{foreign}("beta",).{runtime}', "package"),
            "explicit-self": (f'project(":alpha").{runtime}', None),
            "explicit-self-comma": (f'project(":alpha",).{runtime}', None),
            "dynamic-name": (f"configurations.getByName({dynamic_name},).{disable}", "file"),
            "dynamic-project": (f"rootProject.project({dynamic_project},).{runtime}", "file"),
            "extra-argument": (
                f'configurations.getByName("compileClasspath", org.gradle.api.Action<Configuration> {{}}).{disable}',
                "file",
            ),
        }
        groovy = {
            "groovy-call-comma": (f'configurations.getByName("compileClasspath",).{disable}', "package"),
            "groovy-index-comma": (index, "file"),
        }
        plugins = 'plugins { id("java") }\n'
        choose = 'dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile"))'
        before, after, expected = {}, {}, []
        for case, (operation, kind) in (kotlin | groovy).items():
            name = "build.gradle" if case in groovy else "build.gradle.kts"
            lock = f"{case}/catalog/gradle.lockfile"
            before.update({
                f"{case}/settings.gradle.kts": 'include("alpha", "beta")\n',
                f"{case}/alpha/{name}": f"{plugins}{choose}\n    lockAllConfigurations()\n}}\n{operation}\n",
                f"{case}/beta/{name}": f"{plugins}{choose}\n    unlockAllConfigurations()\n}}\n",
                lock: "org.demo:leaf:1.0.0=runtimeClasspath\n",
            })
            after[lock] = "org.demo:leaf:2.0.0=runtimeClasspath\n"
            if kind == "package":
                expected.append(("gradle", kind, lock, [lock], "org.demo:leaf", "runtimeClasspath", "1.0.0", "2.0.0"))
            elif kind == "file":
                expected.append(("gradle", kind, lock, [lock], None, None, None, None))

        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual(expected, [
            (row["ecosystem"], row["kind"], row["target"], row["paths"], row.get("package"), row.get("group"),
             (row.get("before") or {}).get("version"), (row.get("after") or {}).get("version"))
            for row in rows
        ])
        for row in rows:
            with self.subTest(target=row["target"]):
                self.assertEqual(["base", "merge-preview"], row["sources"])
                self.assertEqual([(manifest["selected_repo"], "head", row["target"])], [
                    (change["repo"], change["source"], change["path"]) for change in row["related_changes"]
                ])

    def test_gradle_directly_shared_lock_keeps_only_unconfirmed_changed_configurations(self):
        choose = 'dependencyLocking { lockFile.set(file("../catalog/gradle.lockfile")) }'
        activate = "resolutionStrategy.activateDependencyLocking()"
        deactivate = "resolutionStrategy.deactivateDependencyLocking()"
        condition = 'if (providers.gradleProperty("useLockedVersions").isPresent)'
        conditional = f"{condition} {{ {activate} }}"

        def configure(group, *actions):
            return f'configurations {{ named("{group}") {{\n' + "\n".join(actions) + "\n} }\n"

        runtime = "runtimeClasspath"
        tests = "testRuntimeClasspath"
        runtime_on = configure(runtime, activate)
        runtime_maybe = configure(runtime, conditional)
        mixed = runtime_on + configure(tests, conditional)
        selected_project = ('val selectedProject = project(providers.gradleProperty("target").orElse(path).get())\n'
                            f'selectedProject.configurations.named("{runtime}").get().{deactivate}')
        self_off = runtime_on + f'rootProject.project(":first").configurations.named("{runtime}").get().{deactivate}'
        unknown_lookup = ('configurations.getByName(providers.gradleProperty("lockConfig")'
                          f'.orElse("{runtime}").get()).{deactivate}')
        cases = {
            "guarded": (f'configurations {{ {condition} named("{runtime}") {{ {activate} }} }}', True, (), True),
            "definite": (runtime_on, True, (runtime,), False),
            "disabled": (configure(runtime, deactivate), True, (), False),
            "enable-then-disable": (configure(runtime, conditional, deactivate), True, (), False),
            "disable-then-enable": (configure(runtime, deactivate, conditional), True, (), True),
            "unrelated": ('println("diagnostics")', True, (), False),
            "mixed": (mixed, True, (runtime,), True),
            "unchanged-conditional": (mixed, False, (runtime,), False),
            "already-covered": (runtime_maybe, True, (), True),
            "conditional-disable": (configure(runtime, activate, f"{condition} {{ {deactivate} }}"), True, (), True),
            "unknown-receiver": (runtime_on + selected_project, True, (), True),
            "qualified-self-off": (self_off, True, (), False),
            "unknown-lookup": (runtime_on + unknown_lookup, True, (), True),
        }
        before, after, expected = {}, {}, []
        for case, (activation, update_tests, exact, manual) in cases.items():
            lock = f"{case}/catalog/gradle.lockfile"
            before.update({
                f"{case}/settings.gradle.kts": 'include("first", "second")',
                f"{case}/first/build.gradle.kts": f"{choose}\n{activation}",
                f"{case}/second/build.gradle.kts": f"{choose}\n{activation}",
                f"{case}/build.yml": "script: gradle -PuseLockedVersions :first:build :second:build\n",
                lock: f"org.demo:live:1.0.0={runtime}\norg.demo:testing:1.0.0={tests}\n",
            })
            if case == "qualified-self-off":
                before[f"{case}/second/build.gradle.kts"] = f"{choose}\n{configure(runtime, deactivate)}"
            after[lock] = (f"org.demo:live:2.0.0={runtime}\n"
                           f"org.demo:testing:{'2.0.0' if update_tests else '1.0.0'}={tests}\n")
            if case == "already-covered":
                before[f"{case}/worker/build.gradle.kts"] = f"{condition} {{ {choose} }}"
            if manual:
                target = f"{case}/worker/gradle.lockfile" if case == "already-covered" else lock
                expected.append(("file", target, [lock], None, None, None))
            for group in exact:
                expected.append(("package", lock, [lock], group, "1.0.0", "2.0.0"))
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual(expected, [
            (row["kind"], row["target"], row["paths"], row.get("group"),
             (row.get("before") or {}).get("version"), (row.get("after") or {}).get("version"))
            for row in rows
        ])
        for row in rows:
            self.assertCountEqual(row["paths"], [change["path"] for change in row["related_changes"]])

    def test_gradle_shared_locks_require_common_activity_across_both_build_scripts(self):
        activate = "resolutionStrategy.activateDependencyLocking()"
        for basename, configuration, scope in (("gradle.lockfile", "runtimeClasspath", False),
                                                 ("buildscript-gradle.lockfile", "classpath", True)):
            named = f'configurations {{ named("{configuration}") {{ {activate} }} }}'
            direct = f'configurations.getByName("{configuration}").{activate}'
            disabled = direct.replace("activateDependencyLocking", "deactivateDependencyLocking")
            redirected = ('dependencyLocking { lockFile.set(file("different.lockfile")); lockAllConfigurations() }')
            examples = {
                "both-specific": (direct, named, True),
                "all-and-specific": ("dependencyLocking { lockAllConfigurations() }", named, True),
                "disabled": (direct, disabled, False),
                "redirected": (direct, redirected, False),
                "unproven": (direct, 'println("no fixed locking policy")', False),
            }
            with self.subTest(lock=basename):
                before, after, expected = {}, {}, []
                for case, (groovy, kotlin, active) in examples.items():
                    lock = f"{case}/catalog/{basename}"
                    before.update({
                        f"{case}/settings.gradle.kts": 'include("catalog")',
                        f"{case}/catalog/build.gradle": f"buildscript {{ {groovy} }}" if scope else groovy,
                        f"{case}/catalog/build.gradle.kts": f"buildscript {{ {kotlin} }}" if scope else kotlin,
                        f"{case}/worker/build.gradle.kts": (
                            'if (enabled) { dependencyLocking { '
                            f'lockFile.set(file("../catalog/{basename}"))' + ' } }'
                        ),
                        lock: f"org.demo:leaf:1.0.0={configuration}\norg.demo:unrelated:1.0.0=testRuntimeClasspath\n",
                    })
                    after[lock] = before[lock].replace("1.0.0", "2.0.0")
                    expected.append(("file", f"{case}/worker/gradle.lockfile", [lock], None, None, None))
                    if active:
                        expected.append(("package", lock, [lock], "org.demo:leaf", "1.0.0", "2.0.0"))
                _, manifest = self.captured(self.branch(before, after, name=basename))
                self.assertCountEqual(expected, [
                    (row["kind"], row["target"], row["paths"], row.get("package"), (row.get("before") or {}).get("version"),
                     (row.get("after") or {}).get("version")) for row in manifest["dependency_candidates"]
                ])

    def test_gradle_unbound_root_keeps_added_and_deleted_locks_across_snapshots(self):
        lock = "app/catalog/pins.txt"
        settings = "settings.gradle.kts"
        default = "app/worker/gradle.lockfile"
        for standalone in (True, False):
            associated = relocated_gradle_worker()
            if not standalone:
                del associated["app/worker/settings.gradle.kts"]
            unassociated = GRADLE_PROPERTY_ROOT if standalone else 'rootProject.name = "parent"\n'
            present = {**associated, settings: unassociated, lock: "org.demo:leaf:1.0.0=runtimeClasspath\n"}
            added_target = "app/worker/catalog/pins.txt" if standalone else default
            for case, before, after, target in (
                ("deleted", present, {settings: associated[settings], lock: None}, default),
                ("added", associated, {settings: unassociated, lock: present[lock]}, added_target),
            ):
                with self.subTest(change=case, standalone=standalone):
                    _, manifest = self.captured(self.branch(before, after, name=f"{case}-{standalone}"))
                    row, = manifest["dependency_candidates"]
                    self.assertEqual(("file", target, [lock, settings]), (row["kind"], row["target"], row["paths"]))
                    self.assertCountEqual([lock, settings], [change["path"] for change in row["related_changes"]])

    def test_gradle_uncertain_root_lock_selection_stays_scoped(self):
        selected = "gradle-app/app/catalog/gradle.lockfile"
        independent = "independent/gradle.lockfile"
        unrelated = "gradle-app/app/other/gradle-2.0.lockfile"
        data = "org.demo:leaf:1.0.0=runtimeClasspath\n"
        before = {
            "gradle-app/settings.gradle.kts": 'rootProject.projectDir = settingsDir.resolve(providers.gradleProperty("appDir").get())\n',
            "gradle-app/app/build.gradle.kts": 'dependencyLocking { lockFile.set(rootProject.file("catalog/gradle.lockfile")) }',
            "independent/build.gradle": "dependencyLocking { lockAllConfigurations() }\n",
            **dict.fromkeys((selected, independent, unrelated), data),
        }
        _, manifest = self.captured(self.branch(before, dict.fromkeys((selected, independent, unrelated),
                                                                      data.replace("1.0.0", "2.0.0"))))
        self.assertCountEqual(
            [("file", "gradle-app/app/gradle.lockfile", [selected]), ("package", independent, [independent])],
            [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_gradle_root_lock_selection_includes_changed_settings(self):
        settings = "gradle-app/settings.gradle.kts"
        selected = "gradle-app/app/catalog/pins.txt"
        old = "gradle-app/catalog/pins.txt"
        build = 'dependencyLocking { lockFile.set(rootProject.file("catalog/pins.txt")) }'
        before = {settings: 'include("app")\n', "gradle-app/app/build.gradle.kts": build,
                  old: "org.demo:leaf:1.0.0=runtimeClasspath\n", selected: "org.demo:leaf:2.0.0=runtimeClasspath\n"}
        _, manifest = self.captured(self.branch(before, {settings: 'rootProject.projectDir = file("app")\n'}))
        row, = manifest["dependency_candidates"]
        self.assertEqual(("gradle", "file", selected, [settings]),
                         (row["ecosystem"], row["kind"], row["target"], row["paths"]))

    def test_gradle_keeps_uncertain_lockfile_bindings_manual(self):
        build_scripts = {
            "conditional": "if (flag)\ndependencyLocking { lockFile = file('custom.lockfile') }",
            "computed": "dependencyLocking { lockFile = file('custom.lockfile').parentFile }",
            "qualified-conditional": "if (flag)\ndependencyLocking { lockFile = project.file('custom.lockfile') }",
            "qualified-computed": 'dependencyLocking { lockFile.set(project.file("custom.lockfile").canonicalFile) }',
        }
        before, after = {}, {}
        for target, script in build_scripts.items():
            before[f"{target}/build.gradle"] = script
            path = f"{target}/custom.lockfile"
            before[path] = "org.demo:leaf:1.0=runtimeClasspath\n"
            after[path] = "org.demo:leaf:2.0=runtimeClasspath\n"
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([
            ("file", "conditional/gradle.lockfile", ["conditional/custom.lockfile"]),
            ("file", "computed/gradle.lockfile", ["computed/custom.lockfile"]),
            ("file", "qualified-conditional/gradle.lockfile", ["qualified-conditional/custom.lockfile"]),
            ("file", "qualified-computed/gradle.lockfile", ["qualified-computed/custom.lockfile"]),
        ], [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_pip_discovers_standalone_in_files(self):
        before = {"requirements.in": "library==1.0\n", "tools/requirements-dev.in": "linter==1.0\n"}
        after = {path: content.replace("1.0", "2.0") for path, content in before.items()}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([
            ("requirements.in", "library", "2.0"), ("tools/requirements-dev.in", "linter", "2.0"),
        ], [(row["target"], row["package"], row["after"]["version"]) for row in manifest["dependency_candidates"]])

    def test_gradle_matches_only_related_template_paths(self):
        groovy = 'dependencyLocking { lockFile = file("$projectDir/locking/gradle-${scalaVersion}.lockfile") }'
        kotlin = 'dependencyLocking { lockFile.set(file("${projectDir}/locks/gradle-$scalaVersion.lockfile")) }'
        old = "org.demo:leaf:1.0=runtimeClasspath\n"
        new = "org.demo:leaf:2.0=runtimeClasspath\n"
        related = ("groovy/locking/gradle-2.12.lockfile", "kotlin/locks/gradle-2.13.lockfile")
        adjacent = "groovy/locking/unrelated.lockfile"
        deeper = "groovy/locking/gradle-optional/2.12.lockfile"
        before = {"groovy/build.gradle": groovy, "kotlin/build.gradle.kts": kotlin,
                  **dict.fromkeys((*related, adjacent, deeper), old)}
        _, manifest = self.captured(self.branch(before, dict.fromkeys((*related, adjacent, deeper), new)))
        self.assertCountEqual([("file", [path]) for path in related],
                              [(row["kind"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_gradle_tracks_template_and_unbound_lock_changes(self):
        old = "org.demo:leaf:1.0=runtimeClasspath\n"
        broken = "invalid lock contents\n"
        damaged, deleted, added = ("locking/gradle-damaged.lockfile", "locking/deleted.lockfile", "locking/added.lockfile")
        templated = "scoped/locking/gradle-2.12.lockfile"
        before = {
            "build.gradle": ('subprojects { dependencyLocking { '
                             'lockFile = file("$projectDir/locking/gradle-${version}.lockfile") } }'),
            "tools/build.gradle": "dependencyLocking { lockFile.set(selectedFile) }",
            "scoped/build.gradle": 'dependencyLocking { lockFile = file("$projectDir/locking/gradle-${scalaVersion}.lockfile") }',
            damaged: old, deleted: old, templated: broken, "locking/unrelated.lockfile": "ordinary text\n",
        }
        after = {damaged: broken, deleted: None, added: old,
                 templated: None, "locking/unrelated.lockfile": "other ordinary text\n"}
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(
            [("file", path, [path]) for path in (damaged, deleted, added)] + [("file", "scoped/gradle.lockfile", [templated])],
            [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_pip_resolves_quoted_windows_includes_and_constraints(self):
        windows_path = "win/deps/common.txt"
        constraint = "nested/rules/pins.in"
        before = {
            "win/requirements.txt": '-r "deps\\common.txt"\n',
            windows_path: "library==1.0\n",
            "nested/requirements.txt": '-r ".\\deps\\stack.in"\n',
            "nested/deps/stack.in": '--constraint "..\\rules\\pins.in"\nguard>=1.0\n',
            constraint: "guard==1.0\n",
            "posix/requirements.txt": "-r deps/common.txt\n",
            "posix/deps/common.txt": "tool==1.0\n",
        }
        changes = {windows_path: "library==2.0\n", constraint: "guard==2.0\n", "posix/deps/common.txt": "tool==2.0\n"}
        _, manifest = self.captured(self.branch(before, changes))
        rows = {row["target"]: row for row in manifest["dependency_candidates"]}
        self.assertEqual({"win/requirements.txt", "nested/requirements.txt", "posix/requirements.txt"}, set(rows))
        self.assertEqual(("library", [windows_path], "1.0", "2.0"),
                         (rows["win/requirements.txt"]["package"], rows["win/requirements.txt"]["paths"],
                          rows["win/requirements.txt"]["before"]["version"], rows["win/requirements.txt"]["after"]["version"]))
        self.assertEqual(("file", [constraint]), (rows["nested/requirements.txt"]["kind"], rows["nested/requirements.txt"]["paths"]))
        self.assertEqual("tool", rows["posix/requirements.txt"]["package"])
        for label, value in (("root-escape", r"..\outside.txt"), ("drive", r"C:\outside.txt"),
                             ("unc", r"\\server\share\outside.txt"), ("root", r"\outside.txt")):
            with self.subTest(path_kind=label):
                self.assertIsNone(review_dependencies.Snapshot.relative("requirements.txt", value, windows=True))

    def test_npm_validates_effective_transitive_peer_edges(self):
        declarations = {"driver": "1.0.0"}

        def lock(peer="^1.0.0", version="1.0.0", *, slot="node_modules/leaf", optional=False, ordinary=False, linked=False):
            driver = {"version": "1.0.0", "peerDependencies": {"leaf": peer}}
            if optional:
                driver["peerDependenciesMeta"] = {"leaf": {"optional": True}}
            if ordinary:
                driver["dependencies"] = {"leaf": "^1.0.0"}
            entries = {"node_modules/driver": driver}
            if linked:
                entries[slot] = {"link": True, "resolved": "vendor/leaf"}
                entries["vendor/leaf"] = {"version": version}
            elif version is not None:
                entries[slot] = {"version": version}
            return locked_npm(declarations, entries)

        baseline = lock()
        incompatible = lock("^2.0.0")
        cases = [
            ("incompatible", baseline, incompatible, None),
            ("required-absent", baseline, lock(version=None), None),
            ("peer-local", baseline, lock(slot="node_modules/driver/node_modules/leaf"), None),
            ("valid-hoist", baseline, lock(version="1.1.0"), None),
            ("optional-absent", lock(version=None, optional=True), lock("^2.0.0", None, optional=True), None),
            ("optional-present", lock(optional=True), lock("^2.0.0", optional=True), None),
            ("ordinary-wins", lock(ordinary=True), lock("^2.0.0", ordinary=True), None),
            ("linked-satisfied", lock(linked=True), lock("~1.0.0", linked=True), None),
            ("linked-incompatible", lock(linked=True), lock("^2.0.0", linked=True), None),
            ("legacy", baseline, incompatible, "legacy-peer-deps=true\n"),
            ("unresolved-setting", baseline, incompatible, "legacy-peer-deps=${INSTALL_MODE}\n"),
        ]
        before, after = {}, {}
        for label, old, new, config in cases:
            before[f"{label}/package.json"] = json.dumps({"dependencies": declarations})
            before[f"{label}/package-lock.json"] = old
            after[f"{label}/package-lock.json"] = new
            if label.startswith("linked-"):
                before[f"{label}/vendor/leaf/package.json"] = '{"name": "leaf", "version": "1.0.0"}'
            if config is not None:
                before[f"{label}/.npmrc"] = config
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        manual = {"incompatible", "required-absent", "peer-local", "optional-present",
                  "linked-incompatible", "unresolved-setting"}
        self.assertCountEqual(
            [("file", target, [f"{target}/package-lock.json"]) for target in manual]
            + [("package", "valid-hoist", ["valid-hoist/package-lock.json"])],
            [(row["kind"], row["target"], row["paths"]) for row in rows],
        )
        upgrade = next(row for row in rows if row["target"] == "valid-hoist")
        self.assertEqual(("leaf", "1.0.0", "1.1.0"),
                         (upgrade["package"], upgrade["before"]["version"], upgrade["after"]["version"]))

    def test_maven_uses_effective_inherited_repository_properties(self):
        parent = maven_pom("parent", (
            "<packaging>pom</packaging><properties><alias>https://old.example.invalid</alias>"
            "<repo.url>https://base.example.invalid</repo.url><plugin.url>https://base.example.invalid</plugin.url>"
            "</properties><repositories><repository><id>origin</id><url>${repo.url}</url></repository></repositories>"
            "<pluginRepositories><pluginRepository><id>plugins</id><url>${plugin.url}</url>"
            "</pluginRepository></pluginRepositories>"
        ))
        before, after = {"pom.xml": parent}, {}
        for name, prop, new in (("origin", "repo.url", "https://new.example.invalid"),
                                ("plugin", "plugin.url", "https://new.example.invalid"),
                                ("shadowed", "repo.url", "https://new.example.invalid"),
                                ("equivalent", "repo.url", "${alias}")):
            source = ("<repositories><repository><id>origin</id><url>https://override.example.invalid</url>"
                      "</repository></repositories>") if name == "shadowed" else ""
            path = f"{name}/pom.xml"
            before[path] = maven_pom(name, source + f"<properties><{prop}>https://old.example.invalid</{prop}></properties>",
                                     parent="parent")
            after[path] = before[path].replace("https://old.example.invalid", new)
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual([("file", f"{name}/pom.xml", [f"{name}/pom.xml"]) for name in ("origin", "plugin")],
                              [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]])

    def test_maven_uses_effective_dependency_exclusions(self):
        def excludes(artifact):
            return ("<exclusions><exclusion><groupId>org.demo</groupId>"
                    f"<artifactId>{artifact}</artifactId></exclusion></exclusions>")

        expr = excludes("${excluded.artifact}")
        managed = f"<dependencyManagement><dependencies>{maven_driver(expr)}</dependencies></dependencyManagement>"
        before, after = {}, {}
        for name, extras, direct in (
            ("direct", "", maven_driver(expr)),
            ("managed", managed, maven_driver()),
            ("shadowed", managed, maven_driver(excludes("fixed"))),
            ("exported", "<packaging>pom</packaging>" + managed, ""),
            ("equivalent", "", maven_driver(expr)),
        ):
            path = f"{name}/pom.xml"
            props = ("<properties><excluded.artifact>old-leaf</excluded.artifact>"
                     "<alias>old-leaf</alias></properties>")
            dependencies = f"<dependencies>{direct}</dependencies>" if direct else ""
            before[path] = maven_pom(name, extras + props + dependencies)
            target = "${alias}" if name == "equivalent" else "new-leaf"
            after[path] = before[path].replace(">old-leaf</excluded.artifact>", f">{target}</excluded.artifact>")
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(
            [("file", f"{name}/pom.xml", [f"{name}/pom.xml"]) for name in ("direct", "managed", "exported")],
            [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_nuget_expands_asset_metadata_from_imports(self):
        before, after = {}, {}
        cases = (
            ("exclude", "ExcludeAssets", "none", "runtime"),
            ("include", "IncludeAssets", "compile", "compile;runtime"),
            ("private", "PrivateAssets", "all", "compile"),
            ("equivalent", "IncludeAssets", "runtime;compile", "Compile; Runtime;compile"),
            ("unresolved", "ExcludeAssets", "none", "$(MissingValue)"),
        )
        for name, field, old, new in cases:
            before[f"{name}/App.csproj"] = nuget_project(metadata=f'{field}="$(AssetList)"', version="[1.0.0]")
            path = f"{name}/Directory.Build.props"
            before[path] = f"<Project><PropertyGroup><AssetList>{old}</AssetList></PropertyGroup></Project>"
            after[path] = before[path].replace(f">{old}<", f">{new}<")
        _, manifest = self.captured(self.branch(before, after))
        self.assertCountEqual(
            [("file", f"{name}/App.csproj", [f"{name}/Directory.Build.props"])
             for name in ("exclude", "include", "private", "unresolved")],
            [(row["kind"], row["target"], row["paths"]) for row in manifest["dependency_candidates"]],
        )

    def test_nuget_exclude_applies_only_to_its_own_item(self):
        included = nuget_project(version="[1.0.0]")
        excluded = nuget_project(metadata='Exclude="Example"', version="[1.0.0]")
        independent = excluded.replace("</ItemGroup>", '<PackageReference Include="Example" Version="[3.0.0]"/></ItemGroup>')
        properties = "<Project><PropertyGroup><Suppressed>Other; Example</Suppressed></PropertyGroup></Project>"
        before = {
            "added/App.csproj": excluded,
            "removed/App.csproj": included,
            "independent/App.csproj": independent,
            "uncertain/App.csproj": included,
            "from-property/App.csproj": nuget_project(metadata='Exclude="$(Suppressed)"', version="[1.0.0]"),
            "from-property/Directory.Build.props": properties,
        }
        after = {
            "added/App.csproj": included,
            "removed/App.csproj": excluded,
            "independent/App.csproj": independent.replace("[1.0.0]", "[2.0.0]"),
            "uncertain/App.csproj": nuget_project(metadata='Exclude="Ex*"', version="[1.0.0]"),
            "from-property/Directory.Build.props": properties.replace("Other; Example", "Other"),
        }
        _, manifest = self.captured(self.branch(before, after))
        rows = manifest["dependency_candidates"]
        self.assertCountEqual([
            ("added/App.csproj", "package", ["added/App.csproj"], None, "1.0.0"),
            ("removed/App.csproj", "package", ["removed/App.csproj"], "1.0.0", None),
            ("uncertain/App.csproj", "file", ["uncertain/App.csproj"], None, None),
            ("from-property/App.csproj", "package", ["from-property/Directory.Build.props"], None, "1.0.0"),
        ], [(row["target"], row["kind"], row["paths"], (row.get("before") or {}).get("version"),
             (row.get("after") or {}).get("version")) for row in rows])


class DependencyRangeTests(unittest.TestCase):
    def test_pip_pin_matches_public_and_local_versions(self):
        from dependency_versions import pip_pin_matches

        cases = (
            ("local-on-public", "2.0", "2.0.0+vendor", True),
            ("normalized-local", "2.0+Vendor_01", "2.0.0+vendor.1", True),
            ("local-mismatch", "2.0+vendor", "2.0+elsewhere", False),
            ("missing-local", "2.0+vendor", "2.0.0", False),
            ("public-mismatch", "2.0", "2.1+vendor", False),
            ("prerelease", "1!2.0RC01", "1!2.0.0c1+build", True),
            ("postrelease", "2.0-01", "2.0.0.post1+build", True),
            ("development", "2.0.dev1", "2.0.dev2", False),
            ("invalid-version", "2.0", "2.0+!vendor", False),
        )
        for label, pin, resolved, expected in cases:
            with self.subTest(case=label):
                self.assertIs(expected, pip_pin_matches(pin, resolved))

    def test_npm_versions_at_range_and_prerelease_boundaries(self):
        from dependency_versions import npm_satisfies

        cases = (
            ("caret-zero", "^0.2.3", "0.3.0", False),
            ("tilde-within", "~1.2.3", "1.2.10", True),
            ("tilde-next-minor", "~1.2.3", "1.3.0", False),
            ("wildcard-before", "1.2.x", "1.1.99", False),
            ("wildcard-within", "1.2.x", "1.2.99", True),
            ("union-comparator", ">=1.0.0 <2.0.0 || 3.1.0", "3.1.0", True),
            ("prerelease-enabled", ">=1.2.3-beta.1 <2", "1.2.3-beta.2", True),
            ("prerelease-excluded", ">=1.2.3-beta.1 <2", "1.2.4-beta.2", False),
            ("unsupported-tag", "latest", "1.2.3", None),
        )
        for label, spec, version, expected in cases:
            with self.subTest(case=label):
                self.assertIs(expected, npm_satisfies(spec, version))

    def test_nuget_ranges_accept_normalized_exact_ranges_and_compare_boundaries(self):
        from dependency_versions import nuget_range, nuget_satisfies

        self.assertEqual(nuget_range("[1.2.0]"), nuget_range("[1.2, 1.2.0.0]"))
        cases = (
            ("minimum-satisfied", "1.2", "1.2.1", True),
            ("minimum-violated", "1.2", "1.1.9", False),
            ("exclusive-limit", "[1.0,2.0)", "2.0", False),
            ("inclusive-limit", "(1.0,2.0]", "2.0", True),
            ("prerelease-order", "[1.0.0-RC.2,1.0.0)", "1.0.0-rc.10", True),
            ("same-precedence", "[1.0.0-rc.1]", "1.0.0-RC.1+build", True),
            ("unsupported-float", "1.*", "1.0.0", None),
        )
        for label, spec, version, expected in cases:
            with self.subTest(case=label):
                self.assertIs(expected, nuget_satisfies(spec, version))


class DependencyDiagnosticsTests(unittest.TestCase):
    def test_dependency_diagnostics_indexes_hits_misses_and_line_counts(self):
        from review_diagnostics import inspect
        from review_validation import fixed_line_count_key

        class CountedRows(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

            def __deepcopy__(self, memo):
                # Diagnostic normalization leaves dependency result rows alone.
                return self

        repo_id, source, ref = "repo-000", "head", "a" * 40
        path = "package-lock.json"
        root = {"repo": repo_id, "source": source, "path": path}
        citation = {**root, "ref": ref, "line_start": 1, "line_end": 1}
        files = CountedRows([{"path": f"src/item-{index}.js", "kind": "blob"} for index in range(9999)]
                            + [{"path": path, "kind": "blob", "blob_sha": "b" * 40}])
        manifest = {"repositories": [{"id": repo_id, "sources": {source: {"ref": ref, "files": files}}}],
                    "selected_repo": repo_id, "seed_repos": [repo_id], "extension_enabled": False,
                    "required_coverage": [root], "dependency_no_fetch": True, "dependency_candidates": []}
        reviews = CountedRows()
        draft = {
            "schema": workspace.RESULT, "report_layout": "engineering-review/v1", "summary": "Reviewed",
            "coverage": [{**root, "status": "reviewed", "evidence": [citation]}],
            "repository_coverage": [{"repo": repo_id, "status": "seed", "reason": "Selected", "search_ids": []}],
            "impact_coverage": [], "findings": [], "merge_parent_review": [], "next_steps": [],
            "tests_executed": [], "tests_not_executed": [], "limitations": [], "dependency_reviews": reviews,
        }
        for index in range(8000):
            candidate_id = f"D-{index + 1:04}"
            manifest["dependency_candidates"].append({
                "id": candidate_id, "kind": "package", "package": f"leaf-{index}",
                "paths": [path], "sources": [source], "related_changes": [root],
                "before": {"version": "1.0.0", "basis": "locked"},
                "after": {"version": "2.0.0", "basis": "locked"},
            })
            reviews.append({"candidate_id": candidate_id, "status": "reviewed", "method": "local",
                            "reason": "Fixed evidence inspected", "evidence": [citation]})
        line_counts = {fixed_line_count_key(manifest, citation): 1}
        files.scans = 0
        valid = inspect(draft, manifest, line_counts=line_counts)
        self.assertTrue(valid["ready_for_finish"], valid["errors"])
        self.assertEqual(1, files.scans)
        self.assertEqual(2, reviews.scans)

        reviews[-2]["evidence"] = [{**citation, "path": "missing"}]
        reviews[-1]["evidence"] = [{**citation, "line_end": 2}]
        files.scans = reviews.scans = 0
        invalid = inspect(draft, manifest, line_counts=line_counts)
        self.assertFalse(invalid["ready_for_finish"])
        self.assertEqual([
            ("/dependency_reviews/7998/evidence/0", "evidence path is not a captured blob"),
            ("/dependency_reviews/7998/evidence", "dependency evidence needs a changed dependency path and its fixed comparison source"),
            ("/dependency_reviews/7999/evidence/0", "evidence line interval is outside the frozen file"),
            ("/dependency_reviews/7999/evidence", "dependency evidence needs a changed dependency path and its fixed comparison source"),
        ], [(error["pointer"], error["message"]) for error in invalid["errors"]])
        self.assertEqual(1, files.scans)
        self.assertEqual(2, reviews.scans)


@mock.patch.object(review_policy, "VERSION", review_policy.OVERRIDE_VERSION)
class ReviewPolicySessionTests(ReviewFixture):
    """Frozen v2 authoring, range, and publication contracts."""
    def start(self, *, compact=False, offline=False):
        args = ["start", "--workspace", str(self.repo), "--project", str(self.repo),
                "--base", "main", "--head", "feature", "--runtime-root", str(self.root / "r")]
        if compact:
            args.extend(["--draft-format", "compact"])
        if offline:
            args.append("--no-fetch")
        started = review_flow.start(review_flow.parser().parse_args(args))
        context = Path(started["context_dir"])
        return started, context, Path(started["runtime_root"]), started["request_id"], workspace.load(context)

    def chapter(self, before, after, path):
        git(self.repo, "switch", "main")
        self.commit(before, path)
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit(after, path)

    def dependency_evidence(self, manifest):
        repo = workspace.repository(manifest, manifest["selected_repo"])
        source = "merge-preview"
        return [{"repo": repo["id"], "source": source, "ref": repo["sources"][source]["ref"],
                 "path": "requirements.txt", "line_start": 1, "line_end": 1}]

    def test_gradle_unbound_lock_gates_both_publishers_until_pending_is_recorded(self):
        lock = "app/catalog/pins.txt"
        git(self.repo, "switch", "main")
        for path, body in relocated_gradle_worker().items():
            write_text(self.repo / path, body)
        self.commit("org.demo:leaf:1.0.0=runtimeClasspath\n", lock)
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.commit("org.demo:leaf:2.0.0=runtimeClasspath\n", lock)

        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidate, = started["dependency_candidates"]
        self.assertEqual(("gradle", "file", "app/worker/gradle.lockfile", [lock]),
                         (candidate["ecosystem"], candidate["kind"], candidate["target"], candidate["paths"]))
        manual, captured = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        self.assertEqual([candidate], captured["dependency_candidates"])
        self.assertTrue(started["no_fetch"])
        self.assertTrue(captured["dependency_no_fetch"])

        session_draft = {**self.draft(context, manifest), "report_layout": "engineering-review/v1"}
        session_file = context / "draft.json"
        manual_file = manual / "draft.json"
        coordinator.atomic(session_file, session_draft)
        coordinator.atomic(manual_file, self.draft(manual, captured))
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code)
        self.assertEqual([("dependency", candidate["id"])], [(item["kind"], item["id"])
                                                             for item in checked["blocking_gaps"]])
        incomplete = review_report.publish_report(manual, manual_file, self.root / "manual-missing")
        self.assertIn(f"{candidate['id']} {lock} 尚未查核", incomplete.read_text(encoding="utf-8"))

        reason = "需確認部署入口傳入的 Gradle 專案目錄。"
        decision = {
            "dependency_reviews": [{"candidate_id": candidate["id"], "status": "pending", "reason": reason}],
            "pending_confirmations": [{
                "id": "Q-001", "title": "確認 Gradle 鎖檔來源", "reason": reason,
                "missing_evidence": "建置入口解析的根目錄", "verification": "核對固定 CI 入口與有效鎖檔。",
                "owner": "開發", "dependency_candidate_id": candidate["id"], "related_changes": candidate["related_changes"],
            }],
        }
        coordinator.atomic(session_file, {**session_draft, **decision})
        manual, captured = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        self.assertEqual([candidate], captured["dependency_candidates"])
        manual_file = manual / "draft.json"
        coordinator.atomic(manual_file, {**self.draft(manual, captured), **decision})
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code, checked)
        self.assertEqual([], checked["errors"])
        self.assertEqual([("pending", "Q-001")], [(item["kind"], item["id"]) for item in checked["blocking_gaps"]])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, published)
        self.assertEqual("待人工確認", published["review_outcome"]["review_status"])
        manual_report = review_report.publish_report(manual, manual_file, self.root / "manual-pending")
        for path in (Path(published["report_path"]), manual_report):
            report = path.read_text(encoding="utf-8")
            status_rows = [line for line in report.splitlines()
                           if candidate["id"] in line and lock in line and "待人工確認" in line]
            self.assertEqual(1, len(status_rows), path.name)
            self.assertIn("Q-001", status_rows[0])
            self.assertIn(reason, report)

    def test_npm_versions_outside_fixed_ranges_fail_check_and_publish_validation(self):
        path = "package.json"
        self.chapter('{"dependencies":{"example-lib":"^1.0.0"}}',
                     '{"dependencies":{"example-lib":"^2.0.0"}}', path)
        self.assert_declared_range_versions(path, ("^1.0.0", "^2.0.0"), ("98.0.0", "99.0.0"))

    def test_nuget_versions_outside_fixed_ranges_fail_check_and_publish_validation(self):
        path = "app/App.csproj"
        ranges = ("1.0.0", "[2.0.0,3.0.0)")
        self.chapter(nuget_project(version=ranges[0]), nuget_project(version=ranges[1]), path)
        self.assert_declared_range_versions(path, ranges, ("0.9.0", "3.0.0"))

    def assert_declared_range_versions(self, path, ranges, rejected):
        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidate, = started["dependency_candidates"]
        self.assertEqual(ranges, (candidate["before"]["version"], candidate["after"]["version"]))
        repo = workspace.repository(manifest, manifest["selected_repo"])
        evidence = [{"repo": repo["id"], "source": "merge-preview", "path": path, "line_start": 1, "line_end": 1,
                     "ref": repo["sources"]["merge-preview"]["ref"]}]
        row = {"candidate_id": candidate["id"], "status": "reviewed", "method": "local",
               "reason": "測試中已核對實際安裝版本。", "evidence": evidence,
               "before_version": rejected[0], "after_version": rejected[1]}
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        draft["dependency_reviews"] = [row]
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code, checked)
        self.assertCountEqual(["before_version", "after_version"],
                              [error["path"].split(".")[-1] for error in checked["errors"]])
        with self.assertRaisesRegex(workspace_report.DraftValidationError, "before_version"):
            workspace_report.validate(draft, manifest, context)
        row.update(before_version="1.2.0", after_version="2.3.0")
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(0, code, checked)
        self.assertTrue(workspace_report.validate(draft, manifest, context)["review_complete"])

    def test_api_and_manual_capture_publish_the_same_dependency_outcome(self):
        self.chapter("library==1.0\n", "library==2.0\n", "requirements.txt")
        started, context, runtime, identifier, manifest = self.start(compact=True, offline=True)
        manual_context, manual = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        summary = api.context_summary(manual)
        self.assertEqual(started["review_policy"], summary["review_policy"])
        self.assertEqual(started["dependency_candidates"], summary["dependency_candidates"])
        self.assertTrue(summary["dependency_no_fetch"])
        candidate, = started["dependency_candidates"]
        change, = manifest["boundary_changes"]
        evidence = self.draft(context, manifest)["coverage"][0]["evidence"]
        dependency = {"candidate_id": candidate["id"], "status": "reviewed", "method": "local",
                      "reason": "測試中核對獨立的本機套件版本。", "evidence": self.dependency_evidence(manifest),
                      "before_version": "1.0", "after_version": "2.0"}
        draft_path = context / "draft.json"
        payload = {"id": "save-dependency", "op": "author", "expected_draft_sha256": coordinator.file_digest(draft_path),
                   "updates": {"summary": "已核對固定版本。",
                               "coverage": [{"change_id": change["id"], "status": "reviewed", "evidence": evidence}],
                               "dependency_reviews": [dependency]},
                   "checkpoint": {"completed_operation_ids": [], "unread_evidence": [],
                                  "open_questions": [], "next_action": "檢查並發布。"}}
        invalid = {**payload, "id": "reject-details", "updates": {**payload["updates"],
                   "dependency_reviews": [{**dependency, "package_changes": [{}]}]}}
        self.assertFalse(review_flow.step(runtime, identifier, [invalid])["complete"])
        self.assertEqual(payload["expected_draft_sha256"], coordinator.file_digest(draft_path))
        applied = review_flow.step(runtime, identifier, [payload])
        self.assertTrue(applied["complete"], applied)
        with mock.patch.object(api, "run_git", side_effect=AssertionError("check must be JSON only")):
            checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(0, code)
        self.assertEqual(0, checked["git_commands"])
        report, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code)
        self.assertTrue(report["review_outcome"]["review_complete"])
        manual_draft = self.draft(manual_context, manual)
        manual_draft["dependency_reviews"] = [{**dependency, "evidence": self.dependency_evidence(manual)}]
        result = manual_context / "draft.json"
        coordinator.atomic(result, manual_draft)
        path = review_report.publish_report(manual_context, result, self.root / "manual-reports")
        for name in (path, Path(report["report_path"])):
            content = name.read_text(encoding="utf-8")
            self.assertIn(candidate["id"], content)
            self.assertIn(started["review_policy"]["sha256"], content)
            self.assertIn("未發現具體問題", content)

    def test_package_details_validation_repairs_the_same_request(self):
        self.chapter("library==1.0\n", "library==2.0\n", "requirements.txt")
        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidate, = started["dependency_candidates"]
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        row = {"candidate_id": candidate["id"], "status": "reviewed", "method": "local",
               "reason": "核對固定版本。", "evidence": self.dependency_evidence(manifest),
               "before_version": "1.0", "after_version": "2.0"}
        draft_path = context / "draft.json"
        for invalid in ([{}], None):
            with self.subTest(shape=type(invalid).__name__):
                draft["dependency_reviews"] = [{**row, "package_changes": invalid}]
                coordinator.atomic(draft_path, draft)
                checked, code = review_flow.check(runtime, identifier)
                self.assertEqual(3, code)
                self.assertEqual("repair-draft", checked["publication_readiness"])
                self.assertTrue(any(error["path"].endswith(".package_changes") for error in checked["errors"]))
        finished, code = review_flow.finish(runtime, identifier)
        self.assertEqual(3, code)
        self.assertTrue(finished["context_retained"])
        draft["dependency_reviews"] = [{**row, "package_changes": []}]
        coordinator.atomic(draft_path, draft)
        finished, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code)
        self.assertEqual(identifier, finished["request_id"])
        self.assertTrue(finished["review_outcome"]["review_complete"])

    def test_manual_draft_file_candidate_requires_package_details_and_recovers(self):
        self.chapter("library>=1.0\n", "library>=2.0\n", "requirements.txt")
        context, manifest = self.capture("--no-fetch", workspace_root=self.repo)
        candidate, = manifest["dependency_candidates"]
        self.assertEqual("file", candidate["kind"])
        draft = self.draft(context, manifest)
        row = {"candidate_id": candidate["id"], "status": "reviewed", "method": "local",
               "reason": "已核對安裝目標版本。", "evidence": self.dependency_evidence(manifest),
               "package_changes": [{"package": "library", "reason": "安裝目標採用固定版本。"}]}
        draft["dependency_reviews"] = [row]
        draft_path = context / "draft.json"
        coordinator.atomic(draft_path, draft)
        with self.assertRaisesRegex(workspace_report.DraftValidationError, r"\.package_changes"):
            review_report.publish_report(context, draft_path, retain_on_validation_error=True)
        self.assertTrue(context.is_dir())
        row["package_changes"][0]["after_version"] = "2.0"
        coordinator.atomic(draft_path, draft)
        output = review_report.publish_report(context, draft_path, retain_on_validation_error=True)
        self.assertIn("`library`", output.read_text(encoding="utf-8"))

    def test_missing_dependency_result_keeps_check_and_published_report_incomplete(self):
        self.chapter("httpx==0.27.2\n", "httpx==0.28.0\n", "requirements.txt")
        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidate, = started["dependency_candidates"]
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        repo = workspace.repository(manifest, manifest["selected_repo"])
        after = {"repo": repo["id"], "source": "merge-preview", "ref": repo["sources"]["merge-preview"]["ref"],
                 "path": "requirements.txt", "line_start": 1, "line_end": 1}
        draft["dependency_reviews"] = [{"candidate_id": candidate["id"], "status": "reviewed", "method": "upstream",
                                        "reason": "上游查核", "evidence": [after],
                                        "before_version": "0.27.2", "after_version": "0.28.0",
                                        "upstream_urls": ["https://example.org/releases"]}]
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code)
        self.assertTrue(any("online scope" in error["message"] for error in checked["errors"]))
        draft["dependency_reviews"] = []
        with self.assertRaisesRegex(ValueError, "Frozen review inputs differ"):
            workspace_report.validate(draft, {**manifest, "dependency_candidates": []}, context)
        with self.assertRaisesRegex(ValueError, "Frozen review inputs differ"):
            workspace_report.validate(draft, {**manifest, "dependency_no_fetch": False}, context)
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code)  # A review gap keeps check out of its ready state.
        self.assertFalse(checked["expected_outcome"]["review_complete"])
        self.assertEqual([(candidate["id"], "dependency")], [(gap["id"], gap["kind"]) for gap in checked["blocking_gaps"]])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code)
        self.assertEqual("審查未完成", published["review_outcome"]["review_status"])
        self.assertFalse(published["review_outcome"]["review_complete"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        self.assertIn("httpx", report)
        self.assertIn("尚未查核", report)
        self.assertIn(started["review_policy"]["sha256"], report)

    def test_missing_discovered_dependency_keeps_manual_and_session_incomplete(self):
        self.chapter("library==1.0\n", "library==2.0\n", "requirements/prod.txt")
        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidate, = started["dependency_candidates"]
        self.assertEqual(("requirements/prod.txt", "library"), (candidate["target"], candidate["package"]))
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        coordinator.atomic(context / "draft.json", draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code)
        self.assertEqual([("dependency", candidate["id"])], [(row["kind"], row["id"]) for row in checked["blocking_gaps"]])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])
        manual, captured = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        self.assertEqual(started["dependency_candidates"], captured["dependency_candidates"])
        result_file = manual / "draft.json"
        coordinator.atomic(result_file, self.draft(manual, captured))
        report = review_report.publish_report(manual, result_file, self.root / "manual-reports").read_text(encoding="utf-8")
        self.assertIn("審查未完成", report)
        self.assertIn(f"{candidate['id']} library 尚未查核", report)

    def test_compact_pending_record_and_checkpoint_resume_into_verified_result(self):
        self.chapter("httpx==0.27.2\n", "httpx==0.28.0\n", "requirements.txt")
        started, context, runtime, identifier, manifest = self.start(compact=True)
        candidate, = started["dependency_candidates"]
        candidate_id = candidate["id"]
        dependency = {"candidate_id": candidate_id, "status": "pending", "reason": "上游暫不可用。"}
        pending = {"id": "Q-001", "title": "套件相容性", "reason": "上游暫不可用。", "missing_evidence": "上游版本說明",
                   "verification": "核對受影響版本與呼叫方式。", "owner": "開發",
                   "dependency_candidate_id": candidate_id, "related_changes": candidate["related_changes"]}
        change, = manifest["boundary_changes"]
        anchor = self.draft(context, manifest)["coverage"][0]["evidence"]
        session_draft = context / "draft.json"
        author = {"id": "record-pending", "op": "author", "expected_draft_sha256": coordinator.file_digest(session_draft),
                  "updates": {"summary": "相依版本已核對。", "coverage": [{"change_id": change["id"], "status": "reviewed",
                                                                        "evidence": anchor}],
                              "dependency_reviews": [dependency], "pending_confirmations": [pending]},
                  "checkpoint": {"completed_operation_ids": [], "unread_evidence": [],
                                 "open_questions": ["Q-001"], "next_action": "補讀上游版本說明。"}}
        self.assertTrue(review_flow.step(runtime, identifier, [author])["complete"])
        saved = review_checkpoint.load(context)
        self.assertEqual(["Q-001"], saved["open_questions"])
        checked, _ = review_flow.check(runtime, identifier)
        self.assertEqual("待人工確認", checked["expected_outcome"]["review_status"])
        repo = workspace.repository(manifest, manifest["selected_repo"])
        citation = {"repo": repo["id"], "source": "merge-preview", "ref": repo["sources"]["merge-preview"]["ref"],
                    "path": "requirements.txt", "line_start": 1, "line_end": 1}
        verified = {**dependency, "status": "reviewed", "method": "upstream", "reason": "呼叫端沒有受影響的用法。",
                    "before_version": "0.27.2", "after_version": "0.28.0",
                    "upstream_urls": ["https://example.org/releases/0.28.0"], "evidence": [citation]}
        resume = {**author, "id": "record-verified", "expected_draft_sha256": coordinator.file_digest(session_draft),
                  "expected_checkpoint_revision": saved["checkpoint_revision"],
                  "updates": {"dependency_reviews": [verified], "pending_confirmations": []},
                  "checkpoint": {**author["checkpoint"], "open_questions": [], "next_action": "檢查並發布。"}}
        self.assertTrue(review_flow.step(runtime, identifier, [resume])["complete"])
        self.assertEqual([], review_checkpoint.load(context)["open_questions"])
        self.assertTrue(review_flow.check(runtime, identifier)[0]["expected_outcome"]["review_complete"])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code)
        self.assertTrue(published["review_outcome"]["review_complete"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        self.assertIn("https://example.org/releases/0.28.0", report)

    def test_dependency_version_fields_follow_review_status_on_every_entrypoint(self):
        self.chapter("library==1.0\n", "library==2.0\n", "requirements.txt")
        started, context, runtime, identifier, manifest = self.start(compact=True, offline=True)
        candidate, = started["dependency_candidates"]
        self.assertEqual(("declared", "declared"), (candidate["before"]["basis"], candidate["after"]["basis"]))
        pending = {"candidate_id": candidate["id"], "status": "pending", "reason": "等待確認安裝版本。"}
        confirmation = {"id": "Q-001", "title": "安裝版本", "reason": "等待確認安裝版本。",
                        "missing_evidence": "安裝紀錄", "verification": "核對安裝紀錄中的版本。",
                        "owner": "開發", "dependency_candidate_id": candidate["id"],
                        "related_changes": candidate["related_changes"]}
        draft_path = context / "draft.json"
        change, = manifest["boundary_changes"]
        anchor = self.draft(context, manifest)["coverage"][0]["evidence"]
        author = {"id": "save-pending-versions", "op": "author",
                  "expected_draft_sha256": coordinator.file_digest(draft_path),
                  "updates": {"summary": "已比對宣告版本。",
                              "coverage": [{"change_id": change["id"], "status": "reviewed", "evidence": anchor}],
                              "dependency_reviews": [pending], "pending_confirmations": [confirmation]}}
        applied = review_flow.step(runtime, identifier, [author])
        self.assertTrue(applied["complete"], applied)
        checked, _ = review_flow.check(runtime, identifier)
        self.assertEqual("待人工確認", checked["expected_outcome"]["review_status"])
        saved = json.loads(draft_path.read_text(encoding="utf-8"))
        original = coordinator.file_digest(draft_path)
        invalid = {**pending, "before_version": {"version": "1.0"}, "after_version": True}
        rejected = review_flow.step(runtime, identifier, [{
            **author, "id": "reject-pending-versions", "expected_draft_sha256": original,
            "updates": {"dependency_reviews": [invalid]},
        }])
        self.assertFalse(rejected["complete"], rejected)
        self.assertIn("before_version", rejected["error"])
        self.assertEqual(original, coordinator.file_digest(draft_path))

        coordinator.atomic(draft_path, {**saved, "dependency_reviews": [invalid]})
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code)
        self.assertCountEqual(["before_version", "after_version"], [error["path"].split(".")[-1] for error in checked["errors"]])
        result, code = review_flow.finish(runtime, identifier)
        self.assertEqual(3, code, result)
        self.assertTrue(result["context_retained"])

        manual, manual_manifest = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        manual_path = manual / "draft.json"
        manual_draft = self.draft(manual, manual_manifest)
        coordinator.atomic(manual_path, {**manual_draft, "dependency_reviews": [invalid],
                                        "pending_confirmations": [confirmation]})
        with self.assertRaisesRegex(workspace_report.DraftValidationError, "before_version"):
            review_report.publish_report(manual, manual_path, self.root / "manual-reports", retain_on_validation_error=True)

        reviewed = {**pending, "status": "reviewed", "method": "local", "evidence": self.dependency_evidence(manifest)}
        for row, invalid_fields in (
            (reviewed, ["before_version", "after_version"]),
            ({**reviewed, "before_version": "1.0", "after_version": "3.0+vendor"}, ["after_version"]),
        ):
            coordinator.atomic(draft_path, {**saved, "dependency_reviews": [row], "pending_confirmations": []})
            checked, code = review_flow.check(runtime, identifier)
            self.assertEqual(3, code)
            self.assertCountEqual(invalid_fields, [error["path"].split(".")[-1] for error in checked["errors"]])
        resolved = {**reviewed, "before_version": "1.0.0", "after_version": "2.0+vendor"}
        coordinator.atomic(draft_path, {**saved, "dependency_reviews": [resolved], "pending_confirmations": []})
        result, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, result)
        self.assertTrue(result["review_outcome"]["review_complete"])
        coordinator.atomic(manual_path, {**manual_draft, "dependency_reviews": [
            {**resolved, "evidence": self.dependency_evidence(manual_manifest)},
        ]})
        manual_report = review_report.publish_report(manual, manual_path, self.root / "manual-reports")
        for path in (Path(result["report_path"]), manual_report):
            self.assertIn("2.0+vendor", path.read_text(encoding="utf-8"))

    def test_distinct_dependency_candidates_can_share_pending_confirmation_text(self):
        paths = ("api/requirements.txt", "worker/requirements.txt")
        git(self.repo, "switch", "main")
        for path in paths:
            write_text(self.repo / path, "library==1.0\n")
        self.commit("library==1.0\n", paths[0])
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        for path in paths:
            write_text(self.repo / path, "library==2.0\n")
        self.commit("library==2.0\n", paths[0])
        started, context, runtime, identifier, manifest = self.start(compact=True, offline=True)
        candidates = started["dependency_candidates"]
        self.assertEqual(2, len(candidates))
        draft = self.draft(context, manifest)
        covers = [next(row for row in draft["coverage"] if workspace_report.location(row) == workspace_report.location(change["root"]))
                  for change in manifest["boundary_changes"]]
        pending = [{"id": f"Q-{index:03}", "title": "套件相容性", "reason": "目前離線。", "owner": "開發",
                    "missing_evidence": "上游版本說明", "verification": "連線後核對版本說明。",
                    "dependency_candidate_id": row["id"], "related_changes": row["related_changes"]}
                   for index, row in enumerate(candidates, 1)]
        reviews = [{"candidate_id": row["id"], "status": "pending", "reason": "目前離線。"} for row in candidates]
        original = coordinator.file_digest(context / "draft.json")
        author = {"op": "author", "expected_draft_sha256": original,
                  "updates": {"summary": "已確認待查項目。", "dependency_reviews": reviews,
                              "coverage": [{"change_id": change["id"], "status": "reviewed", "evidence": coverage["evidence"]}
                                           for change, coverage in zip(manifest["boundary_changes"], covers)]},
                  "checkpoint": {"completed_operation_ids": [], "unread_evidence": [],
                                 "open_questions": ["Q-001", "Q-002"], "next_action": "補讀上游版本說明。"}}
        for label, wrong, message in (
            ("same-candidate", [pending[0], {**pending[0], "id": "Q-002"}], "unique captured dependency candidate"),
            ("ordinary-duplicate", [{key: value for key, value in row.items() if key != "dependency_candidate_id"}
                                    for row in pending], "duplicate pending confirmation"),
            ("unrelated-change", [pending[0], {**pending[1], "related_changes": pending[0]["related_changes"]}],
             "must cite the dependency candidate's change"),
        ):
            with self.subTest(case=label):
                rejected = {**author, "id": label, "updates": {**author["updates"], "pending_confirmations": wrong}}
                result = review_flow.step(runtime, identifier, [rejected])
                self.assertFalse(result["complete"])
                self.assertIn(message, result["error"])
                self.assertEqual(original, coordinator.file_digest(context / "draft.json"))
        approved = {**author, "id": "both-pending", "updates": {**author["updates"], "pending_confirmations": pending}}
        applied = review_flow.step(runtime, identifier, [approved])
        self.assertTrue(applied["complete"], applied)
        self.assertEqual(["Q-001", "Q-002"], review_checkpoint.load(context)["open_questions"])
        checked, _ = review_flow.check(runtime, identifier)
        self.assertEqual([], checked["errors"])
        self.assertEqual("待人工確認", checked["expected_outcome"]["review_status"], checked["blocking_gaps"])
        published, _ = review_flow.finish(runtime, identifier)
        self.assertEqual("待人工確認", published["review_outcome"]["review_status"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        for row in candidates:
            self.assertIn(row["id"], report)
        self.assertIn("Q-002", report)

    def test_upstream_dependency_finding_publishes_project_and_ci_evidence(self):
        git(self.repo, "switch", "main")
        self.commit("from starlette.applications import Starlette\n"
                    "from starlette.testclient import TestClient\n\n"
                    "def test_client():\n    TestClient(Starlette())\n", "tests/test_api.py")
        self.commit("stages: [test, deploy]\n"
                    "test:\n  stage: test\n  script:\n"
                    "    - python -m pip install -r requirements.txt pytest\n"
                    "    - python -m pytest tests/\n"
                    "deploy:\n  stage: deploy\n  needs: [test]\n  script: echo deploy\n", ".gitlab-ci.yml")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        self.chapter("httpx==0.27.2\nstarlette==0.36.3\n",
                     "httpx==0.28.0\nstarlette==0.36.3\n", "requirements.txt")

        started, context, runtime, identifier, manifest = self.start()
        self.assertFalse(started["no_fetch"])
        candidate, = started["dependency_candidates"]
        self.assertEqual(("httpx", "0.27.2", "0.28.0"),
                         (candidate["package"], candidate["before"]["version"], candidate["after"]["version"]))
        upstream = "https://github.com/encode/httpx/releases/tag/0.28.0"
        repo = workspace.repository(manifest, manifest["selected_repo"])
        pipeline = workspace.fixed_bytes(context, repo, "merge-preview", ".gitlab-ci.yml", api)
        self.assertIn(b"needs: [test]", pipeline)
        citations = [
            {"repo": repo["id"], "source": "merge-preview", "ref": repo["sources"]["merge-preview"]["ref"],
             "path": path, "line_start": start, "line_end": end}
            for path, start, end in (("requirements.txt", 1, 2), ("tests/test_api.py", 1, 5), (".gitlab-ci.yml", 2, 10))
        ]
        draft = self.draft(context, manifest)
        draft["report_layout"] = "engineering-review/v1"
        draft["dependency_reviews"] = [{
            "candidate_id": candidate["id"], "status": "reviewed", "method": "upstream",
            "before_version": "0.27.2", "after_version": "0.28.0", "upstream_urls": [upstream],
            "reason": "HTTPX 移除 Starlette TestClient 仍會傳入的 app 參數。",
            "evidence": citations,
        }]
        finding = self.finding(draft)
        finding.update(title="套件升版使 CI 測試失敗", impact="部署作業依賴失敗的測試。",
                       trigger="CI 執行建立 Starlette TestClient 的測試。",
                       expected="可建立測試用戶端。", actual="已移除的 app 參數導致 TypeError。",
                       recommendation="使用相容的 Starlette 或 HTTPX 版本。",
                       evidence_summary=f"HTTPX 發布說明 {upstream}",
                       evidence=[*finding["evidence"], *citations])
        finding.update(operation_scenario="GitLab CI 安裝固定版本後執行測試。",
                       technical_trigger="Starlette 0.36.3 傳入 HTTPX 0.28.0 已移除的 app 參數。",
                       technical_explanation="HTTPX 的用戶端建構式拒絕該參數。",
                       impact_scope="測試及其下游部署作業。",
                       engineering_fix="核對套件相容性後重跑 CI 測試。")
        draft["findings"] = [finding]
        coordinator.atomic(context / "draft.json", draft)

        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(0, code, checked)
        self.assertTrue(checked["expected_outcome"]["review_complete"])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, published)
        self.assertEqual("發現具體問題", published["review_outcome"]["review_status"])
        report = Path(published["report_path"]).read_text(encoding="utf-8")
        for item in (candidate["id"], upstream, "TypeError", "tests/test_api.py", "TestClient(Starlette())",
                     ".gitlab-ci.yml:2–10", "設定值已省略"):
            self.assertIn(item, report)

    def test_dependency_inputs_gate_both_publishers(self):
        imported = nuget_project(version="[1.0.0]")
        version = '<LibraryVersion>[1.0.0]</LibraryVersion>'
        property_project = nuget_project(version, version="$(LibraryVersion)")
        lock = '<NuGetLockFilePath>$(MSBuildProjectDirectory)/pins.json</NuGetLockFilePath>'
        named_lock = '<NuGetLockFilePath>locks/$(MSBuildProjectName).json</NuGetLockFilePath>'
        processor_version = "$" + "{processor.version}"
        global_props = "global/Directory.Packages.props"
        maven_pom = "java/pom.xml"
        named_lock_path = "named/locks/App.Release.json"
        qualified_lock = "qualified-gradle/locks/runtime.lockfile"
        before = {
            "imported/App.csproj": '<Project><Import Project="Dependencies.props" /></Project>',
            "imported/Dependencies.props": imported,
            "property/App.csproj": property_project,
            "worker/Worker.csproj": nuget_project(lock),
            "worker/pins.json": nuget_lock("1.0.0", "1.2.0"),
            "gradle/build.gradle.kts": 'dependencyLocking { lockFile.set(file("locks/runtime.lockfile")) }',
            "gradle/locks/runtime.lockfile": "org.demo:leaf:1.0=runtimeClasspath\n",
            "requirements.in": "library==1.0\n",
            "global/App.csproj": "<Project />",
            global_props: (
                '<Project><PropertyGroup><ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>'
                '<AnalyzerVersion>[1.0.0]</AnalyzerVersion></PropertyGroup><ItemGroup>'
                '<GlobalPackageReference Include="Example.Analyzer" Version="$(AnalyzerVersion)" />'
                '</ItemGroup></Project>'
            ),
            "named/App.Release.csproj": nuget_project(named_lock),
            named_lock_path: nuget_lock("1.0.0", "1.2.0"),
            "named/packages.lock.json": nuget_lock("1.0.0", "1.8.0"),
            maven_pom: (
                "<project><properties><processor.version>1.0.0</processor.version></properties>"
                "<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId>"
                "<configuration><annotationProcessorPaths><path><groupId>org.demo</groupId>"
                f"<artifactId>processor</artifactId><version>{processor_version}</version></path>"
                "</annotationProcessorPaths></configuration></plugin></plugins></build></project>"
            ),
            "qualified-gradle/build.gradle": (
                "dependencyLocking { lockAllConfigurations(); lockFile = project.file('locks/runtime.lockfile') }"
            ),
            qualified_lock: "org.demo:leaf:1.0=runtimeClasspath\n",
        }
        after = {
            "imported/Dependencies.props": imported.replace("[1.0.0]", "[2.0.0]"),
            "property/App.csproj": property_project.replace("[1.0.0]", "[2.0.0]"),
            "worker/pins.json": nuget_lock("1.0.0", "1.3.0"),
            "gradle/locks/runtime.lockfile": "org.demo:leaf:2.0=runtimeClasspath\n",
            "requirements.in": "library==2.0\n",
            global_props: before[global_props].replace("1.0.0", "2.0.0"),
            named_lock_path: nuget_lock("1.0.0", "1.3.0"),
            "named/packages.lock.json": nuget_lock("1.0.0", "1.9.0"),
            maven_pom: before[maven_pom].replace("1.0.0", "2.0.0"),
            qualified_lock: "org.demo:leaf:2.0=runtimeClasspath\n",
        }
        file_packages = {"global/App.csproj": "Example.Analyzer", maven_pom: "org.demo:processor"}

        def commit_files(files, message):
            for path, body in files.items():
                write_text(self.repo / path, body)
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-m", message)

        git(self.repo, "switch", "main")
        commit_files(before, "initial dependency inputs")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        commit_files(after, "change active dependency inputs")

        def completed_draft(context, manifest):
            draft = self.draft(context, manifest)
            repo = workspace.repository(manifest, manifest["selected_repo"])
            ref = repo["sources"]["merge-preview"]["ref"]
            draft["report_layout"] = "engineering-review/v1"
            draft["dependency_reviews"] = []
            for candidate in manifest["dependency_candidates"]:
                reviewed = {"candidate_id": candidate["id"], "status": "reviewed", "method": "local",
                            "reason": "已核對固定版本。",
                            "evidence": [{"repo": repo["id"], "source": "merge-preview", "ref": ref,
                                          "path": candidate["paths"][0], "line_start": 1, "line_end": 1}]}
                if candidate["kind"] == "file":
                    reviewed["package_changes"] = [{"package": file_packages[candidate["target"]],
                                                    "before_version": "1.0.0", "after_version": "2.0.0",
                                                    "reason": "已從固定宣告確認版本異動。"}]
                elif candidate["ecosystem"] == "python":
                    reviewed.update(before_version=candidate["before"]["version"], after_version=candidate["after"]["version"])
                draft["dependency_reviews"].append(reviewed)
            return draft

        start, context, runtime, identifier, manifest = self.start(offline=True)
        manual, manual_manifest = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        candidates = start["dependency_candidates"]
        self.assertEqual(candidates, manual_manifest["dependency_candidates"])
        self.assertCountEqual([
            ("imported/App.csproj", ["imported/Dependencies.props"], "example", "1.0.0", "2.0.0"),
            ("property/App.csproj", ["property/App.csproj"], "example", "1.0.0", "2.0.0"),
            ("worker/Worker.csproj", ["worker/pins.json"], "leaf", "1.2.0", "1.3.0"),
            ("gradle/locks/runtime.lockfile", ["gradle/locks/runtime.lockfile"], "org.demo:leaf", "1.0", "2.0"),
            ("requirements.in", ["requirements.in"], "library", "1.0", "2.0"),
            ("named/App.Release.csproj", [named_lock_path], "leaf", "1.2.0", "1.3.0"),
            (qualified_lock, [qualified_lock], "org.demo:leaf", "1.0", "2.0"),
        ], [(row["target"], row["paths"], row["package"], row["before"]["version"], row["after"]["version"])
            for row in candidates if row["kind"] == "package"])
        self.assertCountEqual([("nuget", "global/App.csproj", [global_props]), ("maven", maven_pom, [maven_pom])],
                              [(row["ecosystem"], row["target"], row["paths"])
                               for row in candidates if row["kind"] == "file"])
        missing = next(row["id"] for row in candidates if row["target"] == "global/App.csproj")

        draft = completed_draft(context, manifest)
        draft_path = context / "draft.json"
        coordinator.atomic(draft_path, draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(0, code, checked)
        self.assertTrue(checked["ready_for_finish"])
        self.assertTrue(checked["expected_outcome"]["review_complete"])
        reviews = draft["dependency_reviews"]
        for index, item in enumerate(reviews):
            with self.subTest(candidate=item["candidate_id"]):
                draft["dependency_reviews"] = reviews[:index] + reviews[index + 1:]
                coordinator.atomic(draft_path, draft)
                checked, code = review_flow.check(runtime, identifier)
                self.assertEqual(3, code)
                self.assertFalse(checked["expected_outcome"]["review_complete"])
                self.assertEqual([("dependency", item["candidate_id"])],
                                 [(row["kind"], row["id"]) for row in checked["blocking_gaps"]])
        draft["dependency_reviews"] = [item for item in reviews if item["candidate_id"] != missing]
        coordinator.atomic(draft_path, draft)
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])

        manual_draft = completed_draft(manual, manual_manifest)
        manual_draft["dependency_reviews"] = [
            item for item in manual_draft["dependency_reviews"] if item["candidate_id"] != missing
        ]
        manual_path = manual / "draft.json"
        coordinator.atomic(manual_path, manual_draft)
        report = review_report.publish_report(manual, manual_path, self.root / "manual-reports")
        incomplete_report = report.read_text(encoding="utf-8")
        self.assertIn("審查未完成", incomplete_report)
        self.assertIn(f"{missing} {global_props} 尚未查核。", incomplete_report)

        manual, manual_manifest = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        manual_path = manual / "draft.json"
        coordinator.atomic(manual_path, completed_draft(manual, manual_manifest))
        report = review_report.publish_report(manual, manual_path, self.root / "manual-reports")
        self.assertIn("未發現具體問題", report.read_text(encoding="utf-8"))

        _, context, runtime, identifier, manifest = self.start(offline=True)
        coordinator.atomic(context / "draft.json", completed_draft(context, manifest))
        complete, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, complete)
        self.assertTrue(complete["review_outcome"]["review_complete"])

    def test_review_regressions_gate_both_publishers(self):
        gradle_lock = "gradle/locking/gradle-2.12.lockfile"
        pip_input = "python/deps/common.txt"
        npm_input = "npm/package-lock.json"
        maven_sources = "maven-sources/app/pom.xml"
        maven_exclusions = "maven-exclusions/pom.xml"
        nuget_assets = "nuget-assets/Directory.Build.props"
        nuget_exclude = "nuget-exclude/App.csproj"
        declarations = {"driver": "1.0.0"}

        def npm_peers(spec):
            return locked_npm(declarations, {
                "node_modules/driver": {"version": "1.0.0", "peerDependencies": {"leaf": spec}},
                "node_modules/leaf": {"version": "1.0.0"},
            })

        before = {
            "gradle/build.gradle": (
                'def scalaVersion = "2.12"\n'
                'dependencyLocking { lockAllConfigurations(); lockFile = file("$projectDir/locking/gradle-${scalaVersion}.lockfile") }'
            ),
            gradle_lock: "org.demo:leaf:1.0=runtimeClasspath\n",
            "python/requirements.txt": '-r "deps\\common.txt"\n',
            pip_input: "library==1.0\n",
            "npm/package.json": json.dumps({"dependencies": declarations}),
            npm_input: npm_peers("^1.0.0"),
            "maven-sources/pom.xml": maven_pom("parent", (
                "<packaging>pom</packaging><repositories><repository><id>origin</id>"
                "<url>${repo.url}</url></repository></repositories>"
                "<properties><repo.url>https://base.example.invalid</repo.url></properties>"
            )),
            maven_sources: maven_pom("app", (
                "<properties><repo.url>https://old.example.invalid</repo.url></properties>"
                f"<dependencies>{maven_driver()}</dependencies>"
            ), parent="parent"),
            maven_exclusions: maven_pom("app", (
                "<properties><excluded.artifact>old-leaf</excluded.artifact></properties><dependencies>"
                + maven_driver("<exclusions><exclusion><groupId>org.demo</groupId>"
                               "<artifactId>${excluded.artifact}</artifactId></exclusion></exclusions>")
                + "</dependencies>"
            )),
            "nuget-assets/App.csproj": nuget_project(metadata='ExcludeAssets="$(AssetList)"', version="[1.0.0]"),
            nuget_assets: "<Project><PropertyGroup><AssetList>none</AssetList></PropertyGroup></Project>",
            nuget_exclude: nuget_project(metadata='Exclude="Example"', version="[1.0.0]"),
        }
        after = {
            gradle_lock: "org.demo:leaf:2.0=runtimeClasspath\n",
            pip_input: "library==2.0\n",
            npm_input: npm_peers("^2.0.0"),
            maven_sources: before[maven_sources].replace("old.example.invalid", "new.example.invalid"),
            maven_exclusions: before[maven_exclusions].replace("old-leaf", "new-leaf"),
            nuget_assets: before[nuget_assets].replace(">none<", ">runtime<"),
            nuget_exclude: nuget_project(version="[1.0.0]"),
        }
        expected = {
            gradle_lock: ("gradle", "file", "org.demo:leaf", "1.0", "2.0"),
            pip_input: ("python", "package", "library", "1.0", "2.0"),
            npm_input: ("npm", "file", "leaf", "1.0.0", "1.0.0"),
            maven_sources: ("maven", "file", "org.demo:driver", "1.0", "1.0"),
            maven_exclusions: ("maven", "file", "org.demo:driver", "1.0", "1.0"),
            nuget_assets: ("nuget", "file", "example", "1.0.0", "1.0.0"),
            nuget_exclude: ("nuget", "package", "example", None, "1.0.0"),
        }
        git(self.repo, "switch", "main")
        for path, body in before.items():
            write_text(self.repo / path, body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "Add dependency declarations for review")
        git(self.repo, "switch", "feature")
        git(self.repo, "merge", "--ff-only", "main")
        for path, body in after.items():
            write_text(self.repo / path, body)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "Change seven effective dependency inputs")

        def completed_draft(context, manifest):
            draft = self.draft(context, manifest)
            repo = workspace.repository(manifest, manifest["selected_repo"])
            draft["report_layout"] = "engineering-review/v1"
            reviews = []
            for candidate in manifest["dependency_candidates"]:
                path, = candidate["paths"]
                ecosystem, kind, package, old, new = expected[path]
                self.assertEqual((ecosystem, kind), (candidate["ecosystem"], candidate["kind"]))
                self.assertEqual(["base", "merge-preview"], candidate["sources"])
                self.assertEqual({(repo["id"], "head", path)},
                                 {(change["repo"], change["source"], change["path"]) for change in candidate["related_changes"]})
                review = {
                    "candidate_id": candidate["id"], "status": "reviewed", "method": "local",
                    "reason": "已核對固定相依輸入。",
                    "evidence": [{"repo": repo["id"], "source": "merge-preview", "path": path,
                                  "ref": repo["sources"]["merge-preview"]["ref"], "line_start": 1, "line_end": 1}],
                }
                if kind == "file":
                    review["package_changes"] = [{"package": package, "before_version": old, "after_version": new,
                                                  "reason": "已確認固定相依的版本及設定。"}]
                else:
                    self.assertEqual((package, old, new), (
                        candidate["package"], (candidate["before"] or {}).get("version"), candidate["after"]["version"],
                    ))
                    if ecosystem == "python":
                        review.update(before_version=old, after_version=new)
                reviews.append(review)
            draft["dependency_reviews"] = reviews
            return draft

        started, context, runtime, identifier, manifest = self.start(offline=True)
        candidates = started["dependency_candidates"]
        self.assertCountEqual([[path] for path in expected], [row["paths"] for row in candidates])
        draft = completed_draft(context, manifest)
        draft_path = context / "draft.json"
        coordinator.atomic(draft_path, draft)
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(0, code, checked)
        self.assertTrue(checked["expected_outcome"]["review_complete"])
        coordinator.atomic(draft_path, {**draft, "dependency_reviews": []})
        checked, code = review_flow.check(runtime, identifier)
        self.assertEqual(3, code, checked)
        self.assertCountEqual([("dependency", row["id"]) for row in candidates],
                              [(row["kind"], row["id"]) for row in checked["blocking_gaps"]])
        published, code = review_flow.finish(runtime, identifier)
        self.assertEqual(0, code, published)
        self.assertFalse(published["review_outcome"]["review_complete"])

        manual, manual_manifest = self.capture("--no-fetch", workspace_root=self.repo, policy="boundary-contracts/v2")
        self.assertEqual(candidates, manual_manifest["dependency_candidates"])
        draft = completed_draft(manual, manual_manifest)
        self.assertTrue(workspace_report.validate(draft, manual_manifest, manual)["review_complete"])
        coordinator.atomic(manual / "draft.json", {**draft, "dependency_reviews": []})
        manual_report = review_report.publish_report(manual, manual / "draft.json", self.root / "manual-reports")
        for path in (Path(published["report_path"]), manual_report):
            report = path.read_text(encoding="utf-8")
            self.assertIn("審查未完成", report)
            for candidate in candidates:
                self.assertIn(f"{candidate['id']} {candidate.get('package') or candidate['paths'][0]} 尚未查核", report)

    def test_development_patch_capture_keeps_draft_for_original_helper(self):
        self.chapter("library==1.0\n", "library==2.0\n", "requirements.txt")
        _, context, runtime, identifier, manifest = self.start(offline=True)
        manifest["review_evidence_version"] = 9
        workspace.save(context, manifest)
        draft = context / "draft.json"
        original = draft.read_bytes()
        for operation in (review_flow.check, review_flow.finish):
            with self.assertRaisesRegex(ValueError, "original bound MergeReviewer helper"):
                operation(runtime, identifier)
        with self.assertRaisesRegex(ValueError, "original bound MergeReviewer helper"):
            review_flow.step(runtime, identifier, [])
        with self.assertRaisesRegex(ValueError, "original bound MergeReviewer helper"):
            review_report.publish_report(context, draft)
        self.assertEqual(original, draft.read_bytes())
