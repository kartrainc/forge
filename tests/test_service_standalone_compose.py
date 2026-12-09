"""A service's standalone ``docker-compose.yaml`` builds its Dockerfile.

The Dockerfiles copy from the named build contexts ``packages`` and
``project_root``, which the root compose binds. The standalone compose must
bind every one its Dockerfile names, to a directory that exists, or a plain
``docker compose build`` in the service fails on a clean checkout.
"""

from __future__ import annotations

import re
import shutil

import pytest
import yaml

from forge.config import (
    BackendConfig,
    BackendLanguage,
    FrontendConfig,
    FrontendFramework,
    ProjectConfig,
)
from forge.generator import generate

_COPY_FROM = re.compile(r"^\s*COPY\s+(?:--\S+\s+)*--from=(\S+)", re.MULTILINE | re.IGNORECASE)
_MOUNT_FROM = re.compile(r"--mount=\S*?\bfrom=([^,\s]+)", re.IGNORECASE)
_STAGE = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*\S+\s+AS\s+(\S+)", re.MULTILINE | re.IGNORECASE)


def _named_contexts(dockerfile: str) -> set[str]:
    stages = {name.lower() for name in _STAGE.findall(dockerfile)}
    names = set(_COPY_FROM.findall(dockerfile)) | set(_MOUNT_FROM.findall(dockerfile))
    return {
        name for name in names if name.lower() not in stages and ":" not in name and "/" not in name
    }


@pytest.mark.parametrize("auth", [True, False], ids=["auth", "no-auth"])
@pytest.mark.parametrize(
    "language",
    [BackendLanguage.PYTHON, BackendLanguage.NODE, BackendLanguage.RUST, BackendLanguage.GO],
)
def test_standalone_compose_binds_the_dockerfile_contexts(language, auth, tmp_path):
    name = f"standalone_{language.value}_{'auth' if auth else 'noauth'}"
    cfg = ProjectConfig(
        project_name=name,
        output_dir=str(tmp_path),
        backends=[BackendConfig(name="api", project_name=name, language=language)],
        frontends=[
            FrontendConfig(project_name=name, framework=FrontendFramework.VUE, include_auth=auth)
        ],
        include_keycloak=auth,
    )
    root = generate(cfg, quiet=True, dry_run=True)
    try:
        service = root / "services" / "api"
        needed = _named_contexts((service / "Dockerfile").read_text(encoding="utf-8"))
        assert ("packages" in needed) is auth, needed

        compose = yaml.safe_load((service / "docker-compose.yaml").read_text(encoding="utf-8"))
        built = {key: svc["build"] for key, svc in compose["services"].items() if "build" in svc}
        assert built, "the standalone compose builds no service"
        for key, build in built.items():
            assert isinstance(build, dict) and build.get("context") == ".", (key, build)
            contexts = build.get("additional_contexts") or {}
            assert needed <= contexts.keys(), (key, needed - contexts.keys())
            for context, path in contexts.items():
                assert (service / path).resolve().is_dir(), (key, context, path)
    finally:
        shutil.rmtree(root.parent, ignore_errors=True)
