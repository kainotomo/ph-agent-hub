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


# ── Layer ordering (Issue #717) ────────────────────────────────────────────
# The helper artifacts change with every version bump, so their COPY must be
# the LAST filesystem instruction of the final stage; otherwise Docker's
# parent-digest layer cache invalidates the apt-get and Playwright layers below
# it and every release re-pushes hundreds of megabytes.

HELPER_COPY = "COPY --from=builder /opt/phub-remote /opt/phub-remote"

# Instructions that touch filesystem content.  Any verb in this allow-list may
# legitimately follow the helper COPY; everything else may not.
METADATA_VERBS = {
    "ARG",
    "CMD",
    "ENTRYPOINT",
    "ENV",
    "EXPOSE",
    "HEALTHCHECK",
    "LABEL",
    "MAINTAINER",
    "STOPSIGNAL",
}


def _docker_stages(text: str) -> list[str]:
    """Split a Dockerfile into stage bodies — one per FROM, preamble discarded."""
    stages: list[list[str]] = []
    for line in text.splitlines():
        if line.startswith("FROM "):
            stages.append([])
        elif stages:
            stages[-1].append(line)
    return ["\n".join(body) for body in stages]


def _instructions(stage: str) -> list[tuple[str, str]]:
    """Return ``(VERB, full instruction)`` pairs joined over ``\\`` continuations."""
    result: list[tuple[str, str]] = []
    pending: list[str] = []
    for raw in stage.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending.append(line[:-1].rstrip())
            continue
        pending.append(line)
        full = " ".join(part for part in pending if part)
        pending.clear()
        result.append((full.split(None, 1)[0].upper(), full))
    return result


def test_final_stage_helper_copy_is_the_last_filesystem_layer():
    final_stage = _docker_stages(DOCKERFILE.read_text(encoding="utf-8"))[-1]
    instructions = _instructions(final_stage)

    helper_indices = [i for i, (_, full) in enumerate(instructions) if full == HELPER_COPY]
    assert len(helper_indices) == 1, "expected exactly one helper COPY in the final stage"
    helper_index = helper_indices[0]

    trailing = [
        (verb, full)
        for verb, full in instructions[helper_index + 1 :]
        if verb not in METADATA_VERBS
    ]
    assert trailing == [], f"layer(s) follow the version-dependent helper COPY: {trailing}"

    preceding = [full for _, full in instructions[:helper_index]]
    assert any(full.startswith("RUN apt-get update") for full in preceding)
    assert any("playwright install chromium" in full for full in preceding)
    assert "COPY --from=builder /root/.local /root/.local" in preceding
    assert "COPY . ." in preceding
    assert any(full.startswith("ENV GIT_COMMIT") for full in preceding)


def test_builder_downloads_helper_after_installing_python_dependencies():
    builder_stage = _docker_stages(DOCKERFILE.read_text(encoding="utf-8"))[0]
    instructions = _instructions(builder_stage)

    pip_index = next(i for i, (_, full) in enumerate(instructions) if "pip install" in full)
    helper_index = next(
        i
        for i, (verb, full) in enumerate(instructions)
        if verb == "RUN" and "phub-remote" in full
    )
    assert pip_index < helper_index, "the version-dependent helper download must come last"
