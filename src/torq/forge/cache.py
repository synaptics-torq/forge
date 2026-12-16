from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from ._common import ArtifactHash, ComponentError, SourceHash
from .component import Component


def _parse_source_id(text: str, key: str, where: object) -> SourceHash:
    """Returns the source hash of a source ID record read from where."""
    try:
        record = json.loads(text)
        source_hash = record["source_hash"]
        if record["key"] != key or not isinstance(source_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", source_hash
        ):
            raise ValueError("invalid source ID record")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ComponentError(f"Invalid cached source ID: {where}") from error
    return source_hash


def _parse_metadata(
    component: Component, source_hash: SourceHash, text: str, where: object,
) -> dict[str, ArtifactHash]:
    """Returns the output hashes of a source-to-artifact record read from where."""
    try:
        record = json.loads(text)
        if record["source_hash"] != source_hash:
            raise ValueError("metadata source hash does not match its key")
        hashes = (
            record["artifact_hashes"]
            if component.named_artifacts
            else {component.name: record["artifact_hash"]}
        )
        if not isinstance(hashes, dict) or hashes.keys() != set(component.artifact_names):
            raise ValueError("metadata artifact names do not match the manifest")
        for artifact_hash in hashes.values():
            if not isinstance(artifact_hash, str) or not re.fullmatch(
                r"[0-9a-f]{64}", artifact_hash
            ):
                raise ValueError("invalid artifact hash")
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        raise ComponentError(f"Invalid cache metadata: {where}") from error
    return hashes


def _metadata_key(component: Component, source_hash: SourceHash) -> str:
    return f"metadata/{component.name}/{source_hash}.json"


def _metadata_record(
    component: Component, source_hash: SourceHash,
    outputs: dict[str, tuple[ArtifactHash, Path | None]],
) -> dict[str, object]:
    record: dict[str, object] = {"source_hash": source_hash}
    if component.named_artifacts:
        record["artifact_hashes"] = {
            name: artifact_hash for name, (artifact_hash, _) in outputs.items()
        }
    else:
        record["artifact_hash"] = outputs[component.name][0]
    return record


def _json_text(record: dict[str, object]) -> str:
    return json.dumps(record, sort_keys=True) + "\n"


class LocalCache:
    """The on-disk layout of the cache: artifacts, metadata and source IDs under one root."""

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
        return _parse_source_id(path.read_text(), key, path) if path.is_file() else None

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
        path = self.root / _metadata_key(component, source_hash)
        if not path.is_file():
            return None
        return _parse_metadata(component, source_hash, path.read_text(), path)

    def artifact_size(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> int | None:
        """Returns the size in bytes of a file artifact, or None if it is unavailable."""
        path = self.artifact_path(component, artifact_hash)
        return path.stat().st_size if path.is_file() else None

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
        self._store_json(
            self.root / _metadata_key(component, source_hash),
            _metadata_record(component, source_hash, outputs),
        )

    def _store_json(self, metadata_path: Path, record: dict[str, object]) -> None:
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=metadata_path.parent, delete=False
        ) as temporary:
            temporary_metadata = Path(temporary.name)
            temporary.write(_json_text(record))
        try:
            os.replace(temporary_metadata, metadata_path)
        finally:
            temporary_metadata.unlink(missing_ok=True)
