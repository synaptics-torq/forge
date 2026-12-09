from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path


from ._common import ComponentError, _run, logger


def _resolve_submodule_url(base_url: str, url: str) -> str:
    """Resolve a .gitmodules URL against the URL of its superproject."""
    if not url.startswith(("./", "../")):
        return url
    base = base_url.rstrip("/")
    separator = "/"
    while url.startswith(("./", "../")):
        if url.startswith("./"):
            url = url[2:]
            continue
        url = url[3:]
        index = max(base.rfind("/"), base.rfind(":"))
        if index <= 0:
            raise ComponentError(
                f"Cannot resolve relative submodule URL {url} against {base_url}"
            )
        separator = base[index]
        base = base[:index]
    return f"{base}{separator}{url}"


class GitObjects:
    """Reads Git objects of one repository, fetching only requested objects.

    Remote repositories are mirrored into bare partial-clone caches. Objects are
    fetched one at a time with ``--filter=tree:0`` so that a tree never pulls in
    its subtrees or blobs, and lazy fetching is disabled because Git would
    otherwise fetch every reachable subtree of a missing object.
    """

    def __init__(
        self,
        command: list[str],
        *,
        url: str,
        module_dir: Path | None,
        env: dict[str, str] | None = None,
        can_fetch: bool = False,
    ):
        """Wraps a git command line used to read objects of one repository."""
        self.command = command
        self.url = url
        self.module_dir = module_dir
        self.env = env
        self.can_fetch = can_fetch
        self._submodules: dict[tuple[str, str], "GitObjects"] = {}

    @classmethod
    def local(cls, repo_root: Path) -> "GitObjects":
        """Returns a reader for the local root repository; it never fetches."""
        command = ["git", "-C", str(repo_root)]
        common_dir = Path(_run([*command, "rev-parse", "--git-common-dir"]))
        url = subprocess.run(
            [*command, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        return cls(
            command,
            url=url or str(repo_root),
            module_dir=(repo_root / common_dir).resolve(),
        )

    @classmethod
    def remote(
        cls, cache_dir: Path, url: str, module_dir: Path | None
    ) -> "GitObjects":
        """Returns a reader backed by a partial-clone cache of ``url``."""
        git_dir = cache_dir / hashlib.sha256(url.encode()).hexdigest()
        command = ["git", f"--git-dir={git_dir}"]
        if not git_dir.is_dir():
            _run(["git", "init", "--quiet", "--bare", str(git_dir)])
            for key, value in (
                ("core.repositoryformatversion", "1"),
                ("extensions.partialClone", "origin"),
                ("remote.origin.promisor", "true"),
                ("gc.auto", "0"),
            ):
                _run([*command, "config", key, value])
        _run([*command, "config", "remote.origin.url", url])
        env = os.environ.copy()
        env["GIT_NO_LAZY_FETCH"] = "1"
        if module_dir is not None and (module_dir / "objects").is_dir():
            # Reuse objects of an initialized local submodule without fetching.
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(module_dir / "objects")
        return cls(command, url=url, module_dir=module_dir, env=env, can_fetch=True)

    def _git(self, *args: str) -> str:
        """Runs a git command against this repository."""
        return _run([*self.command, *args], env=self.env)

    def _ensure(self, object_id: str, *, commit: bool = False) -> None:
        """Fetches ``object_id`` alone (no children) unless already present."""
        present = subprocess.run(
            [*self.command, "cat-file", "-e", object_id],
            env=self.env,
            capture_output=True,
        )
        if present.returncode == 0:
            return
        if not self.can_fetch:
            raise ComponentError(f"Git object {object_id} is missing from {self.url}")
        logger.info("Fetching %s from %s", object_id, self.url)
        self._git(
            "fetch",
            "--quiet",
            "--no-tags",
            "--no-write-fetch-head",
            "--filter=tree:0",
            *(["--depth=1"] if commit else []),
            "origin",
            object_id,
        )

    def tree_of(self, commit: str) -> str:
        """Returns the root tree ID of ``commit``, fetching only the commit."""
        self._ensure(commit, commit=True)
        header = self._git("cat-file", "commit", commit).split("\n", 1)[0]
        if not header.startswith("tree "):
            raise ComponentError(f"Malformed commit {commit} in {self.url}")
        return header.removeprefix("tree ")

    def entries(self, tree: str) -> dict[str, tuple[str, str]]:
        """Returns ``name -> (type, object ID)`` for the direct entries of a tree."""
        self._ensure(tree)
        entries = {}
        for record in self._git("ls-tree", "-z", tree).split("\0"):
            if record:
                info, name = record.split("\t", 1)
                _, object_type, object_id = info.split()
                entries[name] = (object_type, object_id)
        return entries

    def submodule(self, cache_dir: Path, tree: str, path: str) -> "GitObjects":
        """Returns the object reader of the submodule at ``path`` in ``tree``."""
        key = (tree, path)
        if key in self._submodules:
            return self._submodules[key]
        gitmodules = self.entries(tree).get(".gitmodules")
        if gitmodules is None or gitmodules[0] != "blob":
            raise ComponentError(f"No .gitmodules for submodule {path} in {self.url}")
        self._ensure(gitmodules[1])
        config: dict[str, str] = {}
        for record in self._git(
            "config", "--blob", gitmodules[1], "--null", "--list"
        ).split("\0"):
            if record:
                key_name, _, value = record.partition("\n")
                config[key_name] = value
        name = next(
            (
                key_name.removeprefix("submodule.").removesuffix(".path")
                for key_name, value in config.items()
                if key_name.startswith("submodule.")
                and key_name.endswith(".path")
                and value == path
            ),
            None,
        )
        url = config.get(f"submodule.{name}.url") if name else None
        if name is None or url is None:
            raise ComponentError(f"Submodule {path} has no URL in .gitmodules")
        if not self.can_fetch:
            local_url = subprocess.run(
                [*self.command, "config", "--get", f"submodule.{name}.url"],
                capture_output=True,
                text=True,
            ).stdout.strip()
            url = local_url or url
        module_dir = self.module_dir / "modules" / name if self.module_dir else None
        reader = GitObjects.remote(
            cache_dir, _resolve_submodule_url(self.url, url), module_dir
        )
        self._submodules[key] = reader
        return reader
