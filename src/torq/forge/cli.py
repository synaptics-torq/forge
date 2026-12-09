from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any


from ._common import (
    DEFAULT_CACHE_DIR, REPO_ROOT, ComponentError, _dependency_parts, _file_hash,
    _human_size, _is_name, _run,
    _write_json_output, logger,
)
from .project import Project
from .remote_cache import RemoteCache, RemoteLocation, _configured_cache_settings, _remote_location


def _add_options(
    parser: argparse.ArgumentParser, *, include_commit: bool = True
) -> None:
    """Adds the options shared by repository subcommands."""
    if include_commit:
        parser.add_argument(
            "--commit",
            default="HEAD",
            help="Root repository commit to build (default: HEAD)",
        )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help=f"Local cache directory (default: {DEFAULT_CACHE_DIR})",
    )
    parser.add_argument(
        "--parameters",
        type=Path,
        help="JSON mapping of component names to environment variables included in source hashes",
    )


def _read_parameters(path: Path | None) -> dict[str, dict[str, str]] | None:
    if path is None:
        return None
    try:
        parameters = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise ComponentError(f"Unable to read build parameters {path}: {error}") from error
    if not isinstance(parameters, dict):
        raise ComponentError(f"Build parameters in {path} must be a JSON object")
    return parameters


def _read_manifest(value: str) -> dict[str, Any]:
    try:
        text = (
            value if value.lstrip().startswith("{")
            else Path(value.removeprefix("@")).read_text(encoding="utf-8")
        )
        manifest = json.loads(text)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ComponentError(f"Unable to read manifest: {error}") from error
    if not isinstance(manifest, dict):
        raise ComponentError("The manifest must be a JSON object")
    return manifest


def _manifest_entry(manifest: dict[str, Any], name: str, artifact_type: str) -> dict[str, Any]:
    if not _is_name(name):
        raise ComponentError(f"Invalid component name: {name}")
    entry = manifest.get(name)
    if not isinstance(entry, dict) or entry.get("hit") is not True:
        raise ComponentError(f"Component {name} is not available in the manifest")
    if entry.get("artifact_type") != artifact_type:
        raise ComponentError(f"Component {name} is not a {artifact_type} in the manifest")
    return entry


def _manifest_references(
    manifest: dict[str, Any], reference: str | None, artifact_type: str | None = None,
) -> list[str]:
    if reference is not None:
        return [reference]
    references = []
    for name, entry in manifest.items():
        if not isinstance(entry, dict):
            raise ComponentError(f"Component {name}: invalid manifest entry")
        if entry.get("hit") is not True:
            if artifact_type is None:
                raise ComponentError(f"Component {name} is not available in the manifest")
            continue
        if artifact_type is not None and entry.get("artifact_type") != artifact_type:
            continue
        hashes = entry.get("artifact_hashes")
        if not isinstance(hashes, dict) or not hashes:
            raise ComponentError(f"Component {name}: invalid artifact hashes in manifest")
        references.extend(
            f"{name}:{artifact}" if entry.get("named_artifacts") else name
            for artifact in hashes
        )
    if not references:
        raise ComponentError("No matching artifacts in the manifest")
    if artifact_type is not None and len(references) != 1:
        raise ComponentError("Multiple matching artifacts; select one using COMPONENT[:ARTIFACT]")
    return references


def _archive_locations(
    reference: str, manifest: dict[str, Any],
) -> tuple[str, str, list[RemoteLocation]]:
    name, artifact = _dependency_parts(reference)
    if not _is_name(artifact) or (
        ":" in reference and (reference.count(":") != 1 or reference.endswith(":"))
    ):
        raise ComponentError(f"Invalid artifact reference: {reference}")
    entry = _manifest_entry(manifest, name, "archive")
    named = entry.get("named_artifacts")
    if not isinstance(named, bool):
        raise ComponentError(f"Component {name}: invalid artifact declaration in manifest")
    if named and ":" not in reference:
        raise ComponentError(f"Component {name}: select an artifact using component:artifact")
    if not named and artifact != name:
        raise ComponentError(f"Component {name}: unknown artifact {artifact}")
    hashes = entry.get("artifact_hashes")
    artifact_hash = hashes.get(artifact) if isinstance(hashes, dict) else None
    if not isinstance(artifact_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_hash):
        raise ComponentError(f"Component {name}: invalid or missing hash for artifact {artifact}")
    locations = entry.get("archive_locations")
    urls = locations.get(artifact) if isinstance(locations, dict) else None
    if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
        raise ComponentError(f"Component {name}: invalid archive locations for {artifact}")
    if not urls:
        raise ComponentError(f"Component {name}: no remote archive available for {artifact}")

    key = f"artifacts/{name}/{artifact_hash}"
    remote_locations = []
    for url in urls:
        suffix = f"/{key}"
        if not url.endswith(suffix):
            raise ComponentError(f"Invalid archive location: {url}")
        try:
            remote_locations.append(_remote_location("ro:" + url[:-len(suffix)], kind="s3"))
        except argparse.ArgumentTypeError as error:
            raise ComponentError(f"Invalid archive location: {url}") from error

    return artifact_hash, key, remote_locations


def _manifest_cache(directory: Path) -> RemoteCache:
    _, _, credentials, _ = _configured_cache_settings()
    return RemoteCache(directory, [], [], lambda _: False, aws_credentials=credentials)


def _download_archive(reference: str, manifest: dict[str, Any], output: Path) -> None:
    artifact_hash, key, remote_locations = _archive_locations(reference, manifest)
    cache = _manifest_cache(output.parent)
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as temporary:
            downloaded = Path(temporary.name)
        try:
            for location in remote_locations:
                if cache._download(location, key, downloaded):
                    if _file_hash(downloaded) != artifact_hash:
                        raise ComponentError(f"Cached artifact hash mismatch: {location.location}")
                    os.replace(downloaded, output)
                    return
            raise ComponentError(f"Remote archive is no longer available for {reference}")
        finally:
            downloaded.unlink(missing_ok=True)
    except OSError as error:
        raise ComponentError(f"Unable to write archive {output}: {error}") from error


def _manifest_image(manifest: dict[str, Any], name: str) -> str:
    entry = _manifest_entry(manifest, name, "docker_image")
    image = entry.get("image")
    if not isinstance(image, str) or not image:
        raise ComponentError(f"Component {name}: no remote Docker image in the manifest")
    repository, separator, tag = image.rpartition(":")
    try:
        _remote_location("ro:" + repository, kind="ecr")
    except argparse.ArgumentTypeError as error:
        raise ComponentError(f"Component {name}: invalid remote Docker image: {image}") from error
    if not separator or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        raise ComponentError(f"Component {name}: invalid remote Docker image: {image}")
    return image


def _manifest_sizes(manifest: dict[str, Any], reference: str | None) -> dict[str, int]:
    cache = _manifest_cache(DEFAULT_CACHE_DIR)
    sizes = {}
    for selected in _manifest_references(manifest, reference):
        name, artifact = _dependency_parts(selected)
        entry = manifest.get(name)
        if not isinstance(entry, dict):
            raise ComponentError(f"Component {name} is not available in the manifest")
        if entry.get("artifact_type") == "docker_image":
            if selected not in (name, f"{name}:{name}"):
                raise ComponentError(f"Component {name}: unknown artifact {artifact}")
            image = _manifest_image(manifest, name)
            repository, _, tag = image.rpartition(":")
            location = _remote_location("ro:" + repository, kind="ecr")
            size = cache.image_size_at(location, tag)
            if size is None:
                raise ComponentError(f"Remote Docker image is no longer available for {name}")
            sizes[name] = size
        else:
            hashes = entry.get("artifact_hashes")
            if ":" not in selected and entry.get("named_artifacts") is True:
                if not isinstance(hashes, dict) or not hashes:
                    raise ComponentError(f"Component {name}: invalid artifact hashes in manifest")
                references = [f"{name}:{artifact}" for artifact in hashes]
            else:
                references = [selected]
            for archive in references:
                _, key, locations = _archive_locations(archive, manifest)
                for location in locations:
                    size = cache._s3_object_size(location, key)
                    if size is not None:
                        label = archive if entry["named_artifacts"] else name
                        sizes[label] = size
                        break
                else:
                    raise ComponentError(f"Remote archive is no longer available for {archive}")
    return sizes


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parses the command line."""
    parser = argparse.ArgumentParser(
        description="Build repository components with local and optional S3/ECR caches.",
        epilog=(
            "Caches default to TORQ_FORGE_CONFIG or ~/.config/torq-forge/config.yml. "
            "Commands use the selected commit. Builds reject a dirty checkout unless "
            "--ignore-dirty is set."
        ),
    )
    parser.add_argument("--verbose", action="store_true", help="Enable info logging")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging with timings")
    parser.add_argument(
        "-i", "--ignore-dirty", action="store_true",
        help="Allow building with a dirty working tree",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    for action, description in (
        ("download-archive", "Download a recorded archive without a checkout"),
        ("get-artifact-size", "Query recorded remote artifact sizes without downloading"),
        ("get-docker-image", "Print the recorded remote Docker image reference"),
    ):
        action_parser = subparsers.add_parser(action, help=description)
        action_parser.add_argument(
            "--artifact-manifest", required=True, metavar="FILE",
            help="Artifact manifest file produced by build or check",
        )
        action_parser.add_argument(
            "component", nargs="?", help="Component or component:artifact selector",
        )
        if action == "download-archive":
            action_parser.add_argument("--output", required=True, type=Path, help="Destination file")
        elif action == "get-artifact-size":
            action_parser.add_argument(
                "-H", "--human-readable", action="store_true",
                help="Print sizes with binary units instead of bytes",
            )
    list_parser = subparsers.add_parser("list", help="List components at a commit")
    _add_options(list_parser)

    check_parser = subparsers.add_parser(
        "check-components",
        help="Validate all component manifests and declared source paths",
        description=(
            "Check every manifest's format, declared source paths (including Dockerfiles "
            "and submodules), and dependency artifact references at --commit (default: "
            "HEAD). Report all errors and exit nonzero if any component is invalid. "
            "Does not build or consult artifact caches; uncommitted changes are ignored."
        ),
    )
    _add_options(check_parser)

    compare_parser = subparsers.add_parser(
        "compare",
        help="Compare component sources and cached dependency output hashes between commits",
        description=(
            "Report changed declared source paths (including each component's build "
            "directory) and direct dependency source/output changes. Use cached source "
            "IDs and local or remote metadata; never build, download artifacts, or pull "
            "images. Missing output hashes are reported as unknown."
        ),
    )
    _add_options(compare_parser, include_commit=False)
    compare_parser.add_argument("old_commit", help="Root repository commit to compare from")
    compare_parser.add_argument("new_commit", help="Root repository commit to compare to")

    for action, description in (
        ("build", "Build components and their dependencies in a reusable cached worktree"),
        ("check", "Check whether components and dependencies are cached"),
        ("check-credentials", "Check access to configured remote caches"),
    ):
        action_parser = subparsers.add_parser(action, help=description)
        _add_options(action_parser)
        if action == "check-credentials":
            action_parser.description = (
                "Check read-only access to every configured S3 bucket and ECR registry. "
                "Does not upload cache data or perform Docker login."
            )
        if action == "check":
            action_parser.description = (
                "Print hit/miss status to stdout and miss reasons to stderr. "
                "Sources, dependencies, and parameters are compared with the most "
                "recent local cache entry containing input details. Older entries "
                "and cold caches report an unknown reason."
            )
            action_parser.description += " Cache misses do not set a failure exit code."
            action_parser.add_argument(
                "--pretty-summary",
                type=Path,
                metavar="PATH",
                help=(
                    "Write a Markdown Mermaid dependency graph with colored hit/miss "
                    "labels for all requested components and transitive dependencies to PATH"
                ),
            )
        if action in ("build", "check"):
            action_parser.add_argument(
                "--artifact-manifest",
                type=Path,
                metavar="PATH",
                help="Write component hit status, hashes and remote artifact locations to PATH",
            )
        if action != "check-credentials":
            action_parser.add_argument(
                "components",
                nargs="+",
                help="Component name(s)",
            )

    return parser.parse_args(argv)


def _check_workingtree() -> None:
    """
    Checks whether the working tree is clean. Exits with an error if it is not.
    """
    status = _run(
        [
            "git",
            "--no-pager",
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "--branch",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ],
        cwd=REPO_ROOT,
    )

    if "\n" not in status:
        return

    logger.error(
        "Working tree is not clean.\n"
        "Git status (?? marks untracked files):\n%s",
        status,
    )
    sys.exit(1)


def main(argv: list[str] | None = None) -> int:
    """Runs the command-line tool and returns its exit code."""
    args = _parse_args(argv)
    log_level = (
        logging.DEBUG
        if args.debug
        else logging.INFO if args.verbose or args.action == "build" else logging.WARNING
    )
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s: %(levelname)s: %(message)s",
    )
    logging.getLogger().setLevel(logging.WARNING)
    logger.setLevel(log_level)
    try:
        if args.action in ("download-archive", "get-artifact-size", "get-docker-image"):
            manifest = _read_manifest(args.artifact_manifest)
            if args.action == "get-artifact-size":
                for label, size in _manifest_sizes(manifest, args.component).items():
                    print(f"{label}\t{_human_size(size) if args.human_readable else size}")
            else:
                artifact_type = "archive" if args.action == "download-archive" else "docker_image"
                reference, = _manifest_references(manifest, args.component, artifact_type)
                if args.action == "download-archive":
                    _download_archive(reference, manifest, args.output)
                    print(args.output.resolve())
                else:
                    print(_manifest_image(manifest, reference))
            return 0
        s3_caches, ecr_caches, aws_credentials, sccache_environment = (
            _configured_cache_settings()
        )
        if args.action == "build" and not args.ignore_dirty:
            _check_workingtree()

        project = Project(
            REPO_ROOT, args.cache_dir,
            args.old_commit if args.action == "compare" else args.commit,
            s3_caches=s3_caches, ecr_caches=ecr_caches,
            parameters=_read_parameters(args.parameters),
            # Queries only check ECR for Docker images; builds still need them locally.
            pull_images=args.action not in ("check", "compare"),
            aws_credentials=aws_credentials,
            sccache_environment=sccache_environment,
        )
        if args.action == "compare":
            other = Project(
                REPO_ROOT, args.cache_dir, args.new_commit,
                s3_caches=s3_caches, ecr_caches=ecr_caches,
                parameters=project.parameters, pull_images=False,
                aws_credentials=aws_credentials,
                sccache_environment=sccache_environment,
            )
            project.compare(other)
        elif args.action == "list":
            print("\n".join(project.component_names()))
        elif args.action == "check-components":
            results = project.check()
            invalid = 0
            for name, errors in results.items():
                print(f"{name}: {'invalid' if errors else 'valid'}")
                if errors:
                    invalid += 1
                    for error in errors:
                        print(f"Error: {name}: {error}", file=sys.stderr)
            print(
                f"Checked {len(results)} component manifest(s): "
                f"{len(results) - invalid} valid, {invalid} invalid"
            )
            return 1 if invalid else 0
        elif args.action == "build":
            if args.artifact_manifest:
                results = project.resolve_manifest(args.components, build=True)
                _write_json_output(args.artifact_manifest, {
                    name: {"hit": False} if result is None else project.describe(result)
                    for name, result in results.items()
                })
                print(
                    f"Build complete: {len(results)} component(s) "
                    f"({', '.join(results)}); artifact manifest written to {args.artifact_manifest}"
                )
                return 0
            built = project.build(args.components)
            for name, result in built.items():
                for artifact in result.component.artifact_names:
                    label = f"{name}:{artifact}" if result.component.named_artifacts else name
                    print(f"{label}\t{result.source_hash}\t{result.artifact_hashes[artifact]}")
        elif args.action == "check":
            if args.artifact_manifest:
                results = project.resolve_manifest(
                    args.components, build=False, pretty_summary=args.pretty_summary,
                )
                output = {
                    name: {"hit": False} if result is None else project.describe(result)
                    for name, result in results.items()
                }
                _write_json_output(args.artifact_manifest, output)
                hits = sum(result is not None for result in results.values())
                misses = len(results) - hits
                print(
                    f"Cache check complete: {hits} hit(s), {misses} miss(es) "
                    f"across {len(results)} component(s); artifact manifest written to "
                    f"{args.artifact_manifest}"
                )
                for name, result in results.items():
                    print(f"{name}: {'hit' if result is not None else 'miss'}")
            else:
                results = project.check_caches(
                    args.components, pretty_summary=args.pretty_summary,
                )
                for name, result in results.items():
                    print(f"{name}\t{'hit' if result is not None else 'miss'}")
            return 0
        elif args.action == "check-credentials":
            if not isinstance(project.cache, RemoteCache):
                print("No remote caches configured.")
                return 0
            results = project.cache.check_credentials()
            invalid = 0
            for location, error in results:
                print(f"{location}: {'invalid' if error is not None else 'valid'}")
                if error is not None:
                    invalid += 1
                    print(f"Error: {location}: {error}", file=sys.stderr)
            print(
                f"Checked {len(results)} remote cache location(s): "
                f"{len(results) - invalid} valid, {invalid} invalid"
            )
            return 1 if invalid else 0
    except ComponentError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0
