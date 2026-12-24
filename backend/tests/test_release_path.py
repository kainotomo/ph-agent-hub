# =============================================================================
# PH Agent Hub — Release path guardrails
# =============================================================================
# The helper release tag may be published as `v4.1.2` or `4.1.2`; the workflow
# must trigger for both forms and the backend build must locate either one.
# Issue #719 adds two more guarantees: the candidate list is deduplicated (a
# tag is tried, and named in the error, exactly once) and `./build.sh` checks
# the helper release exists *before* it starts Docker.
# =============================================================================

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from _repo_paths import repo_root

pytestmark = [pytest.mark.unit]

# Issue #794 — walk up to the repository root and skip the module loudly when
# the checkout is not mounted (a backend-only container has no .github/).
REPO_ROOT = repo_root(__file__)
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "remote-release.yml"
DOCKERFILE = REPO_ROOT / "backend" / "Dockerfile"
BUILD_SCRIPT = REPO_ROOT / "infrastructure" / "build.sh"

SH = shutil.which("sh")
BASH = shutil.which("bash")

requires_sh = pytest.mark.skipif(SH is None, reason="needs a POSIX sh to run the Dockerfile block")
requires_bash = pytest.mark.skipif(BASH is None, reason="needs bash to run build.sh")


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
    assert 'for candidate in "${PHUB_REMOTE_VERSION}" "v${version}" "${version}"' in text
    assert '(tried ${tried})' in text
    # The triplicate form quoted the same tag twice for a v-prefixed input.
    assert "and '${version}')" not in text
    assert 'for tag in "${PHUB_REMOTE_VERSION}"' not in text
    assert 'printf \'%s\\n\' "${version}" > /opt/phub-remote/VERSION' in text
    assert "no phub-remote helper assets found for release" in text
    assert "gh workflow run remote-release.yml -f tag=${version}" in text


def test_build_script_defaults_to_canonical_tag_and_keeps_override():
    text = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert 'PHUB_REMOTE_VERSION="${PHUB_REMOTE_VERSION-v${TAG#v}}"' in text


# ── Helper candidate dedupe (Issue #719) ───────────────────────────────────
# The Dockerfile deduplicates the candidate tag list before the download loop,
# so a v-prefixed PHUB_REMOTE_VERSION no longer probes (and reports) the same
# URL twice.  The statements are sliced out of the real Dockerfile and run, so
# a list that still repeats a tag fails here rather than in a release log.

CANDIDATE_BLOCK_START = 'version="${PHUB_REMOTE_VERSION#v}"; \\'
CANDIDATE_LOOP = "for candidate in ${candidates}; do"


def _dockerfile_candidate_block() -> str:
    """Return the Dockerfile's candidate/tried statements as one shell line."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    start = text.index(CANDIDATE_BLOCK_START)
    loop = text.index(CANDIDATE_LOOP, start)
    end = text.index("done; \\\n", loop) + len("done; \\\n")
    return text[start:end].replace("\\\n", " ")


def _run_candidate_block(supplied: str) -> tuple[str, str]:
    script = (
        "set -eu; "
        + _dockerfile_candidate_block()
        + ' printf "%s|%s\\n" "${candidates}" "${tried}"'
    )
    result = subprocess.run(
        [SH, "-c", script],
        env={"PATH": "/usr/bin:/bin", "PHUB_REMOTE_VERSION": supplied},
        capture_output=True,
        text=True,
        check=True,
    )
    candidates, tried = result.stdout.strip().split("|", 1)
    return candidates, tried


@requires_sh
@pytest.mark.parametrize(
    ("supplied", "expected_candidates", "expected_tried"),
    [
        ("v4.2.1", "v4.2.1 4.2.1", "'v4.2.1' and '4.2.1'"),
        ("4.2.1", "4.2.1 v4.2.1", "'4.2.1' and 'v4.2.1'"),
        ("v4.2.1-rc1", "v4.2.1-rc1 4.2.1-rc1", "'v4.2.1-rc1' and '4.2.1-rc1'"),
    ],
)
def test_dockerfile_helper_candidate_list_is_deduplicated(
    supplied: str, expected_candidates: str, expected_tried: str
):
    candidates, tried = _run_candidate_block(supplied)
    assert candidates == expected_candidates
    assert tried == expected_tried
    tags = candidates.split()
    assert len(tags) == len(set(tags)) == 2, f"a candidate tag is repeated: {tags}"


# ── Helper release preflight (Issue #719) ──────────────────────────────────
# `./build.sh` checks that the helper assets exist before the first
# `docker build`, so a release whose assets are not published yet fails in
# about a second with the dispatch command instead of a minute of Docker
# output from the builder stage.  The real script is run with stub curl/docker
# on PATH: nothing here needs a Docker daemon or the network.

STUB_CURL = """#!/bin/sh
for arg in "$@"; do url="${arg}"; done
printf '%s\\n' "${url}" >> "${CURL_CALL_LOG}"
case "${url}" in
  *"/${STUB_CURL_OK_TAG}/SHA256SUMS") printf '200' ;;
  *"/${STUB_CURL_ERROR_TAG}/SHA256SUMS") printf '%s' "${STUB_CURL_ERROR_STATUS:-403}" ;;
  *) printf '404' ;;
esac
"""

STUB_DOCKER = """#!/bin/sh
printf '%s\\n' "docker $*" >> "${DOCKER_CALL_LOG}"
exit 0
"""

SHA256SUMS_URL = "https://github.com/kainotomo/ph-agent-hub/releases/download/{tag}/SHA256SUMS"


def _write_stub(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _preflight_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Install stub curl/docker on PATH and record their calls in tmp_path."""
    shim = tmp_path / "shim"
    shim.mkdir()
    _write_stub(shim / "curl", STUB_CURL)
    _write_stub(shim / "docker", STUB_DOCKER)
    curl_log = tmp_path / "curl.log"
    docker_log = tmp_path / "docker.log"

    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("CURL_CALL_LOG", str(curl_log))
    monkeypatch.setenv("DOCKER_CALL_LOG", str(docker_log))
    monkeypatch.setenv("STUB_CURL_OK_TAG", "no-such-tag")
    monkeypatch.setenv("STUB_CURL_ERROR_TAG", "no-such-tag")
    monkeypatch.delenv("PHUB_REMOTE_VERSION", raising=False)
    return curl_log, docker_log


def _run_build(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, str(BUILD_SCRIPT), "--no-push", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )


@requires_bash
def test_build_script_preflight_fails_before_docker_when_assets_are_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    curl_log, docker_log = _preflight_env(tmp_path, monkeypatch)

    result = _run_build("-t", "v9.9.9")

    assert result.returncode != 0, "the build must stop when the helper assets are missing"
    combined = result.stdout + result.stderr
    assert (
        "ERROR: no phub-remote helper assets found for release 'v9.9.9' "
        "(tried 'v9.9.9' and '9.9.9')." in combined
    )
    assert "gh workflow run remote-release.yml --repo kainotomo/ph-agent-hub -f tag=9.9.9" in combined
    assert "PHUB_REMOTE_VERSION= ./build.sh" in combined
    assert not docker_log.exists(), "docker build ran despite the failed preflight"
    assert curl_log.read_text(encoding="utf-8").split() == [
        SHA256SUMS_URL.format(tag="v9.9.9"),
        SHA256SUMS_URL.format(tag="9.9.9"),
    ]


@requires_bash
def test_build_script_preflight_accepts_a_bare_helper_release_tag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _curl_log, docker_log = _preflight_env(tmp_path, monkeypatch)
    monkeypatch.setenv("STUB_CURL_OK_TAG", "9.9.9")

    result = _run_build("-t", "v9.9.9")

    assert result.returncode == 0, result.stderr
    assert "Helper release assets found: 9.9.9" in result.stdout
    assert "ERROR:" not in result.stderr
    assert docker_log.exists()


@requires_bash
def test_build_script_preflight_warns_and_continues_on_a_non_404_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _curl_log, docker_log = _preflight_env(tmp_path, monkeypatch)
    monkeypatch.setenv("STUB_CURL_ERROR_TAG", "v9.9.9")
    monkeypatch.setenv("STUB_CURL_ERROR_STATUS", "403")

    result = _run_build("-t", "v9.9.9")

    assert result.returncode == 0, result.stderr
    assert "WARNING: could not confirm the phub-remote helper assets" in result.stderr
    assert "no phub-remote helper assets found" not in result.stderr
    assert docker_log.exists()


@requires_bash
def test_build_script_preflight_is_skipped_when_the_helper_version_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    curl_log, docker_log = _preflight_env(tmp_path, monkeypatch)
    monkeypatch.setenv("PHUB_REMOTE_VERSION", "")

    result = _run_build("-t", "v9.9.9")

    assert result.returncode == 0, result.stderr
    assert "Detected helper release: none" in result.stdout
    assert not curl_log.exists(), "the preflight probed although helper artifacts were opted out"
    assert docker_log.exists()


@requires_bash
def test_build_script_preflight_is_skipped_when_curl_is_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    bin_dir = tmp_path / "nocur"
    bin_dir.mkdir()
    for tool in ("dirname", "basename", "sed", "grep", "head", "git", "cat"):
        resolved = shutil.which(tool)
        assert resolved, f"{tool} is required to run build.sh"
        (bin_dir / tool).symlink_to(resolved)
    docker_log = tmp_path / "docker.log"
    _write_stub(bin_dir / "docker", STUB_DOCKER)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("DOCKER_CALL_LOG", str(docker_log))
    monkeypatch.delenv("PHUB_REMOTE_VERSION", raising=False)

    result = _run_build("-t", "v9.9.9")

    assert result.returncode == 0, result.stderr
    assert "Detected helper release: v9.9.9" in result.stdout
    # No candidate list, no probe output: the whole preflight block is skipped.
    assert "Helper release candidates" not in result.stdout
    assert "no phub-remote helper assets found" not in result.stderr
    assert docker_log.exists()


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
