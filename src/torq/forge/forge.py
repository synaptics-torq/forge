#!/usr/bin/env python3
"""Build and cache repository components."""

import sys
from pathlib import Path


if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from torq.forge._common import ArtifactHash, ComponentError, SourceHash
from torq.forge.cache import LocalCache
from torq.forge.component import Component
from torq.forge.git_objects import GitObjects
from torq.forge.project import Project, ResolvedComponent
from torq.forge.cli import main
from torq.forge.remote_cache import RemoteCache, RemoteLocation

__all__ = [
    "ArtifactHash", "Component", "ComponentError", "GitObjects", "LocalCache",
    "Project", "RemoteCache", "RemoteLocation", "ResolvedComponent", "SourceHash",
    "main",
]

if __name__ == "__main__":
    sys.exit(main())
