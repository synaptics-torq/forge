from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any


from ._common import (
    ArtifactHash, ComponentError, SourceHash, S3DownloadFailedError, BotoCoreError,
    ClientError, RetriesExceededError, _file_hash, _local_image_tag, _run, logger,
    boto3, yaml,
)
from .cache import (
    LocalCache, _json_text, _metadata_key, _metadata_record, _parse_metadata, _parse_source_id,
)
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


# A hit keeps its S3 objects for at least this long (see README.md, "Expiring S3 caches"): the
# jobs that read its manifest download them later.
RUN_MARGIN = timedelta(days=1)


def _s3_object(location: RemoteLocation, key: str) -> tuple[str, str]:
    """The bucket and object key of key in an S3 cache."""
    bucket, _, prefix = location.location.removeprefix("s3://").partition("/")
    return bucket, f"{prefix}/{key}" if prefix else key


def _expiry_date(head: dict[str, Any]) -> datetime | None:
    """When a lifecycle rule of its bucket expires an object, from its HeadObject response."""
    match = re.search(r'expiry-date="([^"]+)"', head.get("Expiration") or "")
    if match is None:
        return None
    try:
        return parsedate_to_datetime(match.group(1))
    except (TypeError, ValueError):
        logger.warning("Unknown S3 expiry date: %s", head["Expiration"])
        return None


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


class Cache(LocalCache):
    """
    The local cache, backed by the configured S3 caches (metadata, source IDs and archives) and
    ECR caches (Docker images), if any.
    """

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

    def _remote_texts(self, key: str) -> Iterator[tuple[str, str]]:
        """Yields the URL and text of key in each S3 cache that has it, in order."""
        for location in self.s3:
            with tempfile.TemporaryDirectory(prefix="torq-remote-cache-") as temporary:
                path = Path(temporary) / "object"
                if not self._download(location, key, path):
                    continue
                text = path.read_text(encoding="utf-8")
            yield f"{location.location}/{key}", text

    def _upload_text(self, key: str, text: str) -> list[str]:
        """Uploads text to every writable S3 cache and returns the errors."""
        errors: list[str] = []
        with tempfile.TemporaryDirectory(prefix="torq-remote-cache-") as temporary:
            path = Path(temporary) / "object"
            path.write_text(text, encoding="utf-8")
            for location in self.s3:
                if not location.writable:
                    continue
                try:
                    self._upload(location, key, path)
                except ComponentError as error:
                    errors.append(f"{location.location}: {error}")
        return errors

    def lookup_source_hash(self, component: Component) -> SourceHash | None:
        source_hash = super().lookup_source_hash(component)
        if source_hash is not None:
            return source_hash
        key = self.source_id_key(component)
        for where, text in self._remote_texts(key):
            source_hash = _parse_source_id(text, key, where)
            super().store_source_hash(component, source_hash)
            return source_hash
        return None

    def store_source_hash(
        self, component: Component, source_hash: SourceHash, *, publish: bool = False,
    ) -> None:
        if publish:
            key = self.source_id_key(component)
            errors = self._upload_text(key, _json_text({"key": key, "source_hash": source_hash}))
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

    def download_verified(
        self, locations: list[RemoteLocation], key: str, artifact_hash: ArtifactHash,
        destination: Path,
    ) -> bool:
        """Downloads key from the first location that has it, if its SHA-256 is artifact_hash."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            downloaded = Path(temporary.name)
        try:
            for location in locations:
                if self._download(location, key, downloaded):
                    if _file_hash(downloaded) != artifact_hash:
                        raise ComponentError(f"Cached artifact hash mismatch: {location.location}")
                    os.replace(downloaded, destination)
                    return True
            return False
        finally:
            downloaded.unlink(missing_ok=True)

    def fetch_artifact(
        self, component: Component, artifact_hash: ArtifactHash
    ) -> Path | None:
        """Returns the path of a cached file artifact, downloading it if needed, or None."""
        local = super().fetch_artifact(component, artifact_hash)
        if local is not None:
            return local
        destination = self.artifact_path(component, artifact_hash)
        key = f"artifacts/{component.name}/{artifact_hash}"
        if not self.download_verified(self.s3, key, artifact_hash, destination):
            return None
        return destination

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

    def _metadata(
        self, component: Component, source_hash: SourceHash,
    ) -> Iterator[tuple[dict[str, ArtifactHash], bool]]:
        """Yields the recorded output hashes, local first, then each S3 cache's, and if remote."""
        hashes = self.metadata_hashes(component, source_hash)
        if hashes is not None:
            yield hashes, False
        for where, text in self._remote_texts(_metadata_key(component, source_hash)):
            yield _parse_metadata(component, source_hash, text, where), True

    def _keep_metadata(
        self, component: Component, source_hash: SourceHash, hashes: dict[str, ArtifactHash],
    ) -> None:
        super().store_metadata(
            component, source_hash, {name: (value, None) for name, value in hashes.items()}
        )

    def lookup_hashes(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Returns recorded output hashes without checking or fetching the outputs."""
        for hashes, remote in self._metadata(component, source_hash):
            if remote:
                self._keep_metadata(component, source_hash, hashes)
            return hashes
        return None

    def lookup_available(
        self, component: Component, source_hash: SourceHash
    ) -> dict[str, ArtifactHash] | None:
        """Checks local and remote output availability without fetching the outputs."""
        for hashes, remote in self._metadata(component, source_hash):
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
                if remote:
                    self._keep_metadata(component, source_hash, hashes)
                return hashes
            logger.warning("Cache output set is incomplete: %s", component.name)
        return None

    def keep_unexpired(
        self, component: Component, source_hash: SourceHash, hashes: dict[str, ArtifactHash],
    ) -> None:
        """
        Keeps the S3 objects of a hit that a manifest lists from expiring while the runs that read
        the manifest use them.
        """
        if not any(location.writable for location in self.s3):
            return
        self._keep_object_unexpired(_metadata_key(component, source_hash))
        if component.artifact_type != "docker_image":
            for artifact_hash in hashes.values():
                self._keep_object_unexpired(f"artifacts/{component.name}/{artifact_hash}")

    def _keep_object_unexpired(self, key: str) -> None:
        """
        If a lifecycle rule of their buckets expires the copies of key, keeps one for RUN_MARGIN
        at least (see README.md, "Expiring S3 caches"): copies it onto itself in the writable
        caches once half its lifetime has passed, which restarts it, or into the first writable
        cache if read-only caches alone have it. A failed copy is only a warning: the hit can
        still be used until the object expires.
        """
        now = datetime.now(timezone.utc)
        copies = [
            (location, head) for location in self.s3
            if (head := self._s3_head(location, key)) is not None
        ]
        kept = False
        for location, head in copies:
            expiry = _expiry_date(head)
            if expiry is None:
                return
            age, lifetime = now - head["LastModified"], expiry - head["LastModified"]
            if location.writable and (age > lifetime / 2 or expiry - now < RUN_MARGIN):
                kept = self._copy(location, location, key) or kept
            elif expiry - now >= RUN_MARGIN:
                kept = True
        if copies and not kept and not any(location.writable for location, _ in copies):
            writable = next(location for location in self.s3 if location.writable)
            self._copy(copies[0][0], writable, key)

    def _copy(self, source: RemoteLocation, destination: RemoteLocation, key: str) -> bool:
        """Copies key between S3 caches, or onto itself, within S3; False, with a warning, if not."""
        source_object = _s3_object(source, key)
        bucket, object_key = _s3_object(destination, key)
        # S3 copies an object onto itself only to change its metadata; Forge stores none, so
        # replacing it with none changes nothing else
        same = source_object == (bucket, object_key)
        try:
            self._get_s3_client().copy(
                {"Bucket": source_object[0], "Key": source_object[1]}, bucket, object_key,
                ExtraArgs={"MetadataDirective": "REPLACE"} if same else None,
            )
        except (ClientError, BotoCoreError, RetriesExceededError) as error:
            logger.warning("S3 copy failed for s3://%s/%s: %s", bucket, object_key, error)
            return False
        logger.info("Kept s3://%s/%s from expiring", bucket, object_key)
        return True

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
        head = self._s3_head(location, key)
        return None if head is None else int(head["ContentLength"])

    def _s3_head(self, location: RemoteLocation, key: str) -> dict[str, Any] | None:
        """The HeadObject response of key in an S3 cache, or None if it does not have it."""
        bucket, object_key = _s3_object(location, key)
        try:
            return self._get_s3_client().head_object(Bucket=bucket, Key=object_key)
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

    def archive_locations(self, component: Component, artifact_hash: ArtifactHash) -> list[str]:
        """Returns configured S3 objects that currently contain this artifact."""
        key = f"artifacts/{component.name}/{artifact_hash}"
        return [
            f"{location.location}/{key}"
            for location in self.s3
            if self._s3_object_size(location, key) is not None
        ]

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
            errors = self._upload_text(
                _metadata_key(component, source_hash),
                _json_text(_metadata_record(component, source_hash, outputs)),
            )
        if errors:
            raise ComponentError("Remote cache publication failed:\n" + "\n".join(errors))
        # Do not publish an L1 hit for an unsuccessful remote publication.
        super().store(component, source_hash, outputs)
