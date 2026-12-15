# =============================================================================
# PH Agent Hub — Release path guardrails
# =============================================================================
# The helper release tag may be published as `v4.1.2` or `4.1.2`; the workflow
# must trigger for both forms and the backend build must locate either one.
# =============================================================================

from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "remote-release.yml"
DOCKERFILE = REPO_ROOT / "backend" / "Dockerfile"
BUILD_SCRIPT = REPO_ROOT / "infrastructure" / "build.sh"


def test_remote_release_workflow_triggers_for_both_tag_forms():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert '- "v*"' in text
    assert '- "*.*.*"' in text
    assert "workflow_dispatch:" in text
    assert "inputs:" in text


def test_remote_release_workflow_can_target_an_existing_tag():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert 'echo "tag=${tag}" >> "$GITHUB_OUTPUT"' in text
    assert 'echo "version=${tag#v}" >> "$GITHUB_OUTPUT"' in text
    assert "ref: refs/tags/${{ steps.release.outputs.tag }}" in text
    assert "tag_name: ${{ steps.release.outputs.tag }}" in text
    assert "overwrite_files: true" in text


def test_dockerfile_accepts_v_prefixed_and_bare_helper_release_tags():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert 'for tag in "${PHUB_REMOTE_VERSION}" "v${version}" "${version}"' in text
    assert 'printf \'%s\\n\' "${version}" > /opt/phub-remote/VERSION' in text
    assert "no phub-remote helper assets found for release" in text
    assert "gh workflow run remote-release.yml -f tag=${version}" in text


def test_build_script_defaults_to_canonical_tag_and_keeps_override():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert 'PHUB_REMOTE_VERSION="${PHUB_REMOTE_VERSION-v${TAG#v}}"' in text
