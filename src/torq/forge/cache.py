from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from ._common import ArtifactHash, ComponentError, SourceHash, logger
from .component import Component


class LocalCache:
    def __init__(self, cache_dir: Path):
        """Sets up the artifact and metadata directories of the cache."""
        self.root = cache_dir
        self.artifacts_dir = self.root / "artifacts"
        self.metadata_dir = self.root / "metadata"
        self.source_ids_dir = self.root / "source-ids"

    def source_id_key(self, component: Component) -> str:
        """Keys a source ID by pinned commit and inputs not determined by that commit."""
        variant = hashlib.sha256(json.dumps(
            {
                "version": 3,
                "parameters": component.project.source_parameters(component),
            },
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        return f"source-ids/{component.name}/{component.project.commit}/{variant}.json"

    def lookup_source_hash(self, component: Component) -> SourceHash | None:
        key = self.source_id_key(component)
        path = self.root / key
        if not path.is_file():
            return None
        try:
            record = json.loads(path.read_text())
            source_hash = record["source_hash"]
            if record["key"] != key or not isinstance(source_hash, str) or not re.fullmatch(
                r"[0-9a-f]{64}", source_hash
            ):
                raise ValueError("invalid source ID record")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise ComponentError(f"Invalid cached source ID: {path}") from error
        return source_hash

    def store_source_hash(
        self, component: Component, source_hash: SourceHash, *, publish: bool = False,
    ) -> None:
        """Stores a source ID locally; remote caches may also publish it after a build."""
        key = self.source_id_key(component)
        self._store_json(self.root / key, {"key": key, "source_hash": source_hash})

    def artifact_path(self, component: Component, artifact_hash: ArtifactHash) -> Path:
        """Returns where the artifact with the given hash is stored."""
        return self.artifacts_dir / component.name / artifact_hash

    def fetch_artifact(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> Path | None:
        """Returns the path of a cached file artifact, or None if it is not available."""
        path = self.artifact_path(component, artifact_hash)
        return path if path.is_file() else None

    def metadata_hashes(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Reads and validates a local source-to-artifact metadata record."""
        metadata_path = self.metadata_dir / component.name / f"{source_hash}.json"
        if not metadata_path.is_file():
            return None
        try:
            record = json.loads(metadata_path.read_text())
            if record["source_hash"] != source_hash:
                raise ValueError("metadata source hash does not match its key")
            hashes = (
                record["artifact_hashes"]
                if component.named_artifacts
                else {component.name: record["artifact_hash"]}
            )
            if not isinstance(hashes, dict) or hashes.keys() != set(
                component.artifact_names
            ):
                raise ValueError("metadata artifact names do not match the manifest")
            for artifact_hash in hashes.values():
                if not isinstance(artifact_hash, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", artifact_hash
                ):
                    raise ValueError("invalid artifact hash")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise ComponentError(f"Invalid cache metadata: {metadata_path}") from error
        return hashes

    def lookup(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Returns the complete cached output set, or None on a miss."""
        hashes = self.metadata_hashes(component, source_hash)
        if hashes is None:
            return None
        for artifact_hash in hashes.values():
            if component.artifact_type != "docker_image":
                artifact_path = self.artifact_path(component, artifact_hash)
                if not artifact_path.is_file():
                    logger.warning("Cached artifact is missing: %s", artifact_path)
                    return None
        return hashes

    def lookup_hashes(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Returns recorded output hashes without checking or fetching the outputs."""
        return self.metadata_hashes(component, source_hash)

    def lookup_available(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Checks output availability without fetching artifacts."""
        return self.lookup(component, source_hash)

    def artifact_size(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> int | None:
        """Returns the size in bytes of a file artifact, or None if it is unavailable."""
        path = self.artifact_path(component, artifact_hash)
        return path.stat().st_size if path.is_file() else None

    def image_size(self, component: Component, artifact_hash: ArtifactHash) -> int | None:
        """Returns the size in bytes of a Docker image known to the cache, if any."""
        return None

    def image_reference(self, component: Component, artifact_hash: ArtifactHash) -> str | None:
        """Returns a registry reference the image can be pulled from, if any."""
        return None

    def store(
        self,
        component: Component,
        source_hash: SourceHash,
        outputs: dict[str, tuple[ArtifactHash, Path | None]],
    ) -> None:
        """Stores all outputs before atomically publishing their metadata."""
        for artifact_hash, artifact_file in outputs.values():
            if artifact_file is None:
                if component.artifact_type != "docker_image":
                    raise ComponentError(
                        f"Missing file artifact for component {component.name}"
                    )
                continue
            artifact_path = self.artifact_path(component, artifact_hash)
            artifact_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=artifact_path.parent, delete=False
            ) as temporary:
                temporary_path = Path(temporary.name)
            try:
                shutil.copyfile(artifact_file, temporary_path)
                os.replace(temporary_path, artifact_path)
            finally:
                temporary_path.unlink(missing_ok=True)

        self.store_metadata(component, source_hash, outputs)

    def store_metadata(
        self,
        component: Component,
        source_hash: SourceHash,
        outputs: dict[str, tuple[ArtifactHash, Path | None]],
    ) -> None:
        """Atomically publishes the source-to-artifact record."""
        record: dict[str, object] = {"source_hash": source_hash}
        if component.named_artifacts:
            record["artifact_hashes"] = {
                name: artifact_hash for name, (artifact_hash, _) in outputs.items()
            }
        else:
            record["artifact_hash"] = outputs[component.name][0]
        metadata_path = self.metadata_dir / component.name / f"{source_hash}.json"
        self._store_json(metadata_path, record)

    def _store_json(self, metadata_path: Path, record: dict[str, object]) -> None:
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=metadata_path.parent, delete=False
        ) as temporary:
            temporary_metadata = Path(temporary.name)
            temporary.write(json.dumps(record, sort_keys=True) + "\n")
        try:
            os.replace(temporary_metadata, metadata_path)
        finally:
            temporary_metadata.unlink(missing_ok=True)

    def clean(self, component: Component) -> None:
        """Removes all cached artifacts and metadata for a component."""
        for directory in (
            self.artifacts_dir / component.name,
            self.metadata_dir / component.name,
            self.source_ids_dir / component.name,
        ):
            try:
                if directory.is_symlink() or not directory.is_dir():
                    directory.unlink(missing_ok=True)
                else:
                    shutil.rmtree(directory)
            except OSError as error:
                raise ComponentError(
                    f"Unable to clean cache for {component.name}: {error}"
                ) from error
