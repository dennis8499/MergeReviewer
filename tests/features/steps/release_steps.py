from __future__ import annotations

import tempfile
from pathlib import Path
from zipfile import ZipFile

from behave import given, then, when
from tests.support import run_python, write_text


SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "package_release.py"


def build_fixture(context, version: str) -> None:
    context.temporary_directory = tempfile.TemporaryDirectory(prefix="merge-reviewer-release-feature-")
    context.root = Path(context.temporary_directory.name)
    context.skill = context.root / "skill"
    context.output = context.root / "dist"
    write_text(context.skill / "SKILL.md", "---\nname: merge-reviewer\n---\n")
    write_text(context.skill / "VERSION", f"{version}\n")
    write_text(context.skill / "agents" / "openai.yaml", "interface:\n")
    write_text(context.skill / "references" / "review-rules.md", "# Rules\n")
    write_text(context.skill / "scripts" / "git_review_context.py", "print('ok')\n")
    write_text(context.skill / "scripts" / "review_report.py", "print('report')\n")
    write_text(context.root / "tests" / "test_should_not_ship.py", "not packaged\n")


@given('a release fixture with version "{version}"')
def step_release_fixture(context, version: str) -> None:
    build_fixture(context, version)


@when('I build a release package for tag "{tag}"')
def step_build_release(context, tag: str) -> None:
    context.package_result = run_python(
        SCRIPT,
        "--tag", tag,
        "--version-file", str(context.skill / "VERSION"),
        "--skill-dir", str(context.skill),
        "--output-dir", str(context.output),
    )
    context.package_path = Path(context.package_result.stdout.strip()) if context.package_result.returncode == 0 else None


@when('I try to build a release package for tag "{tag}"')
def step_try_build_release(context, tag: str) -> None:
    context.package_result = run_python(
        SCRIPT,
        "--tag", tag,
        "--version-file", str(context.skill / "VERSION"),
        "--skill-dir", str(context.skill),
        "--output-dir", str(context.output),
    )
    context.package_path = Path(context.package_result.stdout.strip()) if context.package_result.returncode == 0 else None


@then("the release package is created")
def step_package_created(context) -> None:
    assert context.package_path.exists()


@then("release packaging fails with a version mismatch")
def step_version_mismatch(context) -> None:
    assert context.package_path is None
    assert context.package_result.returncode != 0
    assert "does not match" in context.package_result.stderr


@then("no release package is created")
def step_no_release_package(context) -> None:
    assert not context.output.exists()


def archive_names(context) -> set[str]:
    with ZipFile(context.package_path) as archive:
        return set(archive.namelist())


@then('the package root is "{root}"')
def step_package_root(context, root: str) -> None:
    assert all(name == root or name.startswith(f"{root}/") for name in archive_names(context))


@then('the package contains "SKILL.md", "VERSION", "agents/openai.yaml", "references/review-rules.md", "scripts/git_review_context.py", and "scripts/review_report.py"')
def step_package_contains_skill_files(context) -> None:
    names = archive_names(context)
    for relative_path in (
        "SKILL.md",
        "VERSION",
        "agents/openai.yaml",
        "references/review-rules.md",
        "scripts/git_review_context.py",
        "scripts/review_report.py",
    ):
        assert f"merge-reviewer/{relative_path}" in names


@then('the package excludes "{relative_path}"')
def step_package_excludes(context, relative_path: str) -> None:
    assert f"merge-reviewer/{relative_path}" not in archive_names(context)
