from __future__ import annotations

import argparse
import base64
import binascii
import json
import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any


from ._common import (
    ArtifactHash, ComponentError, SourceHash, S3DownloadFailedError, BotoCoreError,
    ClientError, RetriesExceededError, _file_hash, _local_image_tag, _run, logger,
    boto3, yaml,
)
from .cache import LocalCache
from .component import Component


@dataclass(frozen=True)
class RemoteLocation:
    writable: bool
    location: str


def _remote_location(value: str, *, kind: str) -> RemoteLocation:
    mode, separator, location = value.partition(":")
    if not separator or mode not in ("ro", "rw"):
        raise argparse.ArgumentTypeError("Cache locations must start with ro: or rw:")
    if kind == "s3":
        valid = re.fullmatch(r"s3://[a-z0-9][a-z0-9.-]+(?:/[^\s]*)?", location)
    else:
        valid = re.fullmatch(
            r"[0-9]{12}\.dkr\.ecr\.[a-z0-9-]+\.amazonaws\.com(?:\.cn)?/"
            r"[a-z0-9]+(?:[._/-][a-z0-9]+)*",
            location,
        )
    if valid is None:
        raise argparse.ArgumentTypeError(f"Invalid {kind.upper()} cache location: {location}")
    return RemoteLocation(mode == "rw", location.rstrip("/"))


def _sccache_environment(value: Any) -> dict[str, str]:
    """Validates sccache environment settings, which do not affect source hashes."""
    if not isinstance(value, dict) or not all(
        isinstance(key, str)
        and re.fullmatch(r"SCCACHE_[A-Za-z0-9_]+", key)
        and isinstance(setting, str)
        for key, setting in value.items()
    ):
        raise ComponentError("sccache settings must map SCCACHE_* names to strings")
    return value.copy()


def _configured_cache_settings(
) -> tuple[
    list[RemoteLocation], list[RemoteLocation], dict[str, str] | None, dict[str, str]
]:
    """Reads remote caches, AWS credentials, and sccache environment settings."""
    configured_path = os.environ.get("TORQ_FORGE_CONFIG")
    if configured_path == "":
        raise ComponentError("TORQ_FORGE_CONFIG must be a non-empty path")
    path = (
        Path(configured_path).expanduser()
        if configured_path is not None
        else Path.home() / ".config" / "torq-forge" / "config.yml"
    )
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        if configured_path is None:
            return [], [], None, {}
        raise ComponentError(f"Cache configuration not found: {path}") from error
    except (OSError, UnicodeError) as error:
        raise ComponentError(f"Unable to read cache configuration {path}: {error}") from error
    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ComponentError(f"Invalid YAML in cache configuration {path}: {error}") from error
    if not isinstance(config, dict):
        raise ComponentError(f"Cache configuration {path} must contain a YAML mapping")
    unknown = config.keys() - {"s3_caches", "ecr_caches", "aws_credentials", "sccache", 
                               "aws_region", "role_arn"}
    if unknown:
        raise ComponentError(f"Unknown cache configuration fields in {path}: {unknown}")

    credentials = config.get("aws_credentials")
    if credentials is not None:
        if not isinstance(credentials, dict):
            raise ComponentError(f"{path}: aws_credentials must be a mapping")
        unknown_credentials = credentials.keys() - {
            "access_key_id", "aws_secret_access_key", "aws_session_token",
        }
        if unknown_credentials:
            raise ComponentError(
                f"{path}: unknown aws_credentials fields: {unknown_credentials}"
            )
        if not all(
            isinstance(credentials.get(field), str) and credentials[field]
            for field in ("access_key_id", "aws_secret_access_key")
        ):
            raise ComponentError(
                f"{path}: aws_credentials must include non-empty access_key_id "
                "and aws_secret_access_key strings"
            )
        if "aws_session_token" in credentials and not (
            isinstance(credentials["aws_session_token"], str)
            and credentials["aws_session_token"]
        ):
            raise ComponentError(f"{path}: aws_session_token must be a non-empty string")
        credentials = {
            "aws_access_key_id": credentials["access_key_id"],
            "aws_secret_access_key": credentials["aws_secret_access_key"],
            **(
                {"aws_session_token": credentials["aws_session_token"]}
                if "aws_session_token" in credentials
                else {}
            ),
        }

    def locations(field: str, kind: str) -> list[RemoteLocation]:
        values = config.get(field, [])
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ComponentError(f"{path}: {field} must be a list of cache location strings")
        try:
            return [_remote_location(value, kind=kind) for value in values]
        except argparse.ArgumentTypeError as error:
            raise ComponentError(f"{path}: {field}: {error}") from error

    return (
        locations("s3_caches", "s3"), locations("ecr_caches", "ecr"), credentials,
        _sccache_environment(config.get("sccache", {})),
    )


def _configured_caches() -> tuple[list[RemoteLocation], list[RemoteLocation]]:
    """Reads remote caches from the selected YAML configuration file."""
    s3, ecr, _, _ = _configured_cache_settings()
    return s3, ecr


class RemoteCache(LocalCache):
    """Hydrates the local cache from S3 metadata and S3/ECR artifacts."""

    def __init__(
        self,
        cache_dir: Path,
        s3: list[RemoteLocation],
        ecr: list[RemoteLocation],
        image_exists: Callable[[ArtifactHash], bool],
        pull_images: bool = True,
        aws_credentials: dict[str, str] | None = None,
    ):
        super().__init__(cache_dir)
        self.s3 = s3
        self.ecr = ecr
        self.image_exists = image_exists
        self.pull_images = pull_images
        self._aws_session = (
            boto3.Session(**aws_credentials) if aws_credentials is not None else None
        )
        self._authenticated: set[str] = set()
        self._s3_client: Any | None = None
        self._ecr_clients: dict[str, Any] = {}

    def _get_s3_client(self) -> Any:
        if self._s3_client is None:
            self._s3_client = (
                self._aws_session.client("s3")
                if self._aws_session is not None
                else boto3.client("s3")
            )
        return self._s3_client

    def _get_ecr_client(self, location: RemoteLocation) -> Any:
        registry = location.location.split("/", 1)[0]
        region = registry.split(".")[3]
        if region not in self._ecr_clients:
            self._ecr_clients[region] = (
                self._aws_session.client("ecr", region_name=region)
                if self._aws_session is not None
                else boto3.client("ecr", region_name=region)
            )
        return self._ecr_clients[region]

    def lookup_source_hash(self, component: Component) -> SourceHash | None:
        source_hash = super().lookup_source_hash(component)
        if source_hash is not None:
            return source_hash
        key = self.source_id_key(component)
        with tempfile.TemporaryDirectory(prefix="torq-source-id-") as temporary:
            staging = LocalCache(Path(temporary))
            path = staging.root / key
            path.parent.mkdir(parents=True, exist_ok=True)
            for location in self.s3:
                if not self._download(location, key, path):
                    continue
                source_hash = staging.lookup_source_hash(component)
                if source_hash is not None:
                    super().store_source_hash(component, source_hash)
                    return source_hash
        return None

    def store_source_hash(
        self, component: Component, source_hash: SourceHash, *, publish: bool = False,
    ) -> None:
        if publish:
            errors: list[str] = []
            with tempfile.TemporaryDirectory(prefix="torq-source-id-") as temporary:
                staging = LocalCache(Path(temporary))
                staging.store_source_hash(component, source_hash)
                key = self.source_id_key(component)
                for location in self.s3:
                    if not location.writable:
                        continue
                    try:
                        self._upload(location, key, staging.root / key)
                    except ComponentError as error:
                        errors.append(f"{location.location}: {error}")
            if errors:
                raise ComponentError("Remote source ID publication failed:\n" + "\n".join(errors))
        super().store_source_hash(component, source_hash)

    def _download(self, location: RemoteLocation, key: str, output: Path) -> bool:
        bucket, _, prefix = location.location.removeprefix("s3://").partition("/")
        object_key = f"{prefix}/{key}" if prefix else key
        try:
            self._get_s3_client().download_file(bucket, object_key, str(output))
        except ClientError as error:
            error_code = error.response.get("Error", {}).get("Code")
            status_code = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if error_code in ("NoSuchKey", "NotFound", "404") or status_code == 404:
                return False
            raise ComponentError(
                f"S3 download failed for s3://{bucket}/{object_key}: {error}"
            ) from error
        except (
            BotoCoreError, OSError, RetriesExceededError, S3DownloadFailedError
        ) as error:
            raise ComponentError(
                f"S3 download failed for s3://{bucket}/{object_key}: {error}"
            ) from error
        else:
            return True

    def fetch_artifact(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> Path | None:
        local = super().fetch_artifact(component, artifact_hash)
        if local is not None:
            return local
        destination = self.artifact_path(component, artifact_hash)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            downloaded = Path(temporary.name)
        try:
            for location in self.s3:
                if self._download(
                    location, f"artifacts/{component.name}/{artifact_hash}", downloaded
                ):
                    if _file_hash(downloaded) != artifact_hash:
                        raise ComponentError(f"Cached artifact hash mismatch: {location.location}")
                    os.replace(downloaded, destination)
                    return destination
            return None
        finally:
            downloaded.unlink(missing_ok=True)

    def _upload(self, location: RemoteLocation, key: str, source: Path) -> None:
        bucket, _, prefix = location.location.removeprefix("s3://").partition("/")
        object_key = f"{prefix}/{key}" if prefix else key
        try:
            self._get_s3_client().upload_file(str(source), bucket, object_key)
        except (
            ClientError,
            BotoCoreError,
            OSError,
            RetriesExceededError,
            boto3.exceptions.S3UploadFailedError,
        ) as error:
            raise ComponentError(
                f"S3 upload failed for s3://{bucket}/{object_key}: {error}"
            ) from error

    def _authenticate(self, location: RemoteLocation) -> None:
        registry = location.location.split("/", 1)[0]
        if registry in self._authenticated:
            return
        password = self._ecr_password(location)
        with tempfile.TemporaryFile() as credentials:
            credentials.write(password)
            credentials.seek(0)
            _run([
                "docker", "login", "--username", "AWS", "--password-stdin", registry,
            ], stdin=credentials)
        self._authenticated.add(registry)

    def _ecr_password(self, location: RemoteLocation) -> bytes:
        """Returns an ECR password after validating the authorization response."""
        registry = location.location.split("/", 1)[0]
        registry_id = registry.split(".")[0]
        try:
            response = self._get_ecr_client(location).get_authorization_token(
                registryIds=[registry_id]
            )
            if not isinstance(response, dict):
                raise ValueError("expected an authorization response")
            authorization_data = response.get("authorizationData")
            if not isinstance(authorization_data, list) or len(authorization_data) != 1:
                raise ValueError("expected one authorization record")
            if not isinstance(authorization_data[0], dict):
                raise ValueError("authorization record is invalid")
            token = authorization_data[0].get("authorizationToken")
            if not isinstance(token, str):
                raise ValueError("authorization record has no token")
            credentials = base64.b64decode(token, validate=True)
            username, separator, password = credentials.partition(b":")
            if not separator or username != b"AWS":
                raise ValueError("authorization token is invalid")
        except (ClientError, BotoCoreError) as error:
            raise ComponentError(
                f"ECR authentication failed for {registry}: {error}"
            ) from error
        except (binascii.Error, IndexError, TypeError, ValueError) as error:
            raise ComponentError(
                f"Invalid ECR authorization response for {registry}: {error}"
            ) from error
        return password

    def check_credentials(self) -> list[tuple[str, str | None]]:
        """Checks read-only access to configured S3 buckets and ECR registries."""
        results: list[tuple[str, str | None]] = []
        for location in self.s3:
            bucket = location.location.removeprefix("s3://").partition("/")[0]
            try:
                self._get_s3_client().head_bucket(Bucket=bucket)
            except (ClientError, BotoCoreError) as error:
                results.append((location.location, str(error)))
            else:
                results.append((location.location, None))
        for location in self.ecr:
            try:
                self._ecr_password(location)
            except ComponentError as error:
                results.append((location.location, str(error)))
            else:
                results.append((location.location, None))
        return results

    def _find_image(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> RemoteLocation | None:
        """Returns the first ECR location holding the image, without pulling it."""
        found = self._find_image_record(component, artifact_hash)
        return found[0] if found is not None else None

    def _ecr_image(
        self, location: RemoteLocation, image_id: dict[str, str]
    ) -> dict[str, Any] | None:
        registry, repository = location.location.split("/", 1)
        try:
            record = self._get_ecr_client(location).batch_get_image(
                registryId=registry.split(".")[0],
                repositoryName=repository,
                imageIds=[image_id],
            )
        except (ClientError, BotoCoreError) as error:
            raise ComponentError(
                f"ECR lookup failed for {location.location}: {error}"
            ) from error
        try:
            images = record["images"]
            failures = record["failures"]
            if not isinstance(images, list) or not isinstance(failures, list):
                raise ValueError("invalid ECR response")
            if not images:
                if len(failures) != 1 or failures[0].get("failureCode") != "ImageNotFound":
                    raise ValueError(f"ECR lookup failed: {failures}")
                return None
            if len(images) != 1 or failures or not isinstance(images[0], dict):
                raise ValueError(f"Unexpected ECR output set: {record}")
            return images[0]
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ComponentError(
                f"Invalid ECR response from {location.location}: {error}"
            ) from error

    def _find_image_record(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> tuple[RemoteLocation, dict[str, Any]] | None:
        tag = f"{component.name}-{artifact_hash}"
        for location in self.ecr:
            image = self._ecr_image(location, {"imageTag": tag})
            if image is not None:
                return location, image
        return None

    def image_reference(self, component: Component, artifact_hash: ArtifactHash) -> str | None:
        location = self._find_image(component, artifact_hash)
        if location is None:
            return None
        return f"{location.location}:{component.name}-{artifact_hash}"

    def _pull_image(self, component: Component, artifact_hash: ArtifactHash) -> bool:
        found = self._find_image_record(component, artifact_hash)
        if found is None:
            return False
        location, image = found
        try:
            manifest = json.loads(image["imageManifest"])
            if "manifests" in manifest:
                platform = _run([
                    "docker", "version", "--format={{.Server.Os}}/{{.Server.Arch}}",
                ])
                candidates = [
                    entry for entry in manifest["manifests"]
                    if f"{entry.get('platform', {}).get('os')}/"
                    f"{entry.get('platform', {}).get('architecture')}" == platform
                ]
                if len(candidates) != 1:
                    raise ValueError(f"Expected one image manifest for platform {platform}")
                image = self._ecr_image(location, {"imageDigest": candidates[0]["digest"]})
                if image is None:
                    raise ValueError("Platform image manifest is missing")
                manifest = json.loads(image["imageManifest"])
            config_digest = manifest["config"]["digest"]
            manifest_digest = image["imageId"]["imageDigest"]
            if not isinstance(manifest_digest, str) or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", manifest_digest
            ):
                raise ValueError("Invalid image manifest digest")
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise ComponentError(
                f"Invalid ECR manifest from {location.location}: {error}"
            ) from error
        if config_digest != f"sha256:{artifact_hash}":
            raise ComponentError(
                f"Cached image hash mismatch: {location.location}:"
                f"{component.name}-{artifact_hash} (config digest {config_digest})"
            )
        self._authenticate(location)
        # Pin the verified manifest so a concurrent tag update cannot change the image.
        reference = f"{location.location}@{manifest_digest}"
        _run(["docker", "pull", "--quiet", reference])
        _run(["docker", "tag", reference, _local_image_tag(artifact_hash)])
        return True

    def _hydrate(
        self, component: Component, hashes: dict[str, ArtifactHash], directory: Path
    ) -> dict[str, tuple[ArtifactHash, Path | None]] | None:
        outputs: dict[str, tuple[ArtifactHash, Path | None]] = {}
        for name, artifact_hash in hashes.items():
            logger.debug(
                "Hydrating remote cache output %s for %s (%s)",
                name,
                component.name,
                artifact_hash,
            )
            if component.artifact_type == "docker_image":
                if self.image_exists(artifact_hash):
                    logger.info("Docker image is already available locally: %s", artifact_hash)
                elif not self.pull_images:
                    logger.info("Checking ECR for cached Docker image: %s", artifact_hash)
                    if self._find_image(component, artifact_hash) is None:
                        logger.debug("Docker image is not available in ECR: %s", artifact_hash)
                        return None
                    logger.info(
                        "Docker image is available in ECR but image pulling is disabled: %s",
                        artifact_hash,
                    )
                else:
                    logger.info("Checking ECR for cached Docker image to pull: %s", artifact_hash)
                    if not self._pull_image(component, artifact_hash):
                        logger.debug("Docker image is not available in ECR: %s", artifact_hash)
                        return None
                    logger.info("Pulled cached Docker image: %s", artifact_hash)
                outputs[name] = (artifact_hash, None)
                continue
            local = self.artifact_path(component, artifact_hash)
            if local.is_file():
                logger.info("Using local cached artifact %s for %s", artifact_hash, name)
                outputs[name] = (artifact_hash, local)
                continue
            downloaded = directory / artifact_hash
            for location in self.s3:
                logger.info(
                    "Checking remote artifact %s in %s",
                    artifact_hash,
                    location.location,
                )
                if self._download(
                    location, f"artifacts/{component.name}/{artifact_hash}", downloaded
                ):
                    if _file_hash(downloaded) != artifact_hash:
                        raise ComponentError(f"Cached artifact hash mismatch: {location.location}")
                    logger.info(
                        "Downloaded cached artifact %s for %s from %s",
                        artifact_hash,
                        name,
                        location.location,
                    )
                    outputs[name] = (artifact_hash, downloaded)
                    break
            else:
                logger.debug("Artifact %s is not available in remote S3 caches", artifact_hash)
                return None
        return outputs

    def lookup(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        hashes = super().lookup(component, source_hash)
        if hashes is not None and (
            component.artifact_type != "docker_image"
            or self.image_exists(hashes[component.name])
        ):
            return hashes
        with tempfile.TemporaryDirectory(prefix="torq-remote-cache-") as temporary:
            directory = Path(temporary)
            candidates = [None, *self.s3]
            for location in candidates:
                if location is None:
                    hashes = self.metadata_hashes(component, source_hash)
                    metadata = self.metadata_dir / component.name / f"{source_hash}.json"
                else:
                    staging = LocalCache(directory)
                    metadata = staging.metadata_dir / component.name / f"{source_hash}.json"
                    metadata.parent.mkdir(parents=True, exist_ok=True)
                    if not self._download(
                        location, f"metadata/{component.name}/{source_hash}.json", metadata
                    ):
                        continue
                    hashes = staging.metadata_hashes(component, source_hash)
                if hashes is None:
                    continue
                outputs = self._hydrate(component, hashes, directory)
                if outputs is not None:
                    # A hit only populates L1; it does not promote remote artifacts.
                    super().store(component, source_hash, outputs)
                    return hashes
                logger.warning("Remote cache output set is incomplete: %s", component.name)
        return None

    def lookup_available(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Checks local and remote output availability without materializing outputs."""
        with tempfile.TemporaryDirectory(prefix="torq-remote-cache-") as temporary:
            staging = LocalCache(Path(temporary))
            for location in [None, *self.s3]:
                if location is None:
                    hashes = self.metadata_hashes(component, source_hash)
                else:
                    metadata = staging.metadata_dir / component.name / f"{source_hash}.json"
                    metadata.parent.mkdir(parents=True, exist_ok=True)
                    if not self._download(
                        location, f"metadata/{component.name}/{source_hash}.json", metadata
                    ):
                        continue
                    hashes = staging.metadata_hashes(component, source_hash)
                if hashes is None:
                    continue
                if component.artifact_type == "docker_image":
                    artifact_hash = hashes[component.name]
                    available = self.image_exists(artifact_hash) or (
                        self._find_image(component, artifact_hash) is not None
                    )
                else:
                    available = all(
                        self.artifact_size(component, artifact_hash) is not None
                        for artifact_hash in hashes.values()
                    )
                if available:
                    if location is not None:
                        super().store_metadata(component, source_hash, {
                            name: (value, None) for name, value in hashes.items()
                        })
                    return hashes
                logger.warning("Remote cache output set is incomplete: %s", component.name)
        return None

    def lookup_hashes(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        hashes = super().lookup_hashes(component, source_hash)
        if hashes is not None:
            return hashes
        with tempfile.TemporaryDirectory(prefix="torq-remote-cache-") as temporary:
            for location in self.s3:
                staging = LocalCache(Path(temporary))
                metadata = staging.metadata_dir / component.name / f"{source_hash}.json"
                metadata.parent.mkdir(parents=True, exist_ok=True)
                if self._download(
                    location, f"metadata/{component.name}/{source_hash}.json", metadata
                ):
                    hashes = staging.metadata_hashes(component, source_hash)
                    if hashes is not None:
                        super().store_metadata(component, source_hash, {
                            name: (value, None) for name, value in hashes.items()
                        })
                    return hashes
        return None

    def artifact_size(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> int | None:
        local = super().artifact_size(component, artifact_hash)
        if local is not None:
            return local
        key = f"artifacts/{component.name}/{artifact_hash}"
        for location in self.s3:
            size = self._s3_object_size(location, key)
            if size is not None:
                return size
        return None

    def _s3_object_size(self, location: RemoteLocation, key: str) -> int | None:
        bucket, _, prefix = location.location.removeprefix("s3://").partition("/")
        object_key = f"{prefix}/{key}" if prefix else key
        try:
            head = self._get_s3_client().head_object(Bucket=bucket, Key=object_key)
        except ClientError as error:
            status_code = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status_code == 404 or error.response.get("Error", {}).get("Code") in (
                "NoSuchKey", "NotFound", "404"
            ):
                return None
            raise ComponentError(
                f"S3 lookup failed for s3://{bucket}/{object_key}: {error}"
            ) from error
        except BotoCoreError as error:
            raise ComponentError(
                f"S3 lookup failed for s3://{bucket}/{object_key}: {error}"
            ) from error
        return int(head["ContentLength"])

    def archive_locations(self, component: Component, artifact_hash: ArtifactHash) -> list[str]:
        """Returns configured S3 objects that currently contain this artifact."""
        key = f"artifacts/{component.name}/{artifact_hash}"
        return [
            f"{location.location}/{key}"
            for location in self.s3
            if self._s3_object_size(location, key) is not None
        ]

    def image_size(self, component: Component, artifact_hash: ArtifactHash) -> int | None:
        """Returns the compressed size reported by ECR, without pulling the image."""
        tag = f"{component.name}-{artifact_hash}"
        for location in self.ecr:
            size = self.image_size_at(location, tag)
            if size is not None:
                return size
        return None

    def image_size_at(self, location: RemoteLocation, tag: str) -> int | None:
        """Returns an ECR tag's compressed size without pulling the image."""
        registry, repository = location.location.split("/", 1)
        try:
            details = self._get_ecr_client(location).describe_images(
                registryId=registry.split(".")[0],
                repositoryName=repository,
                imageIds=[{"imageTag": tag}],
            )["imageDetails"]
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in (
                "ImageNotFoundException", "RepositoryNotFoundException"
            ):
                return None
            raise ComponentError(
                f"ECR lookup failed for {location.location}: {error}"
            ) from error
        except BotoCoreError as error:
            raise ComponentError(
                f"ECR lookup failed for {location.location}: {error}"
            ) from error
        if details:
            return int(details[0]["imageSizeInBytes"])
        return None

    def store(
        self,
        component: Component,
        source_hash: SourceHash,
        outputs: dict[str, tuple[ArtifactHash, Path | None]],
    ) -> None:
        errors: list[str] = []
        for location in (self.ecr if component.artifact_type == "docker_image" else self.s3):
            if not location.writable:
                continue
            try:
                for artifact_hash, artifact_file in outputs.values():
                    if component.artifact_type == "docker_image":
                        self._authenticate(location)
                        reference = f"{location.location}:{component.name}-{artifact_hash}"
                        _run(["docker", "tag", _local_image_tag(artifact_hash), reference])
                        _run(["docker", "push", reference], show_output=True)
                    else:
                        if artifact_file is None:
                            raise ComponentError(f"Missing file artifact for {component.name}")
                        self._upload(
                            location, f"artifacts/{component.name}/{artifact_hash}", artifact_file
                        )
            except ComponentError as error:
                errors.append(f"{location.location}: {error}")
        if not errors:
            with tempfile.TemporaryDirectory(prefix="torq-cache-metadata-") as temporary:
                staging = LocalCache(Path(temporary))
                staging.store_metadata(
                    component, source_hash, outputs,
                )
                key = f"metadata/{component.name}/{source_hash}.json"
                for location in self.s3:
                    if not location.writable:
                        continue
                    try:
                        self._upload(location, key, staging.root / key)
                    except ComponentError as error:
                        errors.append(f"{location.location}: {error}")
        if errors:
            raise ComponentError("Remote cache publication failed:\n" + "\n".join(errors))
        # Do not publish an L1 hit for an unsuccessful remote publication.
        super().store(component, source_hash, outputs)
