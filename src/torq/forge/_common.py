"""Build and cache repository components."""

from collections.abc import Generator
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, BinaryIO


try:
    import boto3
    import yaml
    from botocore.exceptions import BotoCoreError, ClientError
    from s3transfer.exceptions import RetriesExceededError
except ImportError as _import_error:
    sys.exit(
        f"torq-forge: missing or outdated Python dependency ({_import_error}).\n"
        "Install the required packages with:\n"
        "    python3 -m pip install --upgrade PyYAML boto3 s3transfer\n"
        "or run torq-forge from a virtual environment that provides them."
    )
try:
    from s3transfer.exceptions import S3DownloadFailedError
except ImportError:  # s3transfer < 0.11 (e.g. Ubuntu 24.04 apt) lacks this class

    class S3DownloadFailedError(Exception):
        pass

SourceHash = str

ArtifactHash = str

def _repository_root() -> Path:
    """Returns the Git worktree containing the current invocation."""
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=Path.cwd(),
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        return Path(result.stdout.strip()).resolve()
    return Path.cwd().resolve()


REPO_ROOT = _repository_root()

COMPONENT_DIR = Path(__file__).resolve().parent / "components"

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "torq_components"

logger = logging.getLogger("components")

# A Docker build sees its scratch directory here and its sources in CONTAINER_WORKTREE, whatever
# temporary directory holds them on the host. Paths that compilers and linkers write into outputs
# (debug information, __FILE__, RPATH) are then the same in every build, so the same sources give
# the same outputs.
CONTAINER_SCRATCH_DIR = Path("/torq-forge")
CONTAINER_WORKTREE = CONTAINER_SCRATCH_DIR / "source"

CONTAINER_BUILD_SCRIPT = """\
set -euo pipefail
uid=$1
gid=$2
shift 2
# Replace colliding names and IDs only in this disposable container.
accounts=$(mktemp)
trap 'rm -f "$accounts"' EXIT
awk -F: -v uid="$uid" '$1 != "torq-build" && $3 != uid' /etc/passwd > "$accounts"
cat "$accounts" > /etc/passwd
printf 'torq-build:x:%s:%s:Forge build user:%s:/bin/bash\\n' "$uid" "$gid" "$HOME" >> /etc/passwd
awk -F: -v gid="$gid" '$1 != "torq-build" && $3 != gid' /etc/group > "$accounts"
cat "$accounts" > /etc/group
printf 'torq-build:x:%s:\\n' "$gid" >> /etc/group
rm "$accounts"
trap - EXIT
export USER=torq-build LOGNAME=torq-build
exec setpriv --reuid="$uid" --regid="$gid" --clear-groups -- "$@"
"""

SCCACHE_BUILD_SCRIPT = """\
set -euo pipefail
finish() {
    local status=$?
    sccache --show-stats || { if (( status == 0 )); then status=1; fi; }
    sccache --stop-server || { if (( status == 0 )); then status=1; fi; }
    exit "$status"
}
sccache --start-server
trap finish EXIT
sccache --zero-stats
sccache --show-stats
bash "$@"
"""


class ComponentError(Exception):
    """An expected component configuration or build failure."""


@contextmanager
def _timed(label: str) -> Generator[None, None, None]:
    """Logs the elapsed wall time of the enclosed block at debug level."""
    start = time.monotonic()
    try:
        yield
    finally:
        logger.debug("TIMING %s: %.2fs", label, time.monotonic() - start)


def _local_image_tag(artifact_hash: ArtifactHash) -> str:
    """Returns the local tag under which the image with this config digest is kept."""
    return f"torq-component-image:{artifact_hash}"


def _image_config_digest(reference: str) -> ArtifactHash:
    """Returns the image config digest, which is stable across image stores.

    The daemon's image ID may be a manifest or index digest (containerd image store),
    which changes when the image is re-encoded, so the config is read from the
    manifest of `docker save` instead.
    """
    with subprocess.Popen(
        ["docker", "save", reference], stdout=subprocess.PIPE
    ) as process:
        try:
            assert process.stdout is not None
            with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
                for member in archive:
                    if member.name != "manifest.json":
                        continue
                    stream = archive.extractfile(member)
                    assert stream is not None
                    manifest = json.load(stream)
                    if len(manifest) != 1:
                        raise ComponentError(f"Unexpected image manifest for {reference}")
                    config = PurePosixPath(manifest[0]["Config"]).name
                    return config.removesuffix(".json")
        except (tarfile.TarError, KeyError, ValueError, TypeError) as error:
            raise ComponentError(f"Cannot read config digest of {reference}: {error}") from error
        finally:
            process.kill()
    raise ComponentError(f"Image {reference} has no manifest.json")


def _run(
    command: list[str],
    *,
    cwd: Path | None = None,
    env=None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    show_output: bool = False,
) -> str:
    """Runs a command, optionally streaming its output, and raises on failure."""
    try:
        with _timed("command " + " ".join(command)[:200]):
            result = subprocess.run(
                command,
                cwd=cwd,
                env=env,
                check=True,
                stdin=stdin,
                stdout=(
                    stdout
                    if stdout is not None
                    else None if show_output else subprocess.PIPE
                ),
                stderr=None if show_output else subprocess.PIPE,
                text=True,
            )
    except FileNotFoundError as error:
        raise ComponentError(f"Required command not found: {command[0]}") from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or error.stdout or "").strip()
        command_text = " ".join(command)
        raise ComponentError(
            f"Command failed ({error.returncode}): {command_text}"
            + (f"\n{detail}" if detail else "")
        ) from error
    return "" if stdout is not None or show_output else result.stdout.strip()


def _human_size(size: int) -> str:
    """Formats a byte count using binary units, e.g. 1.5 MiB."""
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024:
            return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def _write_json_output(path: Path, value: Any) -> None:
    """Writes machine-readable command output to a file."""
    try:
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")
    except OSError as error:
        raise ComponentError(f"Unable to write JSON output to {path}: {error}") from error


def _validate_relative_path(value: Any, description: str) -> str:
    """Validates and normalizes a manifest path that must stay inside the repository."""
    if not isinstance(value, str) or not value:
        raise ComponentError(f"{description} must be a non-empty relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ComponentError(f"{description} must stay within the repository: {value}")
    normalized = path.as_posix()
    if normalized in ("", "."):
        raise ComponentError(f"{description} must not refer to the repository root")
    return normalized


def _is_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value not in (".", "..")
        and re.fullmatch(r"[A-Za-z0-9_.-]+", value) is not None
    )


def _dependency_parts(reference: str) -> tuple[str, str]:
    name, _, artifact = reference.partition(":")
    return name, artifact or name


def _file_hash(path: Path) -> ArtifactHash:
    """Returns the SHA-256 of a file's contents."""
    digest = hashlib.sha256()
    with path.open("rb") as artifact:
        for chunk in iter(lambda: artifact.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _terminal_status(value: str) -> str:
    """Adds terminal color to comparison statuses when stdout supports it."""
    if (
        not sys.stdout.isatty()
        or os.environ.get("NO_COLOR")
        or os.environ.get("TERM") == "dumb"
    ):
        return value
    color = (
        "32" if value.startswith(("unchanged", "added"))
        else "31" if value.startswith(("changed", "removed"))
        else "33"
    )
    return f"\033[{color}m{value}\033[0m"
