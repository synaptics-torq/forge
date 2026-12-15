from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO


from ._common import (
    ArtifactHash, ComponentError, CONTAINER_BUILD_SCRIPT, CONTAINER_SCRATCH_DIR,
    CONTAINER_WORKTREE, SCCACHE_BUILD_SCRIPT, SourceHash, _dependency_parts, _file_hash,
    _image_config_digest, _is_name, _local_image_tag, _run, _terminal_status, _timed,
    _validate_relative_path, logger,
)
from .cache import LocalCache
from .component import Component
from .git_objects import GitObjects
from .remote_cache import RemoteCache, RemoteLocation, _sccache_environment


@dataclass(frozen=True)
class ResolvedComponent:
    component: Component
    source_hash: SourceHash
    artifact_hashes: dict[str, ArtifactHash]

    @property
    def artifact_hash(self) -> ArtifactHash:
        """Returns the hash of a component's sole output."""
        if len(self.artifact_hashes) != 1:
            raise ComponentError(f"Component {self.component.name} has multiple artifacts")
        return next(iter(self.artifact_hashes.values()))


class Project:
    def __init__(
        self, repo_root: Path, cache_dir: Path, commit: str, *,
        s3_caches: list[RemoteLocation] | None = None,
        ecr_caches: list[RemoteLocation] | None = None,
        parameters: dict[str, dict[str, str]] | None = None,
        pull_images: bool = True,
        aws_credentials: dict[str, str] | None = None,
        sccache_environment: dict[str, str] | None = None,
    ):
        """Binds the project to a repository, cache directory and pinned root commit."""
        self.repo_root = repo_root
        self.sccache_environment = _sccache_environment(
            {} if sccache_environment is None else sccache_environment
        )
        self.aws_credentials = aws_credentials
        self.parameters = {} if parameters is None else parameters
        if not isinstance(self.parameters, dict):
            raise ComponentError("Build parameters must be a JSON object")
        for name, values in self.parameters.items():
            if not _is_name(name) or not isinstance(values, dict) or not all(
                isinstance(key, str)
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                and not key.startswith("TORQ_COMPONENT")
                and isinstance(value, str)
                for key, value in values.items()
            ):
                raise ComponentError("Build parameters must map component names to string environment variables")
        self.cache = LocalCache(cache_dir)
        if ecr_caches and not s3_caches:
            raise ComponentError("ECR caches require an S3 cache for metadata")
        if s3_caches or ecr_caches:
            self.cache = RemoteCache(
                cache_dir, s3_caches or [], ecr_caches or [], self._docker_image_exists,
                pull_images, aws_credentials,
            )
        self.pull_images = pull_images
        self.git_cache_dir = cache_dir / "git"
        self.objects = GitObjects.local(repo_root)
        self.commit = _run(
            ["git", "rev-parse", "--verify", f"{commit}^{{commit}}"],
            cwd=repo_root,
        )
        if self.parameters:
            unknown = self.parameters.keys() - set(self.component_names())
            if unknown:
                raise ComponentError(f"Unknown components in build parameters: {sorted(unknown)}")

    def component(self, name: str) -> Component:
        """Loads the named component at the pinned commit."""
        return Component(self, name)

    def component_names(self) -> list[str]:
        """Lists the components defined at the pinned commit."""
        return _run(
            [
                "git",
                "ls-tree",
                "-d",
                "--name-only",
                f"{self.commit}:build/components",
            ],
            cwd=self.repo_root,
        ).splitlines()

    @property
    def _requires_local_image(self) -> bool:
        """Whether a cached Docker image must be in the daemon to count as a hit.

        Without pulling, a remote cache lookup already confirmed the image is in ECR.
        """
        return self.pull_images or not isinstance(self.cache, RemoteCache)

    def _docker_image_exists(self, artifact_hash: ArtifactHash) -> bool:
        """Checks whether the image identified by a cached hash is in the daemon."""
        try:
            _run(["docker", "image", "inspect", "--format={{.Id}}", _local_image_tag(artifact_hash)])
        except ComponentError:
            return False
        return True

    def source_hash(
        self, component: Component, dependency_hashes: dict[str, ArtifactHash]
    ) -> SourceHash:
        """Hashes the source object IDs and the dependency artifact hashes."""
        payload = self.source_inputs(component, dependency_hashes)
        source_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self.cache.store_source_hash(component, source_hash)
        return source_hash

    def source_inputs(
        self, component: Component, dependency_hashes: dict[str, ArtifactHash]
    ) -> dict[str, object]:
        """Collects the inputs hashed into the source ID."""
        object_ids = [
            [path, self._source_object_id(component, path)]
            for path in sorted({component.path, *component.sources})
        ]
        payload: dict[str, object] = {
            "component": component.name,
            "inputs": object_ids,
            "dependencies": [
                [reference, value] for reference, value in sorted(dependency_hashes.items())
            ],
        }
        if not component.runner:
            payload["docker_inputs"] = "declared-only-v1"
        if component.submodules:
            payload["submodule_checkout"] = "explicit"
        if component.parameters:
            payload["parameters"] = component.parameters
        return payload

    def source_parameters(self, component: Component) -> dict[str, dict[str, str]]:
        """Collects parameter overrides affecting this component without resolving artifacts."""
        if not self.parameters:
            return {}
        parameters: dict[str, dict[str, str]] = {}
        seen: set[str] = set()
        pending = [component]
        while pending:
            current = pending.pop()
            if current.name in seen:
                continue
            seen.add(current.name)
            if current.parameters:
                parameters[current.name] = current.parameters
            for reference in current.dependencies:
                name, _ = _dependency_parts(reference)
                if name not in seen:
                    pending.append(self.component(name))
        return parameters

    def _source_object_id(self, component: Component, path: str) -> str:
        """Returns a required source's object ID, rejecting missing build inputs."""
        object_id = self._find_source_object_id(component, path)
        if object_id is None:
            raise ComponentError(
                f"Component {component.name} source path does not exist "
                f"at {self.commit}: {path}"
            )
        return object_id

    def _find_source_object_id(self, component: Component, path: str) -> str | None:
        """Walks the trees along ``path`` without checking anything out.

        Returns None if the path is absent, so historical comparisons can report it.
        Only the trees on the path (and the commits and .gitmodules of the
        traversed submodules) are read, so unrelated submodule content is never
        fetched.
        """
        objects = self.objects
        tree = repository_tree = objects.tree_of(self.commit)
        repository_start = 0
        parts = path.split("/")
        for index, part in enumerate(parts):
            prefix = "/".join(parts[: index + 1])
            entry = objects.entries(tree).get(part)
            if entry is None:
                return None
            object_type, object_id = entry
            if index == len(parts) - 1:
                # A submodule listed as a source is identified by its gitlink commit.
                return object_id
            if object_type == "commit":
                if prefix not in component.submodules:
                    raise ComponentError(
                        f"Component {component.name}: source {path} is inside "
                        f"submodule {prefix}, which is not listed in 'submodules'"
                    )
                objects = objects.submodule(
                    self.git_cache_dir,
                    repository_tree,
                    "/".join(parts[repository_start : index + 1]),
                )
                tree = repository_tree = objects.tree_of(object_id)
                repository_start = index + 1
            elif object_type == "tree":
                tree = object_id
            else:
                return None
        raise AssertionError("unreachable")

    def _dependency_component(
        self, component: Component, reference: str,
        resolved: dict[str, ResolvedComponent],
    ) -> Component:
        """Loads a dependency's producer and validates the selected artifact."""
        name, artifact = _dependency_parts(reference)
        producer = resolved[name].component if name in resolved else self.component(name)
        if producer.named_artifacts and ":" not in reference:
            raise ComponentError(
                f"Component {component.name}: dependency {reference} must select "
                "an artifact using component:artifact"
            )
        if artifact not in producer.artifact_names:
            raise ComponentError(
                f"Component {component.name}: unknown dependency artifact {reference}"
            )
        return producer

    def _resolve_dependencies(
        self,
        component: Component,
        *,
        build: bool,
        visiting: list[str],
        resolved: dict[str, ResolvedComponent],
        missing: set[str] | None = None,
        hashes_only: bool = False,
    ) -> dict[str, ArtifactHash] | None:
        """Resolves producers once and selects only the requested output hashes."""
        hashes: dict[str, ArtifactHash] = {}
        for reference in component.dependencies:
            _, artifact = _dependency_parts(reference)
            producer = self._dependency_component(component, reference, resolved)
            dependency = self._resolve(
                producer,
                build=build,
                visiting=visiting,
                resolved=resolved,
                missing=missing,
                hashes_only=hashes_only,
            )
            if dependency is None:
                if not hashes_only:
                    logger.warning(
                        "Cache miss: %s (dependency unavailable: %s)",
                        component.name, reference,
                    )
                if missing is not None:
                    missing.add(component.name)
                return None
            hashes[reference] = dependency.artifact_hashes[artifact]
        return hashes

    def _resolve(
        self,
        component: Component,
        *,
        build: bool,
        visiting: list[str],
        resolved: dict[str, ResolvedComponent],
        missing: set[str] | None = None,
        hashes_only: bool = False,
    ) -> ResolvedComponent | None:
        """Resolves a component and its dependencies depth-first."""
        name = component.name
        if name in resolved:
            return resolved[name]
        if missing is not None and name in missing:
            return None
        if name in visiting:
            cycle = " -> ".join([*visiting, name])
            raise ComponentError(f"Component dependency cycle: {cycle}")

        if hashes_only:
            source_hash = self.cache.lookup_source_hash(component)
            if source_hash is not None:
                artifact_hashes = self.cache.lookup_hashes(component, source_hash)
                if artifact_hashes is not None:
                    result = ResolvedComponent(component, source_hash, artifact_hashes)
                    resolved[name] = result
                    return result
                if missing is not None:
                    missing.add(name)
                return None
            for path in sorted({component.path, *component.sources}):
                if self._find_source_object_id(component, path) is None:
                    logger.warning(
                        "Cannot determine source hash for %s at %s: "
                        "source path does not exist: %s",
                        name, self.commit, path,
                    )
                    if missing is not None:
                        missing.add(name)
                    return None

        dependency_hashes = self._resolve_dependencies(
            component,
            build=build,
            visiting=[*visiting, name],
            resolved=resolved,
            missing=missing,
            hashes_only=hashes_only,
        )
        if dependency_hashes is None:
            if missing is not None:
                missing.add(name)
            return None

        with _timed(f"{name}: source hash and cache lookup"):
            cached_source_hash = (
                None if hashes_only else self.cache.lookup_source_hash(component)
            )
            source_hash = cached_source_hash
            if source_hash is None:
                source_hash = self.source_hash(component, dependency_hashes)
            artifact_hashes = (
                self.cache.lookup_hashes(component, source_hash)
                if hashes_only else self.cache.lookup_available(component, source_hash)
            )
        if (
            artifact_hashes is not None
            and not hashes_only
            and component.artifact_type == "docker_image"
            and not isinstance(self.cache, RemoteCache)
            and not self._docker_image_exists(artifact_hashes[name])
        ):
            logger.info("Cached Docker image is missing from the local daemon: %s", name)
            artifact_hashes = None
        if artifact_hashes is not None:
            logger.info(
                "Cache hit: %s (source %s, artifacts %s)",
                name,
                source_hash,
                artifact_hashes,
            )
            result = ResolvedComponent(component, source_hash, artifact_hashes)
            resolved[name] = result
            return result
        if not hashes_only:
            logger.warning("Cache miss: %s (source %s)", name, source_hash)
        if not build:
            if missing is not None:
                missing.add(name)
            return None
        # A rebuild may use different dependency bytes at the same root commit.
        if cached_source_hash is not None:
            source_hash = self.source_hash(component, dependency_hashes)
        artifact_hashes = self._build_component(
            component, source_hash, dependency_hashes, resolved
        )
        result = ResolvedComponent(component, source_hash, artifact_hashes)
        resolved[name] = result
        return result

    def _prepare_worktree(
        self, component: Component, worktree: Path, submodules: Iterable[str]
    ) -> None:
        """Restores the pinned source and checks out only the listed submodules."""
        logger.info(
            "Checking out commit %s for component %s in %s",
            self.commit,
            component.name,
            worktree,
        )
        _run(
            [
                "git", "checkout", "--quiet", "--detach", "--force",
                "--no-recurse-submodules", self.commit,
            ],
            cwd=worktree,
        )
        logger.info("Cleaning worktree for component %s at %s", component.name, worktree)
        _run(["git", "clean", "-ffdx", "--"], cwd=worktree)

        checked_out: list[str] = []
        for submodule in sorted(set(submodules)):
            parent = next(
                (
                    path
                    for path in reversed(checked_out)
                    if submodule.startswith(path + "/")
                ),
                "",
            )
            parent_repo = worktree / parent
            relative_path = submodule.removeprefix(parent + "/") if parent else submodule
            entry = _run(
                ["git", "--literal-pathspecs", "ls-tree", "HEAD", "--", relative_path],
                cwd=parent_repo,
            )
            if not entry.startswith("160000 commit "):
                raise ComponentError(
                    f"Component {component.name}: {submodule} is not a submodule "
                    f"of {parent or 'the root repository'}. "
                    "List every enclosing submodule in the manifest."
                )
            logger.info(
                "Checking out submodule %s for component %s",
                submodule,
                component.name,
            )
            _run(
                [
                    "git",
                    "--literal-pathspecs",
                    "submodule",
                    "update",
                    "--init",
                    "--checkout",
                    "--force",
                    "--depth=1",
                    "--single-branch",
                    "--",
                    relative_path,
                ],
                cwd=parent_repo,
            )
            logger.info(
                "Cleaning submodule checkout %s for component %s",
                submodule,
                component.name,
            )
            _run(["git", "clean", "-ffdx", "--"], cwd=worktree / submodule)
            checked_out.append(submodule)

        # Unlike `submodule deinit`, this leaves the main checkout's config alone.
        initialized = _run(
            [
                "git", "submodule", "foreach", "--quiet", "--recursive",
                """printf '%s\\0' "$displaypath" """,
            ],
            cwd=worktree,
        ).split("\0")
        requested = set(checked_out)
        removed: set[Path] = set()
        for path in filter(None, initialized):
            checkout = Path(_validate_relative_path(path, "Submodule checkout"))
            if path in requested or any(p in removed for p in checkout.parents):
                continue
            target = worktree / checkout
            if target.resolve() != target:
                raise ComponentError(f"Unexpected symlink in submodule checkout: {target}")
            logger.info(
                "Removing unrequested submodule checkout %s for component %s",
                checkout,
                component.name,
            )
            shutil.rmtree(target)
            removed.add(checkout)

    def _source_paths(self, component: Component) -> list[str]:
        """Returns non-overlapping declared paths, including the component directory."""
        selected: list[str] = []
        for path in sorted({component.path, *component.sources}):
            if not any(path.startswith(parent + "/") for parent in selected):
                selected.append(path)
        return selected

    def _stage_sources(self, component: Component, checkout: Path, destination: Path) -> None:
        """Copies declared checkout inputs without exposing Git metadata."""
        destination.mkdir(parents=True)
        for relative in self._source_paths(component):
            source = checkout / relative
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_symlink():
                target.symlink_to(os.readlink(source))
            elif source.is_dir():
                shutil.copytree(
                    source, target, symlinks=True,
                    ignore=shutil.ignore_patterns(".git"),
                )
            elif source.is_file():
                shutil.copy2(source, target)
            else:
                raise ComponentError(
                    f"Component {component.name}: declared source is missing: {relative}"
                )

    def _load_dependencies(
        self,
        component: Component,
        dependency_hashes: dict[str, ArtifactHash],
        worktree: Path,
        resolved: dict[str, ResolvedComponent],
        *,
        dependency_root: Path | None = None,
    ) -> tuple[dict[str, str], list[Path]]:
        """Makes dependency outputs available and returns values and mounted files."""
        dependency_dir = (
            dependency_root if dependency_root is not None
            else worktree / ".component-dependencies" / component.name
        )
        dependency_dir.mkdir(parents=True, exist_ok=True)
        dependency_values: dict[str, str] = {}
        read_only_paths: list[Path] = []
        for reference, artifact_hash in dependency_hashes.items():
            dependency_component = resolved[_dependency_parts(reference)[0]].component
            if dependency_component.artifact_type == "docker_image":
                if not self._docker_image_exists(artifact_hash):
                    if (
                        not isinstance(self.cache, RemoteCache)
                        or not self.cache.pull_images
                        or not self.cache._pull_image(dependency_component, artifact_hash)
                    ):
                        raise ComponentError(
                            f"Dependency image is unavailable for {component.name}: {reference}"
                        )
                dependency_values[reference] = _local_image_tag(artifact_hash)
            else:
                dependency_artifact = self.cache.fetch_artifact(
                    dependency_component, artifact_hash
                )
                if dependency_artifact is None:
                    raise ComponentError(
                        f"Dependency artifact is unavailable for {component.name}: {reference}"
                    )
                # Docker's --volume syntax reserves ':'; '=' cannot occur in names.
                dependency_output = dependency_dir / reference.replace(":", "=")
                shutil.copyfile(dependency_artifact, dependency_output)
                dependency_values[reference] = str(dependency_output)
                read_only_paths.append(dependency_output)
        return dependency_values, read_only_paths

    def _build_component(
        self,
        component: Component,
        source_hash: SourceHash,
        dependency_hashes: dict[str, ArtifactHash],
        resolved: dict[str, ResolvedComponent],
    ) -> dict[str, ArtifactHash]:
        in_github = os.environ.get("GITHUB_ACTIONS") == "true"

        def marker(text: str) -> None:
            if in_github:
                sys.stdout.flush()
                sys.stderr.flush()
                print(text, file=sys.stderr, flush=True)

        build_start = time.monotonic()
        marker(f"::group::Build {component.name}")
        logger.info("========== BEGIN BUILD: %s ==========", component.name)
        succeeded = False
        try:
            artifact_hashes = self._build_component_impl(
                component, source_hash, dependency_hashes, resolved
            )
            succeeded = True
            return artifact_hashes
        finally:
            if succeeded:
                logger.info("========== END BUILD: %s ==========", component.name)
            else:
                logger.error("========== FAILED BUILD: %s ==========", component.name)
            logger.debug(
                "TIMING %s: total build %.2fs", component.name, time.monotonic() - build_start
            )
            marker("::endgroup::")

    def _build_component_impl(
        self,
        component: Component,
        source_hash: SourceHash,
        dependency_hashes: dict[str, ArtifactHash],
        resolved: dict[str, ResolvedComponent],
    ) -> dict[str, ArtifactHash]:
        """Builds and caches a component while holding the worktree lock."""
        with (
            self._cached_worktree() as worktree,
            tempfile.TemporaryDirectory(prefix=f"torq-{component.name}-") as temp_dir,
        ):
            with _timed(f"{component.name}: prepare worktree"):
                self._prepare_worktree(component, worktree, component.submodules)
                scratch_dir = Path(temp_dir)
                if not component.runner:
                    staged_worktree = scratch_dir / "source"
                    self._stage_sources(component, worktree, staged_worktree)
                    worktree = staged_worktree
            with _timed(f"{component.name}: load dependencies"):
                dependency_values, dependency_read_only_paths = self._load_dependencies(
                    component, dependency_hashes, worktree, resolved,
                    dependency_root=(
                        scratch_dir / "dependencies" if not component.runner else None
                    ),
                )
            environment = {
                "TORQ_COMPONENT": component.name,
                "TORQ_COMPONENT_SOURCE_HASH": source_hash,
                **component.parameters,
            }
            for variable in component.passthrough_environment:
                if variable in os.environ:
                    environment[variable] = os.environ[variable]
            environment["TORQ_COMPONENT_DEPENDENCIES"] = json.dumps(
                dependency_values, sort_keys=True
            )
            for dependency_name, path in dependency_values.items():
                variable = re.sub(r"[^A-Za-z0-9]", "_", dependency_name).upper()
                key = f"TORQ_COMPONENT_DEP_{variable}"
                if key in environment:
                    raise ComponentError(
                        f"Component {component.name}: dependency references conflict "
                        f"in environment variable {key}"
                    )
                environment[key] = path
            image = self._build_image_reference(component, dependency_hashes, resolved)
            component_dir = worktree / component.path
            run = partial(
                self._run_script,
                component,
                image=image,
                worktree=worktree,
                environment=environment,
                scratch_dir=scratch_dir,
                read_only_paths=[
                    path
                    for path in dependency_read_only_paths
                    if not path.is_relative_to(worktree)
                ],
            )
            outputs: dict[str, tuple[ArtifactHash, Path | None]] = {}
            if component.artifact_type == "archive":
                run(component_dir / "build.sh")
                for artifact, path in component.artifact_paths.items():
                    output_path = (worktree / path).resolve()
                    if not output_path.is_relative_to(worktree):
                        raise ComponentError(
                            f"Component {component.name}: artifact {artifact} resolves "
                            f"outside the worktree: {path}"
                        )
                    if not output_path.is_file():
                        raise ComponentError(
                            f"Component {component.name}: build.sh did not produce "
                            f"artifact {artifact} at {path}"
                        )
                    outputs[artifact] = (_file_hash(output_path), output_path)
            else:
                output_image = f"torq-components:{source_hash}"
                environment["TORQ_COMPONENT_IMAGE"] = output_image
                if component.dockerfile is None:
                    run(component_dir / "build.sh")
                    config_digest = _image_config_digest(output_image)
                else:
                    config_digest = self._build_docker_image(
                        component,
                        output_image,
                        worktree,
                        scratch_dir,
                        {
                            reference: Path(value)
                            for reference, value in dependency_values.items()
                            if resolved[_dependency_parts(reference)[0]].component.artifact_type
                            == "archive"
                        },
                    )
                if not re.fullmatch(r"[0-9a-f]{64}", config_digest):
                    raise ComponentError(
                        f"Docker returned an invalid image config digest for "
                        f"{output_image}: {config_digest}"
                    )
                _run(["docker", "tag", output_image, _local_image_tag(config_digest)])
                outputs[component.name] = (config_digest, None)

            with _timed(f"{component.name}: store in cache"):
                self.cache.store_source_hash(
                    component, source_hash, publish=True
                )
                self.cache.store(component, source_hash, outputs)
        artifact_hashes = {
            name: artifact_hash for name, (artifact_hash, _) in outputs.items()
        }
        logger.info(
            "Built %s (source %s, artifacts %s)",
            component.name,
            source_hash,
            artifact_hashes,
        )
        return artifact_hashes

    def _build_docker_image(
        self,
        component: Component,
        output_image: str,
        worktree: Path,
        scratch_dir: Path,
        dependency_files: dict[str, Path],
    ) -> ArtifactHash:
        """Builds an image from staged declared sources.

        The archive dependencies are copied to docker-artifacts/<reference>.tar.gz in the
        build context, with ':' in the reference replaced by '_'.
        """
        if component.dockerfile is None:
            raise ComponentError(f"Component {component.name} does not declare dockerfile")
        context_path = scratch_dir / "context.tar"
        def normalize(member: tarfile.TarInfo) -> tarfile.TarInfo:
            member.uid = member.gid = member.mtime = 0
            member.uname = member.gname = ""
            return member

        with tarfile.open(context_path, "w") as context:
            for path in self._source_paths(component):
                context.add(worktree / path, arcname=path, filter=normalize)

        if dependency_files:
            staging_dir = scratch_dir / "dependency-context"
            artifacts_dir = staging_dir / "docker-artifacts"
            artifacts_dir.mkdir(parents=True)
            for reference, path in dependency_files.items():
                shutil.copyfile(path, artifacts_dir / f"{reference.replace(':', '_')}.tar.gz")
            artifacts_path = scratch_dir / "docker-artifacts.tar"
            _run(["tar", "--create", f"--file={artifacts_path}", "-C", str(staging_dir),
                  "docker-artifacts"])
            _run(["tar", "--concatenate", f"--file={context_path}", str(artifacts_path)])

        command = [
            "docker",
            "build",
            "--file",
            component.dockerfile,
            "--tag",
            output_image,
        ]
        for key, value in sorted(component.build_args.items()):
            command.extend(["--build-arg", f"{key}={value}"])
        for secret, variable in sorted(component.secrets.items()):
            if os.environ.get(variable):
                command.extend(["--secret", f"id={secret},env={variable}"])
        command.append("-")
        with context_path.open("rb") as context:
            _run(command, cwd=worktree, stdin=context, show_output=True)
        return _image_config_digest(output_image)

    def _build_image_reference(
        self,
        component: Component,
        dependency_hashes: dict[str, ArtifactHash],
        resolved: dict[str, ResolvedComponent],
    ) -> str | None:
        """Returns the Docker image to build in, pulling hub images if missing."""
        if component.build_image is None:
            return None
        image_type, reference = component.build_image
        if image_type == "component":
            if resolved[reference].component.artifact_type != "docker_image":
                raise ComponentError(
                    f"Component {component.name}: build image component "
                    f"{reference} must have type docker_image"
                )
            # Already loaded into the Docker daemon by _load_dependencies.
            return _local_image_tag(dependency_hashes[reference])
        try:
            _run(["docker", "image", "inspect", "--format={{.Id}}", reference])
        except ComponentError:
            logger.info("Pulling build image %s", reference)
            _run(["docker", "pull", "--quiet", reference])
        return reference

    def _run_script(
        self,
        component: Component,
        script: Path,
        *args: str,
        image: str | None,
        worktree: Path,
        environment: dict[str, str],
        scratch_dir: Path,
        read_only_paths: list[Path],
    ) -> None:
        """Runs a component script in its Docker image or declared native runner."""
        if not script.is_file():
            raise ComponentError(f"Script not found for {component.name}: {script}")
        secret_environment = {
            variable: os.environ[variable]
            for variable in component.secrets.values()
            if variable in os.environ
        }
        command = ["bash", str(script), *args]
        if component.sccache:
            # The disk tier must outlive the scratch directory.
            sccache_dir = self.cache.root / "sccache"
            sccache_dir.mkdir(parents=True, exist_ok=True)
            # Credentials are passed by name so they do not appear on the command line.
            secret_environment.update(
                (key, value)
                for key, value in os.environ.items()
                if key.startswith("AWS_")
            )
            if self.aws_credentials is not None:
                secret_environment.update({
                    "AWS_ACCESS_KEY_ID": self.aws_credentials["aws_access_key_id"],
                    "AWS_SECRET_ACCESS_KEY": self.aws_credentials["aws_secret_access_key"],
                    **(
                        {"AWS_SESSION_TOKEN": self.aws_credentials["aws_session_token"]}
                        if "aws_session_token" in self.aws_credentials
                        else {}
                    ),
                })
            environment = {
                **environment,
                "SCCACHE_DIR": str(sccache_dir),
                "SCCACHE_MULTILEVEL_CHAIN": "disk,s3",
                "SCCACHE_SERVER_UDS": str(scratch_dir / "sccache.sock"),
                "SCCACHE_BASEDIRS": str(worktree),
                **self.sccache_environment,
            }
            command = [
                "bash", "-c", SCCACHE_BUILD_SCRIPT, "torq-forge-sccache",
                str(script), *args,
            ]
        if component.runner:
            expected_platform = "darwin" if component.runner == "macos-26" else "linux"
            if sys.platform != expected_platform:
                raise ComponentError(
                    f"Component {component.name} requires runner {component.runner}"
                )
            _run(
                command,
                cwd=worktree,
                env={
                    **{
                        key: value
                        for key, value in os.environ.items()
                        if not key.startswith("SCCACHE_")
                    },
                    **environment,
                    **secret_environment,
                },
                show_output=True,
            )
            return
        if image is None:
            raise ComponentError(
                f"Component {component.name} has no build image; "
                "scripts must run inside an image"
            )

        home = scratch_dir / "home"
        home.mkdir(exist_ok=True)
        # The sources and the scratch directory are mounted at fixed paths (see
        # CONTAINER_SCRATCH_DIR). Other paths are mounted at identical locations.
        mounts = {scratch_dir: CONTAINER_SCRATCH_DIR, worktree: CONTAINER_WORKTREE}
        if component.sccache:
            mounts[sccache_dir] = sccache_dir
        container = partial(_container_value, mounts=mounts)
        container_name = f"torq-forge-{uuid.uuid4().hex}"
        command = [
            "docker",
            "run",
            "--rm",
            f"--name={container_name}",
            "--entrypoint=",
            "--user=0:0",
            f"--workdir={CONTAINER_WORKTREE}",
            *(f"--volume={path}:{target}" for path, target in mounts.items()),
            *(f"--volume={path}:{container(path)}:ro" for path in read_only_paths),
            f"--env=HOME={container(home)}",
            *(
                f"--env={key}={container(value)}"
                for key, value in sorted(environment.items())
            ),
            *(f"--env={key}" for key in sorted(secret_environment)),
            image,
            "bash", "-c", CONTAINER_BUILD_SCRIPT, "torq-forge-user",
            str(os.getuid()), str(os.getgid()),
            *(container(argument) for argument in command),
        ]
        try:
            _run(command, env={**os.environ, **secret_environment}, show_output=True)
        except KeyboardInterrupt:
            try:
                _run(["docker", "rm", "--force", container_name])
            except ComponentError as error:
                remaining = _run([
                    "docker", "ps", "--all",
                    "--filter", f"name=^/{container_name}$",
                    "--format={{.Names}}",
                ])
                if container_name in remaining.splitlines():
                    raise ComponentError(
                        f"Failed to remove interrupted build container "
                        f"{container_name}: {error}"
                    ) from error
            raise

    @contextmanager
    def _cached_worktree(self) -> Generator[Path, None, None]:
        """Yields the persistent checkout under an exclusive lock."""
        repo_id = hashlib.sha256(os.fsencode(self.repo_root.resolve())).hexdigest()
        directory = self.cache.root.resolve() / "worktrees" / repo_id
        if directory.resolve() != directory:
            raise ComponentError(f"Unexpected symlink in worktree cache: {directory}")
        directory.mkdir(parents=True, exist_ok=True)
        worktree = directory / "checkout"
        with (directory / "lock").open("a") as lock:
            with _timed("acquire worktree lock"):
                fcntl.flock(lock, fcntl.LOCK_EX)
            if worktree.resolve() != worktree:
                raise ComponentError(f"Unexpected symlink in cached worktree: {worktree}")
            if not worktree.exists():
                logger.info("Creating cached worktree at %s", worktree)
                _run(
                    [
                        "git", "worktree", "add", "--quiet", "--detach", "--no-checkout",
                        str(worktree), self.commit,
                    ],
                    cwd=self.repo_root,
                )
            # Never run forced Git cleanup in an unrelated repository.
            registrations = _run(
                ["git", "worktree", "list", "--porcelain", "-z"], cwd=self.repo_root
            ).split("\0\0")
            registered = any(
                record.split("\0", 1)[0] == f"worktree {worktree}"
                for record in registrations
            )
            if not registered or not (worktree / ".git").is_file() or (
                Path(_run(["git", "rev-parse", "--show-toplevel"], cwd=worktree))
                != worktree
            ) or (
                Path(_run(
                    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    cwd=worktree,
                )).resolve()
                != self.objects.module_dir
            ):
                raise ComponentError(f"Not a registered cached worktree: {worktree}")
            yield worktree

    def build(
        self, names: list[str]
    ) -> dict[str, ResolvedComponent]:
        """Builds the named components and dependencies, reusing cache hits."""
        resolved: dict[str, ResolvedComponent] = {}
        for name in names:
            self._resolve(
                self.component(name),
                build=True,
                visiting=[],
                resolved=resolved,
            )
        return resolved

    def clean(self, names: list[str]) -> None:
        """Removes the selected components' cached artifacts and metadata."""
        components = [self.component(name) for name in names]
        for component in components:
            self.cache.clean(component)

    def check(self) -> dict[str, list[str]]:
        """Validates all manifests and declared inputs without consulting artifact caches."""
        results: dict[str, list[str]] = {}
        for name in self.component_names():
            errors: list[str] = []
            results[name] = errors
            try:
                component = self.component(name)
            except ComponentError as error:
                errors.append(str(error))
                continue
            for path in sorted({component.path, *component.sources, *component.submodules}):
                try:
                    self._source_object_id(component, path)
                except ComponentError as error:
                    errors.append(str(error))
            for reference in component.dependencies:
                try:
                    self._dependency_component(component, reference, {})
                except ComponentError as error:
                    errors.append(str(error))
        return results

    def check_cache(self, names: list[str]) -> bool:
        """Returns whether the components and all their dependencies are cached."""
        resolved: dict[str, ResolvedComponent] = {}
        for name in names:
            if self._resolve(
                self.component(name),
                build=False,
                visiting=[],
                resolved=resolved,
            ) is None:
                return False
        return True

    def check_caches(
        self, names: list[str], *, pretty_summary: Path | None = None,
    ) -> dict[str, ResolvedComponent | None]:
        """Checks components and dependencies, sharing results across the batch."""
        graph: dict[str, Component] = {}
        if pretty_summary is not None:
            pending = list(reversed(names))
            while pending:
                name = pending.pop()
                if name in graph:
                    continue
                component = self.component(name)
                graph[name] = component
                pending.extend(
                    _dependency_parts(reference)[0]
                    for reference in reversed(component.dependencies)
                )

        resolved: dict[str, ResolvedComponent] = {}
        missing: set[str] = set()
        results: dict[str, ResolvedComponent | None] = {}
        check_names = list(graph) if pretty_summary is not None else names
        for name in check_names:
            results[name] = self._resolve(
                graph[name] if pretty_summary is not None else self.component(name),
                build=False,
                visiting=[],
                resolved=resolved,
                missing=missing,
            )
        if pretty_summary is not None:
            _write_pretty_summary(pretty_summary, graph, results)
        return {name: results[name] for name in names}

    def resolve_manifest(
        self, names: list[str], *, build: bool, pretty_summary: Path | None = None,
    ) -> dict[str, ResolvedComponent | None]:
        """Reports each component independently and builds only requested misses."""
        graph: dict[str, Component] = {}
        parents: dict[str, set[str]] = {}
        order: list[str] = []
        visiting: list[str] = []

        def visit(name: str) -> None:
            if name in visiting:
                raise ComponentError(
                    f"Component dependency cycle: {' -> '.join([*visiting, name])}"
                )
            if name in graph:
                return
            component = self.component(name)
            graph[name] = component
            visiting.append(name)
            for reference in component.dependencies:
                producer = self._dependency_component(component, reference, {})
                parents.setdefault(producer.name, set()).add(name)
                visit(producer.name)
            visiting.pop()
            order.append(name)

        for name in names:
            visit(name)

        metadata: dict[str, ResolvedComponent | None] = {}
        available: set[str] = set()
        invalidated: set[str] = set()
        pending = set(names)

        def invalidate_parents(name: str) -> None:
            # A rebuild can change output hashes even at the same commit.
            todo = list(parents.get(name, ()))
            seen: set[str] = set()
            while todo:
                parent = todo.pop()
                if parent in seen:
                    continue
                seen.add(parent)
                invalidated.add(parent)
                metadata.pop(parent, None)
                available.discard(parent)
                if parent in names:
                    pending.add(parent)
                todo.extend(parents.get(parent, ()))

        def hashes_for(name: str) -> ResolvedComponent | None:
            if name in metadata:
                return metadata[name]
            component = graph[name]
            source_hash = (
                None if name in invalidated else self.cache.lookup_source_hash(component)
            )
            if source_hash is None:
                dependency_hashes: dict[str, ArtifactHash] = {}
                for reference in component.dependencies:
                    dependency, artifact = _dependency_parts(reference)
                    result = hashes_for(dependency)
                    if result is None:
                        metadata[name] = None
                        return None
                    dependency_hashes[reference] = result.artifact_hashes[artifact]
                source_hash = self.source_hash(component, dependency_hashes)
            hashes = self.cache.lookup_hashes(component, source_hash)
            if hashes is None:
                metadata[name] = None
                return None
            result = ResolvedComponent(component, source_hash, hashes)
            metadata[name] = result
            invalidated.discard(name)
            return result

        def check(name: str) -> ResolvedComponent | None:
            result = hashes_for(name)
            if result is None:
                return None
            if name in available:
                return result
            hashes = self.cache.lookup_available(result.component, result.source_hash)
            if (
                hashes is not None
                and result.component.artifact_type == "docker_image"
                and not isinstance(self.cache, RemoteCache)
                and not self._docker_image_exists(hashes[name])
            ):
                hashes = None
            if hashes is None:
                return None
            result = ResolvedComponent(result.component, result.source_hash, hashes)
            metadata[name] = result
            available.add(name)
            return result

        def ensure(name: str) -> ResolvedComponent:
            result = check(name)
            if result is not None:
                return result
            component = graph[name]
            # A later dependency may rebuild an input of an earlier dependency.
            while True:
                dependencies: dict[str, ResolvedComponent] = {}
                for reference in component.dependencies:
                    dependency, _ = _dependency_parts(reference)
                    dependencies[dependency] = ensure(dependency)
                if all(metadata.get(key) == value for key, value in dependencies.items()):
                    break
            dependency_hashes = {
                reference: dependencies[_dependency_parts(reference)[0]].artifact_hashes[
                    _dependency_parts(reference)[1]
                ]
                for reference in component.dependencies
            }
            source_hash = self.source_hash(component, dependency_hashes)
            invalidated.discard(name)
            metadata.pop(name, None)
            available.discard(name)
            result = check(name)
            if result is not None:
                return result
            hashes = self._build_component(component, source_hash, dependency_hashes, dependencies)
            result = ResolvedComponent(component, source_hash, hashes)
            metadata[name] = result
            available.add(name)
            invalidate_parents(name)
            return result

        if build:
            while pending:
                name = next(name for name in order if name in pending)
                pending.remove(name)
                ensure(name)
            available.clear()

        results = {name: check(name) for name in graph}
        if build:
            missing = [name for name in names if results[name] is None]
            if missing:
                raise ComponentError(
                    f"Requested build outputs are no longer available: {', '.join(missing)}"
                )
        if pretty_summary is not None:
            _write_pretty_summary(pretty_summary, graph, results)
        return results

    def describe(self, result: ResolvedComponent) -> dict[str, Any]:
        """Describes a resolved component for JSON output."""
        description: dict[str, Any] = {
            "hit": True,
            "source_hash": result.source_hash,
            "artifact_hashes": dict(result.artifact_hashes),
            "artifact_type": result.component.artifact_type,
            "named_artifacts": result.component.named_artifacts,
        }
        if result.component.artifact_type == "archive":
            description["archive_locations"] = {
                name: (
                    self.cache.archive_locations(result.component, artifact_hash)
                    if isinstance(self.cache, RemoteCache) else []
                )
                for name, artifact_hash in result.artifact_hashes.items()
            }
        elif isinstance(self.cache, RemoteCache):
            reference = self.cache.image_reference(result.component, result.artifact_hash)
            if reference is not None:
                description["image"] = reference
        return description

    def compare(self, other: "Project") -> None:
        """Prints source and dependency changes, consulting only cached output metadata."""
        projects = (self, other)
        manifests = [
            {name: project.component(name) for name in project.component_names()}
            for project in projects
        ]
        sources = [
            {
                name: {
                    path: project._find_source_object_id(component, path)
                    for path in sorted({component.path, *component.sources})
                }
                for name, component in manifest.items()
            }
            for project, manifest in zip(projects, manifests)
        ]
        resolved: list[dict[str, ResolvedComponent]] = [{}, {}]
        missing: list[set[str]] = [set(), set()]

        def status(before: object, after: object) -> str:
            if before is None:
                return "added"
            if after is None:
                return "removed"
            return "unchanged" if before == after else "changed"

        def output_hash(
            index: int, reference: str, consumer: Component | None,
        ) -> ArtifactHash | None:
            name, artifact = _dependency_parts(reference)
            component = manifests[index].get(name)
            if consumer is not None and reference in consumer.dependencies:
                component = projects[index]._dependency_component(
                    consumer, reference, resolved[index]
                )
            if component is None or artifact not in component.artifact_names:
                return None
            result = projects[index]._resolve(
                component, build=False, visiting=[], resolved=resolved[index],
                missing=missing[index], hashes_only=True,
            )
            return None if result is None else result.artifact_hashes[artifact]

        def inputs_unchanged(
            name: str, visiting: frozenset[str] = frozenset()
        ) -> bool:
            if (
                name in visiting
                or self.parameters != other.parameters
                or name not in manifests[0]
                or name not in manifests[1]
                or sources[0][name] != sources[1][name]
                or any(value is None for value in sources[0][name].values())
            ):
                return False
            before_component, after_component = (
                manifest[name] for manifest in manifests
            )
            before_dependencies = set(before_component.dependencies)
            if before_dependencies != set(after_component.dependencies):
                return False
            next_visiting = visiting | {name}
            for reference in sorted(before_dependencies):
                hashes = [
                    output_hash(index, reference, manifests[index][name])
                    for index in range(2)
                ]
                if hashes[0] is not None and hashes[1] is not None:
                    if hashes[0] != hashes[1]:
                        return False
                elif not inputs_unchanged(
                    _dependency_parts(reference)[0], next_visiting
                ):
                    return False
            return True

        print(f"Comparing {self.commit} -> {other.commit}")
        for name in sorted(manifests[0].keys() | manifests[1].keys()):
            before, after = (entries.get(name, {}) for entries in sources)
            component_status = (
                " (added)" if name not in manifests[0]
                else " (removed)" if name not in manifests[1] else ""
            )
            print(f"{name}{component_status}:")
            changes: list[tuple[str, str]] = []
            for path in sorted(before.keys() | after.keys()):
                if path not in before:
                    change = "added"
                elif path not in after:
                    change = "removed"
                elif before[path] != after[path]:
                    change = status(before[path], after[path])
                elif before[path] is None:
                    change = ""
                else:
                    continue
                absent = [
                    label for entries, label in ((before, "old"), (after, "new"))
                    if path in entries and entries[path] is None
                ]
                if absent:
                    location = (
                        "both commits" if len(absent) == 2 else f"{absent[0]} commit"
                    )
                    detail = f"missing at {location}"
                    change = f"{change} ({detail})" if change else detail
                changes.append((path, change))
            if changes:
                print("  sources:")
                for path, change in changes:
                    print(f"    {path}: {_terminal_status(change)}")
            else:
                print(f"  sources: {_terminal_status('unchanged')}")
            dependencies = [
                set(manifest[name].dependencies) if name in manifest else set()
                for manifest in manifests
            ]
            for reference in sorted(dependencies[0] | dependencies[1]):
                dependency_name, _ = _dependency_parts(reference)
                source_status = status(
                    sources[0].get(dependency_name), sources[1].get(dependency_name)
                )
                hashes = [
                    output_hash(index, reference, manifests[index].get(name))
                    for index in range(2)
                ]
                if None in hashes:
                    output_status = (
                        "unchanged"
                        if inputs_unchanged(dependency_name)
                        else "unknown"
                    )
                else:
                    output_status = status(*hashes)
                edge_status = (
                    " (added)" if reference not in dependencies[0]
                    else " (removed)" if reference not in dependencies[1] else ""
                )
                print(
                    f"  dependency {reference}{edge_status}: "
                    f"sources={_terminal_status(source_status)}, "
                    f"output={_terminal_status(output_status)}"
                )

    def source_hash_for(self, name: str) -> SourceHash | None:
        """Returns the pinned source ID, resolving dependencies only on an index miss."""
        component = self.component(name)
        cached = self.cache.lookup_source_hash(component)
        if cached is not None:
            return cached
        dependency_hashes = self._resolve_dependencies(
            component, build=False, visiting=[name], resolved={}
        )
        if dependency_hashes is None:
            return None
        return self.source_hash(component, dependency_hashes)

    def artifact_path_for(self, reference: str) -> Path | None:
        """Returns a cached artifact path for a component or component:artifact."""
        name, artifact = _dependency_parts(reference)
        component = self.component(name)
        if component.artifact_type == "docker_image":
            raise ComponentError(
                f"Component {name} is cached in the local Docker daemon and has no "
                "artifact file"
            )
        if component.named_artifacts and ":" not in reference:
            raise ComponentError(
                f"Component {name}: select an artifact using component:artifact"
            )
        if artifact not in component.artifact_names:
            raise ComponentError(f"Component {name}: unknown artifact {artifact}")
        source_hash = self.source_hash_for(name)
        if source_hash is None:
            return None
        artifact_hashes = self.cache.lookup(component, source_hash)
        if artifact_hashes is None:
            return None
        return self.cache.artifact_path(component, artifact_hashes[artifact])

    def artifact_sizes_for(self, reference: str) -> dict[str, int] | None:
        """Returns artifact sizes in bytes for a component, or None if any is unavailable.

        A bare component name covers all of its artifacts; component:artifact selects one.
        Nothing is downloaded or pulled: artifacts missing locally are sized by querying
        the remote S3 object or ECR image.
        """
        name, artifact = _dependency_parts(reference)
        component = self.component(name)
        if component.named_artifacts and ":" not in reference:
            selected = component.artifact_names
        elif artifact not in component.artifact_names:
            raise ComponentError(f"Component {name}: unknown artifact {artifact}")
        else:
            selected = [artifact]
        source_hash = self.source_hash_for(name)
        if source_hash is None:
            return None
        hashes = self.cache.lookup_hashes(component, source_hash)
        if hashes is None:
            return None
        sizes: dict[str, int] = {}
        for artifact_name in selected:
            artifact_hash = hashes[artifact_name]
            if component.artifact_type == "docker_image":
                size = self.cache.image_size(component, artifact_hash)
                if size is None and self._docker_image_exists(artifact_hash):
                    size = int(_run([
                        "docker", "image", "inspect", "--format={{.Size}}",
                        _local_image_tag(artifact_hash),
                    ]))
            else:
                size = self.cache.artifact_size(component, artifact_hash)
            if size is None:
                return None
            label = f"{name}:{artifact_name}" if component.named_artifacts else name
            sizes[label] = size
        return sizes

    def docker_image_for(self, name: str) -> str | None:
        """Returns an image reference usable with docker, or None if it is not cached.

        Prefers a registry reference, then the local build tag, then the local image ID.
        Images are never pulled.
        """
        component = self.component(name)
        if component.artifact_type != "docker_image":
            raise ComponentError(f"Component {name} is not a Docker image")
        source_hash = self.source_hash_for(name)
        if source_hash is None:
            return None
        hashes = self.cache.lookup(component, source_hash)
        if hashes is None or (
            self._requires_local_image and not self._docker_image_exists(hashes[name])
        ):
            return None
        reference = self.cache.image_reference(component, hashes[name])
        if reference is not None:
            return reference
        return _local_image_tag(hashes[name])


def _container_value(value: str | Path, *, mounts: dict[Path, Path]) -> str:
    """
    Returns *value* as a Docker build sees it: host paths under a directory of *mounts* are moved
    to its mount point, also inside text such as the JSON of TORQ_COMPONENT_DEPENDENCIES.
    """
    value = str(value)
    # Longest first, so that a mount inside another mount takes precedence.
    for host, target in sorted(mounts.items(), key=lambda mount: len(str(mount[0])), reverse=True):
        if value == str(host):
            return str(target)
        value = value.replace(f"{host}/", f"{target}/")
    return value


def _write_pretty_summary(
    path: Path, graph: dict[str, Component],
    results: dict[str, ResolvedComponent | None],
) -> None:
    """Writes a Markdown Mermaid graph of components and their cache status."""
    node_ids = {name: f"n{index}" for index, name in enumerate(sorted(graph))}
    hit_count = sum(results[name] is not None for name in graph)
    miss_count = len(graph) - hit_count
    hit_label = "hit" if hit_count == 1 else "hits"
    miss_label = "miss" if miss_count == 1 else "misses"
    component_label = "component" if len(graph) == 1 else "components"
    lines = [
        "",
        (
            f"Cache status: {hit_count} {hit_label}, {miss_count} {miss_label} "
            f"across {len(graph)} {component_label}."
        ),
        "",
        "<details>",
        "<summary>Dependency graph</summary>",
        "",
        "Green: **hit**; red: **miss**. Arrows point to dependencies.",
        "",
        "```mermaid",
        "flowchart TD",
    ]
    for name, node_id in node_ids.items():
        status = "hit" if results[name] is not None else "miss"
        lines.append(f'  {node_id}["{name}<br/>{status}"]:::{status}')
    for name in node_ids:
        for reference in sorted(set(graph[name].dependencies)):
            dependency, artifact = _dependency_parts(reference)
            edge = f' -->|"{artifact}"| ' if ":" in reference else " --> "
            lines.append(f"  {node_ids[name]}{edge}{node_ids[dependency]}")
    lines.extend([
        "  classDef hit fill:#dcfce7,stroke:#15803d,color:#14532d",
        "  classDef miss fill:#fee2e2,stroke:#b91c1c,color:#7f1d1d",
        "```",
        "",
        "</details>",
        "",
    ])
    try:
        path.write_text("\n".join(lines), encoding="utf-8")
    except OSError as error:
        raise ComponentError(f"Unable to write pretty summary to {path}: {error}") from error
