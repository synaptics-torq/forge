from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import os
import pytest
import subprocess
import sys
import yaml

from .support import (
    _commit,
    _create_repo,
    _install_fake_docker,
    components,
)


def test_build_runs_in_hub_docker_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    monkeypatch.setenv("HOST_ONLY", "leaked")
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "build.sh").write_text(
        'set -e\nprintf "%s:%s" first "${HOST_ONLY:-unset}" > base-output\n'
    )
    _commit(repo, "build base in docker")

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    resolved = project.build(["base"])["base"]

    assert project.cache.artifact_path(
        resolved.component, resolved.artifact_hash
    ).read_text() == "first:unset"
    recorded = json.loads(state.read_text())
    assert recorded["run_images"] == ["ubuntu:24.04"]
    assert [call[0] for call in recorded["calls"]].count("pull") == 1
    run_call = next(call for call in recorded["calls"] if call[0] == "run")
    assert "--user=0:0" in run_call
    assert "--entrypoint=" in run_call


def test_named_dependency_artifacts_have_valid_read_only_docker_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        "type: archive\nartifacts:\n  selected: base-output\n  other: other-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
    )
    (base / "build.sh").write_text(
        "set -eu\nprintf selected > base-output\nprintf other > other-output\n"
    )
    app = repo / "build/components/app"
    (app / "manifest.yml").write_text(
        "type: archive\nartifact: app-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
        "dependencies:\n  - base:selected\n  - base:other\n"
    )
    (app / "build.sh").write_text(
        'set -eu\ncat "$TORQ_COMPONENT_DEP_BASE_SELECTED" '
        '"$TORQ_COMPONENT_DEP_BASE_OTHER" > app-output\n'
    )
    _commit(repo, "use named dependencies")

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    result = project.build(["app"])["app"]
    assert project.cache.artifact_path(result.component, result.artifact_hash).read_text() == (
        "selectedother"
    )
    run_call = [call for call in json.loads(state.read_text())["calls"] if call[0] == "run"][-1]
    paths = [
        next(arg.split("=", 2)[2] for arg in run_call if arg.startswith(f"--env={key}="))
        for key in ("TORQ_COMPONENT_DEP_BASE_SELECTED", "TORQ_COMPONENT_DEP_BASE_OTHER")
    ]
    assert len(set(paths)) == 2
    for path in paths:
        assert path.startswith(f"{components.CONTAINER_SCRATCH_DIR}/dependencies/")
        volume = next(arg for arg in run_call if arg.endswith(f":{path}:ro"))
        assert volume.count(":") == 2


def test_docker_builds_see_fixed_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Docker builds see their sources, scratch directory and dependencies at fixed paths, so that
    paths written into outputs don't depend on the host's temporary directory.
    """
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    result = project.build(["app"])["app"]
    assert project.cache.artifact_path(result.component, result.artifact_hash).read_text() == (
        "first"
    )

    recorded = json.loads(state.read_text())
    run_calls = [call for call in recorded["calls"] if call[0] == "run"]
    assert len(run_calls) == 2
    for run_call in run_calls:
        scratch_volume = next(
            arg for arg in run_call if arg.endswith(f":{components.CONTAINER_SCRATCH_DIR}")
        )
        scratch_dir = scratch_volume.removeprefix("--volume=").split(":")[0]
        assert Path(scratch_dir).name.startswith("torq-")
        assert f"--workdir={components.CONTAINER_WORKTREE}" in run_call
        assert not any(
            scratch_dir in arg for arg in run_call if not arg.startswith("--volume=")
        )
    environment = recorded["run_environments"][-1]
    assert environment["HOME"] == str(components.CONTAINER_SCRATCH_DIR / "home")
    assert environment["TORQ_COMPONENT_DEP_BASE"] == str(
        components.CONTAINER_SCRATCH_DIR / "dependencies/base"
    )
    assert json.loads(environment["TORQ_COMPONENT_DEPENDENCIES"]) == {
        "base": environment["TORQ_COMPONENT_DEP_BASE"],
    }


def test_container_script_sees_only_declared_repository_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        (base / "manifest.yml").read_text() + "sources: [inputs/selected.txt]\n"
    )
    (base / "build.sh").write_text(
        "set -eu\n"
        "test -f build/components/base/manifest.yml\n"
        "test -f inputs/selected.txt\n"
        "test ! -e inputs/other.txt\n"
        "test ! -e build/components/app/manifest.yml\n"
        "test ! -e build/components/base/undeclared-link\n"
        "test ! -e .git\n"
        "cat inputs/selected.txt > base-output\n"
    )
    (repo / "inputs").mkdir()
    (repo / "inputs/selected.txt").write_text("selected\n")
    (repo / "inputs/other.txt").write_text("undeclared\n")
    (base / "undeclared-link").symlink_to("../../../inputs/other.txt")
    _commit(repo, "add declared and undeclared inputs")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    result = project.build(["base"])["base"]
    assert project.cache.artifact_path(result.component, result.artifact_hash).read_text() == "selected\n"
    run_call = next(call for call in json.loads(state.read_text())["calls"] if call[0] == "run")
    assert not any(str(project.objects.module_dir) in arg for arg in run_call)


def test_docker_build_does_not_reuse_unrestricted_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    component = project.component("base")
    inputs = project.source_inputs(component, {})
    del inputs["docker_inputs"]
    old_hash = hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    output = tmp_path / "old-output"
    output.write_text("unrestricted\n")
    project.cache.store(component, old_hash, {
        "base": (components._file_hash(output), output),
    })
    old_variant = hashlib.sha256(json.dumps(
        {"version": 2, "parameters": project.source_parameters(component)},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    old_key = f"source-ids/base/{project.commit}/{old_variant}.json"
    with monkeypatch.context() as old_index:
        old_index.setattr(project.cache, "source_id_key", lambda _: old_key)
        project.cache.store_source_hash(component, old_hash)

    result = project.build(["base"])["base"]
    assert result.source_hash != old_hash
    assert project.cache.artifact_path(component, result.artifact_hash).read_text() == "first"


def test_sccache_environment_is_not_passed_or_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    expected = project.source_hash_for("base")

    monkeypatch.setenv("SCCACHE_BUCKET", "bucket")
    monkeypatch.setenv("SCCACHE_REGION", "eu-west-1")
    monkeypatch.setenv("SCCACHE_S3_KEY_PREFIX", "prefix")
    assert project.source_hash_for("base") == expected
    project.build(["base"])

    environment = json.loads(state.read_text())["run_environments"][0]
    assert "SCCACHE_BUCKET" not in environment
    assert "SCCACHE_REGION" not in environment
    assert "SCCACHE_S3_KEY_PREFIX" not in environment


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(
    ("failure", "build_status", "expected_status", "expected_commands"),
    [
        (None, 0, 0, [
            "--start-server", "--zero-stats", "--show-stats", "--compile",
            "--show-stats", "--stop-server",
        ]),
        (None, 23, 23, [
            "--start-server", "--zero-stats", "--show-stats", "--compile",
            "--show-stats", "--stop-server",
        ]),
        ("--start-server", 0, 19, ["--start-server"]),
        ("--zero-stats", 0, 19, [
            "--start-server", "--zero-stats", "--show-stats", "--stop-server",
        ]),
        ("--show-stats", 0, 19, [
            "--start-server", "--zero-stats", "--show-stats",
            "--show-stats", "--stop-server",
        ]),
        ("--stop-server", 0, 1, [
            "--start-server", "--zero-stats", "--show-stats", "--compile",
            "--show-stats", "--stop-server",
        ]),
        ("--show-stats:2", 0, 1, [
            "--start-server", "--zero-stats", "--show-stats", "--compile",
            "--show-stats", "--stop-server",
        ]),
        ("--show-stats:2", 23, 23, [
            "--start-server", "--zero-stats", "--show-stats", "--compile",
            "--show-stats", "--stop-server",
        ]),
    ],
)
def test_sccache_build_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_sccache: Path,
    capfd: pytest.CaptureFixture[str], native: bool, failure: str | None,
    build_status: int, expected_status: int, expected_commands: list[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    manifest = yaml.safe_load((base / "manifest.yml").read_text())
    manifest["sccache"] = True
    if native:
        del manifest["docker_image"]
        manifest["runner"] = "macos-26" if sys.platform == "darwin" else "ubuntu-24.04"
    (base / "manifest.yml").write_text(yaml.safe_dump(manifest))
    (base / "build.sh").write_text(
        f"set -e\nsccache --compile\nprintf first > base-output\nexit {build_status}\n"
    )
    _commit(repo, "enable sccache")
    if failure:
        monkeypatch.setenv("SCCACHE_TEST_FAIL", "ignored")
    project = components.Project(
        repo, tmp_path / "cache", "HEAD",
        sccache_environment={"SCCACHE_TEST_FAIL": failure} if failure else {},
    )
    if expected_status:
        with pytest.raises(
            components.ComponentError, match=rf"Command failed \({expected_status}\)"
        ):
            project.build(["base"])
        assert not project.check_cache(["base"])
    else:
        project.build(["base"])
        assert project.artifact_path_for("base").read_text() == "first"
        project.build(["base"])  # Cache hits must not start another daemon.

    calls = [json.loads(line) for line in fake_sccache.read_text().splitlines()]
    assert [call["command"] for call in calls] == expected_commands
    environment = calls[0]["environment"]
    worktree = next((tmp_path / "cache/worktrees").glob("*/checkout"))
    if native:
        assert environment["SCCACHE_BASEDIRS"] == str(worktree)
    else:
        assert Path(environment["SCCACHE_BASEDIRS"]).name == "source"
        run_environment = json.loads(
            (tmp_path / "docker-state.json").read_text()
        )["run_environments"][0]
        assert run_environment["SCCACHE_BASEDIRS"] == str(components.CONTAINER_WORKTREE)
        assert run_environment["SCCACHE_SERVER_UDS"] == str(
            components.CONTAINER_SCRATCH_DIR / "sccache.sock"
        )
        assert run_environment["SCCACHE_DIR"] == str(tmp_path / "cache/sccache")
    assert environment["SCCACHE_MULTILEVEL_CHAIN"] == "disk,s3"
    assert Path(environment["SCCACHE_DIR"]) == tmp_path / "cache/sccache"
    assert Path(environment["SCCACHE_DIR"]).is_dir()
    socket = Path(environment["SCCACHE_SERVER_UDS"])
    assert socket.name == "sccache.sock"
    assert not socket.parent.exists()
    assert all(call["environment"] == environment for call in calls)
    captured = capfd.readouterr()
    if "--show-stats" in expected_commands and failure != "--show-stats":
        assert "Compile requests 1" in captured.out


def test_sccache_configuration_precedence_and_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_sccache: Path,
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(manifest.read_text() + "sccache: true\n")
    _commit(repo, "enable sccache")
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    config = tmp_path / "config.yml"
    config.write_text(
        "sccache:\n"
        "  SCCACHE_BUCKET: config-bucket\n"
        "  SCCACHE_REGION: config-region\n"
        "  SCCACHE_S3_KEY_PREFIX: config-prefix\n"
        "  SCCACHE_BASEDIRS: /configured/base\n"
        "  SCCACHE_LOG: info\n"
        "  SCCACHE_MULTILEVEL_CHAIN: disk\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    assert components._configured_cache_settings()[3]["SCCACHE_BUCKET"] == "config-bucket"
    monkeypatch.setenv("SCCACHE_BUCKET", "env-bucket")
    monkeypatch.setenv("SCCACHE_REGION", "env-region")
    monkeypatch.setenv("SCCACHE_LOG", "debug")
    assert components.main([
        "--ignore-dirty", "build", "--cache-dir", str(tmp_path / "cache"),
        "base",
    ]) == 0
    environment = json.loads(state.read_text())["run_environments"][0]
    assert environment["SCCACHE_BUCKET"] == "config-bucket"
    assert environment["SCCACHE_REGION"] == "config-region"
    assert environment["SCCACHE_S3_KEY_PREFIX"] == "config-prefix"
    assert environment["SCCACHE_BASEDIRS"] == "/configured/base"
    assert environment["SCCACHE_LOG"] == "info"
    assert environment["SCCACHE_MULTILEVEL_CHAIN"] == "disk"
    assert "SCCACHE_ENDPOINT" not in environment
    original = components.Project(repo, tmp_path / "cache", "HEAD")
    changed = components.Project(
        repo, tmp_path / "other-cache", "HEAD",
        sccache_environment={"SCCACHE_BUCKET": "other-bucket"},
    )
    assert original.source_hash_for("base") == changed.source_hash_for("base")


@pytest.mark.parametrize("value", ["SCCACHE_BUCKET", "OTHER=value", "=value"])
def test_invalid_sccache_cli_settings(value: str) -> None:
    with pytest.raises(SystemExit) as error:
        components._parse_args(["build", "--sccache-env", value, "base"])
    assert error.value.code == 2


@pytest.mark.parametrize("value", ["[]", "{OTHER: value}", "{SCCACHE_BUCKET: 1}"])
def test_invalid_sccache_config_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str,
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(f"sccache: {value}\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    with pytest.raises(components.ComponentError, match="sccache settings must map"):
        components._configured_cache_settings()


def test_declared_secrets_are_passed_to_docker_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(
        manifest.read_text()
        + "secrets:\n"
        "  aws_access_key_id: AWS_ACCESS_KEY_ID\n"
        "  aws_secret_access_key: AWS_SECRET_ACCESS_KEY\n"
        "  aws_session_token: AWS_SESSION_TOKEN\n"
    )
    credentials = {
        "AWS_ACCESS_KEY_ID": "test-access-key",
        "AWS_SECRET_ACCESS_KEY": "test-secret-key",
        "AWS_SESSION_TOKEN": "test-session-token",
    }
    for name, value in credentials.items():
        monkeypatch.setenv(name, value)
    _commit(repo, "declare AWS credentials for build")

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    project.build(["base"])

    recorded = json.loads(state.read_text())
    environment = recorded["run_environments"][0]
    for name, value in credentials.items():
        assert environment[name] == value
    run_call = next(call for call in recorded["calls"] if call[0] == "run")
    assert all(f"--env={name}" in run_call for name in credentials)
    assert not any(value in " ".join(run_call) for value in credentials.values())


def test_manifest_passthrough_preserves_unset_and_rejects_parameter_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    manifest = base / "manifest.yml"
    manifest.write_text(
        manifest.read_text() + "passthrough_environment:\n  - OPTIONAL_SETTING\n"
    )
    (base / "build.sh").write_text(
        'set -eu\nprintf "%s" "${OPTIONAL_SETTING-unset}" > base-output\n'
    )
    _commit(repo, "declare optional passthrough")
    monkeypatch.delenv("OPTIONAL_SETTING", raising=False)
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    project.build(["base"])
    assert project.artifact_path_for("base").read_text() == "unset"
    conflicting = components.Project(
        repo, tmp_path / "cache", "HEAD",
        parameters={"base": {"OPTIONAL_SETTING": "value"}},
    )
    with pytest.raises(components.ComponentError, match="must not overlap"):
        conflicting.component("base")


def test_build_runs_in_component_docker_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    toolchain = repo / "build/components/toolchain"
    toolchain.mkdir()
    (toolchain / "manifest.yml").write_text(
        "type: docker_image\ndockerfile: build/components/toolchain/Dockerfile\n"
    )
    (toolchain / "Dockerfile").write_text("FROM scratch\n")
    (repo / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifact: base-output\n"
        "docker_image:\n  type: component\n  name: toolchain\n"
    )
    _commit(repo, "build base in a component image")

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    assert project.component("base").dependencies == ["toolchain"]
    built = project.build(["base"])

    assert list(built) == ["toolchain", "base"]
    toolchain_image = f"torq-component-image:{built['toolchain'].artifact_hash}"
    assert len(built["toolchain"].artifact_hash) == 64
    recorded = json.loads(state.read_text())
    assert recorded["run_images"] == [toolchain_image]
    assert recorded["run_environments"][0]["TORQ_COMPONENT_DEP_TOOLCHAIN"] == (
        toolchain_image
    )
    assert all(call[0] != "load" for call in recorded["calls"])


def test_script_requires_docker_image(tmp_path: Path) -> None:
    script = tmp_path / "build.sh"
    marker = tmp_path / "executed"
    script.write_text(f"touch {marker}\n")
    component = SimpleNamespace(name="test", runner=None, secrets={}, sccache=False)
    project = object.__new__(components.Project)

    with pytest.raises(
        components.ComponentError,
        match="scripts must run inside an image",
    ):
        project._run_script(
            component,
            script,
            image=None,
            worktree=tmp_path,
            environment={},
            scratch_dir=tmp_path / "scratch",
            read_only_paths=[],
        )

    assert not marker.exists()


def test_native_runner_build_reuses_cache_and_rejects_wrong_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        "type: archive\nartifact: base-output\nrunner: macos-26\n"
    )
    (base / "build.sh").write_text(
        'set -eu\nprintf "%s" "$TORQ_COMPONENT" > base-output\n'
    )
    _commit(repo, "native macOS component")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    monkeypatch.setattr(components.sys, "platform", "linux")
    with pytest.raises(components.ComponentError, match="requires runner macos-26"):
        project.build(["base"])
    monkeypatch.setattr(components.sys, "platform", "darwin")
    built = project.build(["base"])["base"]
    assert project.artifact_path_for("base").read_text() == "base"
    monkeypatch.setattr(components.sys, "platform", "linux")
    assert project.build(["base"])["base"].source_hash == built.source_hash






def test_build_parameters_are_scoped_hashed_and_forwarded(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "build.sh").write_text(
        'set -eu\nprintf "%s" "${VERSION:-original}" > base-output\n'
    )
    _commit(repo, "versioned component")
    cache = tmp_path / "cache"
    original = components.Project(repo, cache, "HEAD")
    first = original.build(["app"])
    changed = components.Project(repo, cache, "HEAD", parameters={"base": {"VERSION": "1.2"}})
    second = changed.build(["app"])
    assert changed.artifact_path_for("base").read_text() == "1.2"
    assert second["base"].source_hash != first["base"].source_hash
    assert second["app"].source_hash != first["app"].source_hash
    assert original.check_cache(["app"])
    assert original.artifact_path_for("app").read_text() == "original"
    unchanged = components.Project(repo, cache, "HEAD", parameters={"app": {"VERSION": "2"}})
    assert unchanged.source_hash_for("base") == first["base"].source_hash
    with pytest.raises(components.ComponentError, match="Unknown components"):
        components.Project(repo, cache, "HEAD", parameters={"typo": {"VERSION": "2"}})
    with pytest.raises(components.ComponentError, match="string environment variables"):
        components.Project(repo, cache, "HEAD", parameters={"base": {"TORQ_COMPONENT": "oops"}})


def test_component_build_receives_its_source_hash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    build = repo / "build/components/base/build.sh"
    build.write_text(
        '#!/bin/bash\nset -eu\nprintf "%s" "$TORQ_COMPONENT_SOURCE_HASH" > base-output\n'
    )
    _commit(repo, "record component source hash")

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    result = project.build(["base"])

    assert result["base"].source_hash == project.source_hash_for("base")
    artifact = project.cache.artifact_path(
        result["base"].component, result["base"].artifact_hash
    )
    assert artifact.read_text() == result["base"].source_hash


@pytest.mark.parametrize(("uid", "gid"), [(1001, 1001), (1000, 100), (0, 0)])
@pytest.mark.parametrize("exit_status", [0, 17])
def test_container_build_user(
    tmp_path: Path, uid: int, gid: int, exit_status: int
) -> None:
    passwd = tmp_path / "passwd"
    group = tmp_path / "group"
    passwd.write_text(
        "root:x:0:0:root:/root:/bin/bash\n"
        "ubuntu:x:1000:100:Ubuntu:/home/ubuntu:/bin/bash\n"
        "torq-build:x:2000:2000:old:/old:/bin/sh\n"
    )
    group.write_text(
        "root:x:0:\nusers:x:100:\ntorq-build:x:2000:\n"
    )
    setpriv = tmp_path / "setpriv"
    setpriv.write_text(
        '#!/bin/bash\nset -eu\nprintf "%s\\n" "$@" > "$HOME/setpriv-args"\n'
        'shift 4\nexec "$@"\n'
    )
    setpriv.chmod(0o755)
    script = components.CONTAINER_BUILD_SCRIPT.replace(
        "/etc/passwd", str(passwd)
    ).replace("/etc/group", str(group))
    result = subprocess.run(
        [
            "bash", "-c", script, "torq-forge-user", str(uid), str(gid),
            "bash", "-c", 'printf "%s:%s:%s" "$USER" "$LOGNAME" "$1"; exit "$2"',
            "build", "argument with spaces", str(exit_status),
        ],
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "USER": "host-user",
            "LOGNAME": "host-user",
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == exit_status, result.stderr
    assert result.stdout == "torq-build:torq-build:argument with spaces"
    assert (tmp_path / "setpriv-args").read_text().splitlines()[:4] == [
        f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--",
    ]
    entries = [line.split(":") for line in passwd.read_text().splitlines()]
    assert [entry for entry in entries if entry[0] == "torq-build" or entry[2] == str(uid)] == [
        ["torq-build", "x", str(uid), str(gid), "Forge build user", str(tmp_path), "/bin/bash"],
    ]
    groups = [line.split(":") for line in group.read_text().splitlines()]
    assert [entry for entry in groups if entry[0] == "torq-build" or entry[2] == str(gid)] == [
        ["torq-build", "x", str(gid), ""],
    ]
    if uid != 0:
        assert ["root", "x", "0", "0", "root", "/root", "/bin/bash"] in entries
    if gid != 0:
        assert ["root", "x", "0", ""] in groups


def test_script_runs_through_docker_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    script = worktree / "build.sh"
    script.write_text("exit 0\n")
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    project = object.__new__(components.Project)
    project.objects = SimpleNamespace(module_dir=None)
    component = SimpleNamespace(name="test", runner=None, secrets={}, sccache=False)
    commands: list[list[str]] = []
    run_options: list[dict[str, object]] = []

    def record_run(command: list[str], **kwargs: object) -> None:
        commands.append(command)
        run_options.append(kwargs)

    monkeypatch.setattr(components, "_run", record_run)

    project._run_script(
        component,
        script,
        image="builder:latest",
        worktree=worktree,
        environment={},
        scratch_dir=scratch_dir,
        read_only_paths=[],
    )

    assert len(commands) == 1
    assert commands[0][:2] == ["docker", "run"]
    assert commands[0][-9:] == [
        "builder:latest",
        "bash", "-c", components.CONTAINER_BUILD_SCRIPT, "torq-forge-user",
        str(os.getuid()), str(os.getgid()), "bash",
        str(components.CONTAINER_WORKTREE / "build.sh"),
    ]
    assert run_options == [{"env": dict(os.environ), "show_output": True}]


@pytest.mark.parametrize("already_removed", [False, True])
def test_interrupted_script_stops_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_removed: bool
) -> None:
    script = tmp_path / "build.sh"
    script.write_text("exit 0\n")
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    project = object.__new__(components.Project)
    project.objects = SimpleNamespace(module_dir=None)
    component = SimpleNamespace(name="test", runner=None, secrets={}, sccache=False)
    commands: list[list[str]] = []

    def run(command: list[str], **kwargs: object) -> str:
        commands.append(command)
        if command[:2] == ["docker", "run"]:
            raise KeyboardInterrupt
        if command[:2] == ["docker", "rm"] and already_removed:
            raise components.ComponentError("container already removed")
        return ""

    monkeypatch.setattr(components, "_run", run)
    with pytest.raises(KeyboardInterrupt):
        project._run_script(
            component, script, image="builder:latest", worktree=tmp_path,
            environment={}, scratch_dir=scratch_dir, read_only_paths=[],
        )

    name = next(arg.removeprefix("--name=") for arg in commands[0] if arg.startswith("--name="))
    assert commands[1] == ["docker", "rm", "--force", name]
    assert len(commands) == (3 if already_removed else 2)


def test_interrupted_script_reports_container_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "build.sh"
    script.write_text("exit 0\n")
    scratch_dir = tmp_path / "scratch"
    scratch_dir.mkdir()
    project = object.__new__(components.Project)
    project.objects = SimpleNamespace(module_dir=None)
    component = SimpleNamespace(name="test", runner=None, secrets={}, sccache=False)
    container_name = ""

    def run(command: list[str], **kwargs: object) -> str:
        nonlocal container_name
        if command[:2] == ["docker", "run"]:
            container_name = next(
                arg.removeprefix("--name=") for arg in command if arg.startswith("--name=")
            )
            raise KeyboardInterrupt
        if command[:2] == ["docker", "rm"]:
            raise components.ComponentError("removal failed")
        return container_name

    monkeypatch.setattr(components, "_run", run)
    with pytest.raises(components.ComponentError, match="removal failed"):
        project._run_script(
            component, script, image="builder:latest", worktree=tmp_path,
            environment={}, scratch_dir=scratch_dir, read_only_paths=[],
        )


def test_run_can_stream_command_output(capfd: pytest.CaptureFixture[str]) -> None:
    components._run(
        [
            sys.executable,
            "-c",
            "import sys; print('build progress'); print('build detail', file=sys.stderr)",
        ],
        show_output=True,
    )

    captured = capfd.readouterr()
    assert captured.out == "build progress\n"
    assert captured.err == "build detail\n"


def test_docker_image_component_build_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    repo = tmp_path / "repo"
    _create_repo(repo)
    name = "image-builder"
    image = repo / "build/components" / name
    image.mkdir()
    (image / "manifest.yml").write_text(
        "type: docker_image\n"
        f"dockerfile: build/components/{name}/Dockerfile\n"
        "build_args:\n  MODE: release\n"
        "secrets:\n  github_token: GITHUB_TOKEN\n"
        "submodules:\n  - vendor/fixture\n"
        "sources:\n  - selected.txt\n"
    )
    (image / "Dockerfile").write_text("FROM scratch\n")
    (repo / "tracked.txt").write_text("committed\n")
    (repo / "selected.txt").write_text("selected\n")
    _commit(repo, "add self-contained Docker image component")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    component = project.component(name)
    (repo / "tracked.txt").write_text("local modification\n")
    (repo / "untracked.txt").write_text("must not enter image\n")

    submodule = repo / "vendor/fixture"
    submodule.parent.mkdir(parents=True)
    _create_repo(submodule)
    for submodule in component.submodules:
        path = repo / submodule
        assert path.is_dir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    staged = scratch / "source"
    project._stage_sources(component, repo, staged)
    output_image = "torq-components:test"
    digest = project._build_docker_image(component, output_image, staged, scratch, {})

    recorded = json.loads(state.read_text())
    build_call = next(call for call in recorded["calls"] if call[0] == "build")
    assert [call[0] for call in recorded["calls"]] == ["build", "save"]
    assert digest == recorded["images"][output_image].removeprefix("sha256:")
    assert build_call[build_call.index("--tag") + 1] == output_image
    assert build_call[build_call.index("--file") + 1] == component.dockerfile
    for key, value in component.build_args.items():
        assert f"{key}={value}" in build_call
    assert build_call[build_call.index("--secret") + 1] == (
        "id=github_token,env=GITHUB_TOKEN"
    )
    assert "test-token" not in " ".join(build_call)
    files = recorded["build_files"]
    assert files["selected.txt"] == "selected\n"
    assert "tracked.txt" not in files
    assert "untracked.txt" not in files
    assert not any(".git" in Path(path).parts for path in files)
    for submodule in component.submodules:
        assert not any(path.startswith(f"{submodule}/") for path in files)


def test_docker_image_build_context_includes_archive_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    image = repo / "build/components/image"
    image.mkdir()
    (image / "manifest.yml").write_text("type: docker_image\ndockerfile: build/components/image/Dockerfile\n")
    (image / "Dockerfile").write_text("FROM scratch\n")
    _commit(repo, "add image")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    artifact = tmp_path / "artifact"
    artifact.write_text("archive bytes\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    component = project.component("image")
    staged = scratch / "source"
    project._stage_sources(component, repo, staged)

    project._build_docker_image(
        component, "torq-components:test", staged, scratch,
        {"toolchain": artifact, "bundle:part": artifact},
    )

    files = json.loads(state.read_text())["build_files"]
    assert files["docker-artifacts/toolchain.tar.gz"] == "archive bytes\n"
    assert files["docker-artifacts/bundle_part.tar.gz"] == "archive bytes\n"


def test_manifest_docker_build_cache_and_dockerfile_invalidation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = _install_fake_docker(tmp_path, monkeypatch, {})
    repo = tmp_path / "repo"
    _create_repo(repo)
    image = repo / "build/components/image"
    image.mkdir()
    (image / "manifest.yml").write_text(
        "type: docker_image\n"
        "dockerfile: Dockerfile\nsources:\n  - input.txt\n"
        "build_args:\n  EXAMPLE: value\n"
        "dependencies:\n  - base\n"
    )
    (repo / "Dockerfile").write_text("FROM scratch\nCOPY input.txt /\n")
    (repo / "input.txt").write_text("input\n")
    _commit(repo, "add manifest-only Docker component")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    first = project.build(["image"])["image"]
    image_id = components._local_image_tag(first.artifact_hash)

    def unexpected_dependencies(*args, **kwargs):
        pytest.fail("Cached Docker image retrieval must not resolve dependencies")

    with monkeypatch.context() as direct_lookup:
        direct_lookup.setattr(project, "_resolve_dependencies", unexpected_dependencies)
        assert project.docker_image_for("image") == image_id
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"image": project.describe(first)}))
    assert components.main(
        [
            "--ignore-dirty",
            "get-docker-image",
            "--artifact-manifest",
            str(manifest),
            "image",
        ]
    ) == 1
    assert "no remote Docker image" in capsys.readouterr().err
    assert json.loads(state.read_text())["images"][
        f"torq-components:{first.source_hash}"
    ] == (
        f"sha256:{first.artifact_hash}"
    )
    assert not project.cache.artifact_path(
        first.component, first.artifact_hash
    ).exists()
    with pytest.raises(components.ComponentError, match="local Docker daemon"):
        project.artifact_path_for("image")
    assert project.check_cache(["image"])
    with pytest.raises(components.ComponentError, match="not a Docker image"):
        project.docker_image_for("base")
    project.build(["image"])
    recorded = json.loads(state.read_text())
    assert sum(call[0] == "build" for call in recorded["calls"]) == 1
    assert all(call[0] != "load" for call in recorded["calls"])

    recorded["images"].pop(components._local_image_tag(first.artifact_hash))
    state.write_text(json.dumps(recorded))
    assert not project.check_cache(["image"])
    assert project.docker_image_for("image") is None
    assert components.main(
        [
            "--ignore-dirty",
            "get-docker-image",
            "--artifact-manifest",
            str(manifest),
            "image",
        ]
    ) == 1
    assert "no remote Docker image" in capsys.readouterr().err
    project.build(["image"])
    assert sum(
        call[0] == "build" for call in json.loads(state.read_text())["calls"]
    ) == 2

    (repo / "Dockerfile").write_text("FROM scratch\nCOPY input.txt /changed/\n")
    _commit(repo, "change automatically tracked Dockerfile")
    updated = components.Project(repo, tmp_path / "cache", "HEAD")
    rebuilt = updated.build(["image"])["image"]
    assert rebuilt.source_hash != first.source_hash
    assert rebuilt.artifact_hash != first.artifact_hash
    assert sum(
        call[0] == "build" for call in json.loads(state.read_text())["calls"]
    ) == 3


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("dockerfile: ../Dockerfile\n", "stay within the repository"),
        ("dockerfile: /Dockerfile\n", "stay within the repository"),
        ("dockerfile: null\n", "non-empty relative path"),
        ("build_args: []\n", "build_args must map"),
        ("build_args:\n  EXAMPLE: 1\n", "build_args must map"),
        ("build_args:\n  EXAMPLE: value\n", "require dockerfile"),
        ("sccache: enabled\n", "sccache must be a boolean"),
        ("sccache: true\ndockerfile: Dockerfile\n", "sccache requires a build.sh"),
        ("passthrough_environment: {}\n", "passthrough_environment must be a list"),
        ("passthrough_environment:\n  - invalid,name\n", "environment variable names"),
        ("passthrough_environment:\n  - TORQ_COMPONENT_IMAGE\n", "excluding TORQ_COMPONENT"),
        ("dockerfile: Dockerfile\nsecrets: []\n", "secrets must map"),
        (
            "dockerfile: Dockerfile\nsecrets:\n  github_token: invalid,name\n",
            "invalid secret ID or environment variable",
        ),
    ],
)
def test_invalid_docker_build_inputs(
    tmp_path: Path, config: str, message: str
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    (repo / "build/components/base/manifest.yml").write_text(
        "type: docker_image\n" + config
    )
    _commit(repo, "add invalid Docker configuration")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    with pytest.raises(components.ComponentError, match=message):
        project.component("base")




