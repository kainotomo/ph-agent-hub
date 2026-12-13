"""Regression guard for the MinIO image pin (Issue #699).

minio/minio was removed from Docker Hub. CI and both compose files must use
the same digest-pinned image, and the deployment docs must record the pin.
"""

import re
from pathlib import Path

import pytest
import yaml

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILES = (
    REPO_ROOT / "infrastructure" / "docker-compose.yml",
    REPO_ROOT / "infrastructure" / "docker-compose.prod.yml",
)
CI_FILE = REPO_ROOT / ".github" / "workflows" / "ci.yml"
DOCS_FILE = REPO_ROOT / "docs" / "deployment.md"
EXPECTED_RELEASE = "RELEASE.2025-09-07T16-13-09Z"

if not all(path.is_file() for path in (*COMPOSE_FILES, CI_FILE, DOCS_FILE)):
    pytest.skip(
        "infrastructure files are unavailable (for example, a backend-only container)",
        allow_module_level=True,
    )


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _minio_images() -> list[tuple[Path, str]]:
    images: list[tuple[Path, str]] = []
    for path in COMPOSE_FILES:
        images.append((path, _load(path)["services"]["minio"]["image"]))
    ci = _load(CI_FILE)
    for job in ci["jobs"].values():
        service = (job.get("services") or {}).get("minio")
        if service:
            images.append((CI_FILE, service["image"]))
    return images


def test_minio_image_is_identical_in_compose_and_ci() -> None:
    images = _minio_images()
    assert len(images) >= 3, "expected two compose files and at least one CI job"
    assert len({image for _, image in images}) == 1, images


def test_minio_image_is_pinned_by_digest() -> None:
    for path, image in _minio_images():
        assert re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image), (path, image)
        assert ":latest" not in image, (path, image)


def test_deployment_docs_record_the_pin() -> None:
    image = _minio_images()[0][1]
    docs = DOCS_FILE.read_text(encoding="utf-8")
    assert image in docs, f"docs/deployment.md must contain {image}"
    assert EXPECTED_RELEASE in docs, "docs/deployment.md must record the MinIO release"
