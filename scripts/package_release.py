#!/usr/bin/env python3
"""Build an installable versioned archive for the Merge Reviewer skill."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
ARCHIVE_ROOT = "merge-reviewer"
TEXT_SUFFIXES = {".md", ".py", ".yaml", ".yml", ".json", ".txt", ".toml", ".cs", ".ps1"}


def canonical_bytes(path: Path) -> bytes:
    raw = path.read_bytes()
    return raw.replace(b"\r\n", b"\n") if path.name == "VERSION" or path.suffix.lower() in TEXT_SUFFIXES else raw


class ReleasePackageError(ValueError):
    """Raised when a release package cannot be built safely."""


def _read_version_payload(version_file: Path) -> tuple[str, bytes]:
    try:
        payload = canonical_bytes(version_file)
        version = payload.decode("utf-8").strip()
    except (OSError, UnicodeError) as error:
        raise ReleasePackageError(f"unable to read version file: {version_file}") from error

    if not SEMVER.fullmatch(version):
        raise ReleasePackageError(
            f"version must be valid SemVer in X.Y.Z form: {version!r}"
        )
    return version, payload


def read_version(version_file: Path) -> str:
    return _read_version_payload(version_file)[0]


def build_release(
    *,
    tag: str,
    skill_dir: Path,
    output_dir: Path,
    version_file: Path | None = None,
) -> Path:
    if not skill_dir.is_dir():
        raise ReleasePackageError(f"skill directory does not exist: {skill_dir}")
    packaged_version = skill_dir / "VERSION"
    version, version_payload = _read_version_payload(packaged_version)
    if version_file is not None and version_file != packaged_version:
        requested_version = read_version(version_file)
        if requested_version != version:
            raise ReleasePackageError(f"requested version {requested_version!r} does not match skill VERSION {version!r}")
    expected_tag = f"v{version}"
    if tag != expected_tag:
        raise ReleasePackageError(
            f"tag {tag!r} does not match version {version!r}; expected {expected_tag!r}"
        )

    files = sorted(
        path
        for path in skill_dir.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"
    )
    if packaged_version not in files:
        raise ReleasePackageError(f"skill VERSION is missing from archive inputs: {packaged_version}")

    output_dir.mkdir(parents=True, exist_ok=True)
    archive_path = output_dir / f"merge-reviewer-{version}.zip"
    staging = NamedTemporaryFile(dir=output_dir, prefix=".merge-reviewer-", suffix=".tmp", delete=False)
    staged_path = Path(staging.name)
    try:
        with staging, ZipFile(staging, "w") as archive:
            for path in files:
                relative_path = path.relative_to(skill_dir).as_posix()
                info = ZipInfo(f"{ARCHIVE_ROOT}/{relative_path}", (1980, 1, 1, 0, 0, 0))
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                payload = version_payload if path == packaged_version else canonical_bytes(path)
                archive.writestr(info, payload, compress_type=ZIP_DEFLATED, compresslevel=9)
        staged_path.replace(archive_path)
    finally:
        staged_path.unlink(missing_ok=True)
    return archive_path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="release tag, for example v0.1.0")
    parser.add_argument(
        "--version-file",
        type=Path,
        help="optional version assertion that must match VERSION in --skill-dir",
    )
    parser.add_argument(
        "--skill-dir",
        type=Path,
        default=Path("skills/merge-reviewer"),
    )
    parser.add_argument("--output-dir", type=Path, default=Path("dist"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        archive_path = build_release(
            tag=args.tag,
            version_file=args.version_file,
            skill_dir=args.skill_dir,
            output_dir=args.output_dir,
        )
    except ReleasePackageError as error:
        print(f"release-package: {error}", file=sys.stderr)
        return 2

    print(archive_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
