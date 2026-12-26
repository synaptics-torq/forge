import base64
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from types import SimpleNamespace
import pytest

FORGE_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = FORGE_ROOT / "src"
sys.path.insert(0, str(SOURCE_ROOT))

from torq.forge import _common, cache, cli, component, git_objects, project, remote_cache

_common.REPO_ROOT = FORGE_ROOT
cli.REPO_ROOT = FORGE_ROOT


class _ForgeModuleProxy:
    def __init__(self, modules: tuple[object, ...]):
        object.__setattr__(self, "_modules", modules)
        for module in modules:
            for name, value in vars(module).items():
                if not name.startswith("__"):
                    self.__dict__.setdefault(name, value)

    def __getattr__(self, name: str):
        for module in self._modules:
            try:
                return getattr(module, name)
            except AttributeError:
                continue
        raise AttributeError(name)

    def __setattr__(self, name: str, value: object) -> None:
        targets = [
            module for module in self._modules
            if hasattr(module, name)
        ]
        if not targets:
            raise AttributeError(name)
        for module in targets:
            setattr(module, name, value)
        object.__setattr__(self, name, value)


components = _ForgeModuleProxy(
    (_common, cache, component, git_objects, project, remote_cache, cli)
)


def _source_hash(project, name: str) -> str | None:
    """Returns a component's source hash, or None if a dependency has no recorded outputs."""
    component = project.component(name)
    cached = project.cache.lookup_source_hash(component)
    if cached is not None:
        return cached
    resolution = components._Resolution(project, [name])
    hashes = resolution._dependency_hashes(component, resolution.hashes)
    return None if hashes is None else project.source_hash(component, hashes)


def _artifact_path(project, reference: str) -> Path | None:
    """Returns the cached file of a component or component:artifact, fetching it if remote."""
    name, artifact = components._dependency_parts(reference)
    component = project.component(name)
    hashes = project.cache.lookup_hashes(component, _source_hash(project, name))
    return None if hashes is None else project.cache.fetch_artifact(component, hashes[artifact])


def _remove_from_local_cache(project, name: str) -> None:
    """Removes a component's artifacts and records from the local cache only."""
    for directory in ("artifacts", "metadata", "source-ids"):
        shutil.rmtree(project.cache.root / directory / name, ignore_errors=True)


def _write_image_component(directory: Path, repo: Path) -> None:
    """Writes a docker_image manifest and its Dockerfile in a component directory."""
    dockerfile = directory / "Dockerfile"
    dockerfile.write_text("FROM scratch\n")
    (directory / "manifest.yml").write_text(
        f"type: docker_image\ndockerfile: {dockerfile.relative_to(repo).as_posix()}\n"
    )


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _commit(repo: Path, message: str) -> None:
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", message)


def _create_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "component-test@example.invalid")
    _git(repo, "config", "user.name", "Component Test")

    base = repo / "build/components/base"
    app = repo / "build/components/app"
    base.mkdir(parents=True)
    app.mkdir(parents=True)
    (base / "manifest.yml").write_text(
        "type: archive\nartifact: base-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
    )
    (base / "build.sh").write_text(
        "#!/bin/bash\nset -e\nprintf first > base-output\n"
    )
    (app / "manifest.yml").write_text(
        "type: archive\nartifact: app-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
        "dependencies:\n  - base\n"
    )
    (app / "build.sh").write_text(
        '#!/bin/bash\nset -e\ncat "$TORQ_COMPONENT_DEP_BASE" > app-output\n'
    )
    _commit(repo, "initial components")


@pytest.fixture
def remote_storage(monkeypatch: pytest.MonkeyPatch):
    objects: dict[str, bytes] = {}
    # when each object was uploaded or copied, and the days after which a bucket expires them
    modified: dict[str, datetime] = {}
    expire_days: dict[str, int] = {}
    copy_failures: set[str] = set()
    images: dict[str, str] = {}
    local_images: set[str] = set()
    calls: list[list[str]] = []
    failures: set[str] = set()
    original_run = components._run

    def client_error(code: str, operation: str) -> components.ClientError:
        status = 404 if code in ("NoSuchKey", "NotFound", "404") else 403
        return components.ClientError(
            {
                "Error": {"Code": code, "Message": code},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            operation,
        )

    class FakeS3:
        def head_bucket(self, *, Bucket: str) -> None:
            calls.append(["s3", "head_bucket", Bucket])
            if Bucket in failures:
                raise client_error("AccessDenied", "HeadBucket")

        def head_object(self, *, Bucket: str, Key: str) -> dict[str, int]:
            url = f"s3://{Bucket}/{Key}"
            calls.append(["s3", "head_object", url])
            if Bucket in failures:
                raise client_error("AccessDenied", "HeadObject")
            if url not in objects:
                raise client_error("NoSuchKey", "HeadObject")
            head = {
                "ContentLength": len(objects[url]),
                "LastModified": modified.setdefault(url, datetime.now(timezone.utc)),
            }
            if Bucket in expire_days:
                # S3 rounds the expiry date to the next midnight UTC
                expiry = (head["LastModified"] + timedelta(days=expire_days[Bucket] + 1)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                head["Expiration"] = (
                    f'expiry-date="{format_datetime(expiry, usegmt=True)}", rule-id="expire"'
                )
            return head

        def download_file(self, bucket: str, key: str, filename: str) -> None:
            url = f"s3://{bucket}/{key}"
            calls.append(["s3", "download_file", url])
            if bucket in failures:
                raise client_error("AccessDenied", "GetObject")
            if url not in objects:
                raise client_error("NoSuchKey", "GetObject")
            Path(filename).write_bytes(objects[url])

        def upload_file(self, filename: str, bucket: str, key: str) -> None:
            url = f"s3://{bucket}/{key}"
            calls.append(["s3", "upload_file", url])
            if bucket in failures:
                raise client_error("AccessDenied", "PutObject")
            objects[url] = Path(filename).read_bytes()
            modified[url] = datetime.now(timezone.utc)

        def copy(self, CopySource: dict[str, str], Bucket: str, Key: str, ExtraArgs=None) -> None:
            source = f"s3://{CopySource['Bucket']}/{CopySource['Key']}"
            url = f"s3://{Bucket}/{Key}"
            calls.append(["s3", "copy", source, url])
            if url in copy_failures:
                raise client_error("AccessDenied", "CopyObject")
            if source == url and (ExtraArgs or {}).get("MetadataDirective") != "REPLACE":
                raise client_error("InvalidRequest", "CopyObject")
            objects[url] = objects[source]
            modified[url] = datetime.now(timezone.utc)

    class FakeECR:
        def __init__(self, region: str):
            self.region = region

        def get_authorization_token(self, registryIds: list[str]) -> dict[str, object]:
            calls.append(["ecr", "get_authorization_token", self.region, registryIds[0]])
            token = base64.b64encode(b"AWS:test-password").decode()
            return {"authorizationData": [{"authorizationToken": token}]}

        def batch_get_image(
            self,
            *,
            registryId: str,
            repositoryName: str,
            imageIds: list[dict[str, str]],
        ) -> dict[str, object]:
            tag = imageIds[0].get("imageTag")
            registry = (
                f"{registryId}.dkr.ecr.{self.region}.amazonaws.com/{repositoryName}"
            )
            reference = f"{registry}:{tag}"
            if tag is None:
                reference = next(
                    (reference for reference in images
                     if reference.startswith(f"{registry}:")
                     and "sha256:" + hashlib.sha256(images[reference].encode()).hexdigest()
                     == imageIds[0]["imageDigest"]),
                    reference,
                )
            calls.append(["ecr", "batch_get_image", registry, tag])
            image = {}
            if reference in images:
                digest = "sha256:" + hashlib.sha256(images[reference].encode()).hexdigest()
                images[f"{registry}@{digest}"] = images[reference]
                image = {
                    "imageId": {"imageDigest": digest},
                    "imageManifest": json.dumps({"config": {"digest": images[reference]}}),
                }
            return {
                "images": [image] if reference in images else [],
                "failures": [] if reference in images else [
                    {"failureCode": "ImageNotFound"}
                ],
            }

    s3_client = FakeS3()

    def boto_client(service: str, **kwargs):
        if service == "s3":
            return s3_client
        if service == "ecr":
            return FakeECR(kwargs["region_name"])
        raise AssertionError(f"Unexpected boto3 client: {service}")

    monkeypatch.setattr(components.boto3, "client", boto_client)

    def run(command, **kwargs):
        if command[:2] not in (
            ["docker", "login"], ["docker", "tag"], ["docker", "push"],
            ["docker", "pull"],
        ) and not (
            command[:3] == ["docker", "image", "inspect"]
            and command[-1] in images
        ):
            return original_run(command, **kwargs)
        # Hub pulls still use the existing fake Docker.
        if command[:2] == ["docker", "pull"] and ".dkr.ecr." not in command[-1]:
            return original_run(command, **kwargs)
        calls.append(command)
        if command[:2] == ["docker", "login"]:
            assert kwargs["stdin"].read() == b"test-password"
        elif command[:2] == ["docker", "tag"]:
            source = command[-2]
            images[command[-1]] = images.get(
                source, source.replace("torq-component-image:", "sha256:")
            )
        elif command[:2] == ["docker", "pull"]:
            local_images.add(images[command[-1]])
        elif command[:3] == ["docker", "image", "inspect"]:
            return images[command[-1]]
        return ""

    monkeypatch.setattr(components, "_run", run)
    return SimpleNamespace(
        objects=objects, images=images, local_images=local_images,
        calls=calls, failures=failures, modified=modified, expire_days=expire_days,
        copy_failures=copy_failures,
    )

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Minimal docker stand-in: records calls and runs containers on the host."""
import hashlib, io, json, os, subprocess, sys, tarfile
from pathlib import Path

state_path = Path(os.environ["FAKE_DOCKER_STATE"])
state = json.loads(state_path.read_text())
state["calls"].append(sys.argv[1:])
images = state["images"]
command, *args = sys.argv[1:]
status = 0
if command == "build":
    if args[-1] == "-":
        context = sys.stdin.buffer.read()
    else:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            archive.add(args[-1], arcname=".")
        context = buffer.getvalue()
    with tarfile.open(fileobj=io.BytesIO(context)) as archive:
        state["build_files"] = {
            entry.name: archive.extractfile(entry).read().decode(errors="replace")
            for entry in archive.getmembers() if entry.isfile()
        }
    images[args[args.index("--tag") + 1]] = (
        "sha256:" + hashlib.sha256(context).hexdigest()
    )
elif command == "image":
    if args[0] == "ls":
        for image_id in dict.fromkeys(images.values()):
            print(image_id)
    else:
        reference = args[-1]
        image_id = reference if reference in images.values() else images.get(reference)
        if image_id:
            print(image_id)
        else:
            status = 1
elif command == "pull":
    images[args[-1]] = "sha256:" + hashlib.sha256(args[-1].encode()).hexdigest()
elif command == "tag":
    images[args[1]] = images[args[0]]
elif command == "save":
    data = json.dumps([{"Config": images[args[-1]].removeprefix("sha256:") + ".json"}]).encode()
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        entry = tarfile.TarInfo("manifest.json")
        entry.size = len(data)
        archive.addfile(entry, io.BytesIO(data))
elif command == "load":
    image_id = Path(args[args.index("--input") + 1]).read_text()
    images[image_id] = image_id
elif command == "run":
    environment = {"PATH": os.environ["PATH"]}
    volumes = {}
    while args[0].startswith("-"):
        option = args.pop(0)
        if option.startswith("--env="):
            key, separator, value = option.removeprefix("--env=").partition("=")
            if not separator:
                value = os.environ[key]
            environment[key] = value
        elif option.startswith("--workdir="):
            workdir = option.removeprefix("--workdir=")
        elif option.startswith("--volume="):
            host, target = option.removeprefix("--volume=").split(":")[:2]
            volumes[target] = host
    state["run_images"].append(args.pop(0))
    state.setdefault("run_environments", []).append(dict(environment))

    # The container runs on the host: move paths under the mount points back to the host.
    def on_host(value):
        for target in sorted(volumes, key=len, reverse=True):
            if value == target:
                return volumes[target]
            value = value.replace(target + "/", volumes[target] + "/")
        return value

    if args[:2] == ["bash", "-c"] and args[3] == "torq-forge-user":
        args = args[6:]
    environment = {key: on_host(value) for key, value in environment.items()}
    status = subprocess.run(
        [on_host(arg) for arg in args], cwd=on_host(workdir), env=environment
    ).returncode
state_path.write_text(json.dumps(state))
sys.exit(status)
'''


def _install_fake_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    images: dict[str, str],
    *,
    bin_dir: Path | None = None,
) -> Path:
    bin_dir = bin_dir or tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    state = tmp_path / "docker-state.json"
    state.write_text(json.dumps({"calls": [], "images": images, "run_images": []}))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    return state


@pytest.fixture(autouse=True)
def _fake_docker_for_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("TORQ_FORGE_CONFIG", raising=False)
    _install_fake_docker(
        tmp_path, monkeypatch, {}, bin_dir=tmp_path / "fake-docker-bin"
    )


@pytest.fixture
def fake_sccache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "sccache-bin"
    bin_dir.mkdir()
    log = tmp_path / "sccache-calls.jsonl"
    executable = bin_dir / "sccache"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"with open({str(log)!r}, 'a') as log:\n"
        "    log.write(json.dumps({'command': sys.argv[1], 'environment': "
        "{k: v for k, v in os.environ.items() if k.startswith('SCCACHE_')}}) + '\\n')\n"
        f"commands = [json.loads(line)['command'] for line in "
        f"Path({str(log)!r}).read_text().splitlines()]\n"
        "if os.environ.get('SCCACHE_TEST_FAIL') in (\n"
        "    sys.argv[1], f'{sys.argv[1]}:{commands.count(sys.argv[1])}',\n"
        "):\n"
        "    print('sccache test failure', file=sys.stderr)\n"
        "    sys.exit(19)\n"
        "if sys.argv[1] == '--show-stats':\n"
        "    print('Compile requests 1')\n"
    )
    executable.chmod(0o755)
    for key in os.environ:
        if key.startswith("SCCACHE_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


