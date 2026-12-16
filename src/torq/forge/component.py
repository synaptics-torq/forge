from __future__ import annotations

import re

from ._common import (
    ComponentError, _is_name, _run, _validate_relative_path, logger, yaml,
)


class Component:
    def __init__(self, project: "Project", name: str):
        """Loads and validates the component manifest at the project's pinned commit."""
        if not _is_name(name):
            raise ComponentError(f"Invalid component name: {name}")
        self.project = project
        self.name = name
        self.path = f"build/components/{name}"
        manifest_path = f"{self.path}/manifest.yml"
        try:
            manifest_text = _run(
                ["git", "show", f"{project.commit}:{manifest_path}"],
                cwd=project.repo_root,
            )
        except ComponentError as error:
            raise ComponentError(
                f"Manifest not found for component {name} at {project.commit}"
            ) from error
        try:
            manifest = yaml.safe_load(manifest_text)
        except yaml.YAMLError as error:
            raise ComponentError(f"Invalid YAML in {manifest_path}: {error}") from error
        if not isinstance(manifest, dict):
            raise ComponentError(f"{manifest_path} must contain a YAML mapping")

        self.manifest = manifest
        self.artifact_type = manifest.get("type", "archive")
        if self.artifact_type not in ("archive", "docker_image"):
            raise ComponentError(
                f"Unsupported artifact type for {name}: {self.artifact_type}"
            )
        single = "artifact" in manifest
        self.named_artifacts = "artifacts" in manifest
        self.artifact_paths: dict[str, str] = {}
        if self.artifact_type == "archive":
            if single == self.named_artifacts:
                raise ComponentError(
                    f"{manifest_path}: archive components must declare either artifact or artifacts"
                )
            artifacts = manifest["artifacts"] if self.named_artifacts else {
                name: manifest["artifact"]
            }
            if not isinstance(artifacts, dict) or not artifacts or not all(
                _is_name(artifact) for artifact in artifacts
            ):
                raise ComponentError(
                    f"{manifest_path}: artifacts must be a non-empty mapping of names to paths"
                )
            self.artifact_paths = {
                artifact: _validate_relative_path(path, f"{manifest_path}: artifact {artifact}")
                for artifact, path in artifacts.items()
            }
        elif single or self.named_artifacts:
            raise ComponentError(f"{manifest_path}: artifact paths require type archive")
        self.artifact_names = list(self.artifact_paths) if self.artifact_paths else [name]
        dependencies = manifest.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(reference, str)
            and all(_is_name(part) for part in reference.split(":", 1))
            for reference in dependencies
        ):
            raise ComponentError(
                f"{manifest_path}: dependencies must be a list of component or "
                "component:artifact references"
            )
        self.dependencies: list[str] = dependencies.copy()
        self.sources = self._manifest_paths("sources")
        self.submodules = self._manifest_paths("submodules")
        self.dockerfile: str | None = None
        self.secrets = self._manifest_strings("secrets")
        self.passthrough_environment = manifest.get("passthrough_environment", [])
        if not isinstance(self.passthrough_environment, list) or not all(
            isinstance(variable, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable)
            and not variable.startswith("TORQ_COMPONENT")
            for variable in self.passthrough_environment
        ):
            raise ComponentError(
                f"{manifest_path}: passthrough_environment must be a list of "
                "environment variable names excluding TORQ_COMPONENT*"
            )
        self.runner = manifest.get("runner")
        if self.runner not in (None, "ubuntu-24.04", "macos-26"):
            raise ComponentError(f"{manifest_path}: unsupported native runner")
        self.sccache = manifest.get("sccache", False)
        if not isinstance(self.sccache, bool):
            raise ComponentError(f"{manifest_path}: sccache must be a boolean")
        self.parameters = project.parameters.get(name, {})
        if self.parameters.keys() & set(self.passthrough_environment):
            raise ComponentError(
                f"{manifest_path}: passthrough_environment must not overlap build parameters"
            )
        if "dockerfile" in manifest:
            if self.artifact_type != "docker_image":
                raise ComponentError(
                    f"{manifest_path}: dockerfile is only supported for docker_image components"
                )
            self.dockerfile = _validate_relative_path(
                manifest["dockerfile"], f"{manifest_path}: dockerfile"
            )
            if self.dockerfile not in self.sources:
                self.sources.append(self.dockerfile)
        elif self.artifact_type == "docker_image":
            raise ComponentError(f"{manifest_path}: docker_image components require dockerfile")
        if self.sccache and self.dockerfile is not None:
            raise ComponentError(f"{manifest_path}: sccache requires a build.sh script")
        if self.runner and self.dockerfile is not None:
            raise ComponentError(f"{manifest_path}: runner requires a build.sh script")
        for secret, variable in self.secrets.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", secret) or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*", variable
            ):
                raise ComponentError(
                    f"{manifest_path}: invalid secret ID or environment variable: "
                    f"{secret}={variable}"
                )
        self.build_image = self._build_image()
        if self.runner and self.build_image:
            raise ComponentError(f"{manifest_path}: runner and docker_image are mutually exclusive")
        if self.build_image and self.build_image[0] == "component":
            # The image's artifact hash must contribute to the source hash.
            if self.build_image[1] not in self.dependencies:
                self.dependencies.append(self.build_image[1])

    def _build_image(self) -> tuple[str, str] | None:
        """Returns the optional ``(type, reference)`` of the Docker build image."""
        config = self.manifest.get("docker_image")
        if config is None:
            return None
        where = f"{self.path}/manifest.yml: docker_image"
        if not isinstance(config, dict):
            raise ComponentError(f"{where} must be a mapping")
        if self.artifact_type != "archive":
            raise ComponentError(
                f"{where} is only supported for archive components"
            )
        image_type = str(config.get("type"))
        field = {"hub": "tag", "component": "name"}.get(image_type)
        if field is None:
            raise ComponentError(f"{where}: type must be 'hub' or 'component'")
        reference = config.get(field)
        if not isinstance(reference, str) or not reference:
            raise ComponentError(f"{where}: {image_type} images require '{field}'")
        if image_type == "hub" and "@sha256:" not in reference:
            logger.warning(
                "%s: %s is not pinned by digest and may change", where, reference
            )
        return image_type, reference

    def _manifest_paths(self, field: str) -> list[str]:
        """Returns the validated relative paths listed under a manifest field."""
        values = self.manifest.get(field, [])
        if not isinstance(values, list):
            raise ComponentError(f"{self.path}/manifest.yml: {field} must be a list")
        return [
            _validate_relative_path(value, f"{self.path}/manifest.yml: {field}")
            for value in values
        ]

    def _manifest_strings(self, field: str) -> dict[str, str]:
        """Returns a manifest mapping of non-empty string keys to string values."""
        values = self.manifest.get(field, {})
        if not isinstance(values, dict) or any(
            not isinstance(key, str)
            or not key
            or not isinstance(value, str)
            for key, value in values.items()
        ):
            raise ComponentError(
                f"{self.path}/manifest.yml: {field} must map non-empty string keys to string values"
            )
        return values
