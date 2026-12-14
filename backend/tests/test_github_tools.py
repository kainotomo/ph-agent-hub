# =============================================================================
# PH Agent Hub — GitHub tool extension tests (Issue #705)
# =============================================================================
# Covers the verbs added so that routine GitHub work (read/close an issue,
# inspect a PR, list commits, list workflow runs) never needs an authenticated
# shell inside a confined remote workspace.
# =============================================================================

from unittest.mock import AsyncMock, Mock, patch

import pytest

pytestmark = [pytest.mark.unit]


def _resp(status_code: int = 200, json_data=None, text: str = "", headers=None):
    """A minimal stand-in for ``httpx.Response`` (json/raise_for_status are sync)."""
    mock = Mock()
    mock.status_code = status_code
    mock.raise_for_status = Mock()
    mock.json = Mock(return_value=json_data if json_data is not None else {})
    mock.text = text
    mock.headers = {"X-RateLimit-Remaining": "77", **(headers or {})}
    mock.url = "http://example.com"
    return mock


def _client(response):
    client = AsyncMock()
    client.__aenter__.return_value = client
    for method in ("get", "post", "put", "patch", "delete"):
        setattr(client, method, AsyncMock(return_value=response))
    return client


@pytest.fixture
def tools():
    from src.tools.github import build_github_tools

    bundle = build_github_tools(
        {"token": "mock-tenant-token", "allowed_repos": ["owner/repo"]}
    )
    return {tool.name: tool for tool in bundle}


def test_new_verbs_are_registered(tools):
    expected = {
        "get_issue",
        "update_issue",
        "list_commits",
        "get_pull_request",
        "list_workflow_runs",
    }
    assert expected <= set(tools)
    # The pre-existing surface must stay intact (no renames, no drops).
    assert {
        "search_code",
        "list_issues",
        "list_pull_requests",
        "get_file_content",
        "create_issue",
        "create_pull_request",
        "comment_on_issue",
        "create_or_update_file",
        "merge_pull_request",
        "add_issue_labels",
    } <= set(tools)


# ---------------------------------------------------------------- get_issue


async def test_get_issue_success(tools):
    response = _resp(
        json_data={
            "number": 705,
            "title": "Confined workspace tooling has no way to authenticate",
            "state": "open",
            "state_reason": None,
            "body": "## Context",
            "labels": [{"name": "backlog"}],
            "user": {"login": "phalouvas"},
            "comments": 0,
            "html_url": "https://github.com/owner/repo/issues/705",
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
            "closed_at": None,
        }
    )
    client = _client(response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_issue"](repo="owner/repo", issue_number=705)

    assert result["number"] == 705
    assert result["state"] == "open"
    assert result["labels"] == ["backlog"]
    assert result["user"] == "phalouvas"
    assert result["rate_limit_remaining"] == "77"
    client.get.assert_awaited_once()
    assert "/repos/owner/repo/issues/705" in client.get.await_args.args[0]


async def test_get_issue_not_found(tools):
    client = _client(_resp(status_code=404, json_data={"message": "Not Found"}))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_issue"](repo="owner/repo", issue_number=1)
    assert "Resource not found" in result["error"]


async def test_get_issue_rejects_unlisted_repo(tools):
    result = await tools["get_issue"](repo="other/repo", issue_number=1)
    assert "not in the allowed list" in result["error"]


async def test_get_issue_rejects_invalid_number(tools):
    result = await tools["get_issue"](repo="owner/repo", issue_number=0)
    assert "Invalid issue number" in result["error"]


# ------------------------------------------------------------- update_issue


async def test_update_issue_closes_with_patch(tools):
    response = _resp(
        json_data={
            "number": 705,
            "title": "Close me",
            "state": "closed",
            "state_reason": "completed",
            "labels": [],
            "html_url": "https://github.com/owner/repo/issues/705",
        }
    )
    client = _client(response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["update_issue"](
            repo="owner/repo", issue_number=705, state="closed"
        )

    assert result["state"] == "closed"
    client.patch.assert_awaited_once()
    assert "/repos/owner/repo/issues/705" in client.patch.await_args.args[0]
    assert client.patch.await_args.kwargs["json"] == {"state": "closed"}


async def test_update_issue_sends_only_provided_fields(tools):
    client = _client(_resp(json_data={"number": 7, "state": "open", "title": "T"}))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        await tools["update_issue"](
            repo="owner/repo",
            issue_number=7,
            title="T",
            labels=["bug", "urgent"],
        )
    assert client.patch.await_args.kwargs["json"] == {
        "title": "T",
        "labels": ["bug", "urgent"],
    }


async def test_update_issue_requires_a_change(tools):
    result = await tools["update_issue"](repo="owner/repo", issue_number=7)
    assert "Nothing to update" in result["error"]


async def test_update_issue_rejects_bad_state(tools):
    result = await tools["update_issue"](
        repo="owner/repo", issue_number=7, state="archived"
    )
    assert "Invalid issue state" in result["error"]


# -------------------------------------------------------------- list_commits


async def test_list_commits_success(tools):
    response = _resp(
        json_data=[
            {
                "sha": "abc123",
                "commit": {
                    "message": "fix: thing\n\nLong body that must be trimmed",
                    "author": {"name": "Panos", "date": "2026-12-14T00:00:00Z"},
                },
                "author": {"login": "phalouvas"},
                "html_url": "https://github.com/owner/repo/commit/abc123",
            }
        ]
    )
    client = _client(response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo", branch="issue/705")

    assert result["count"] == 1
    assert result["commits"][0]["message"] == "fix: thing"
    assert result["commits"][0]["author"] == "phalouvas"
    endpoint = client.get.await_args.args[0]
    assert "/repos/owner/repo/commits" in endpoint
    assert "sha=issue%2F705" in endpoint


async def test_list_commits_clamps_per_page(tools):
    client = _client(_resp(json_data=[]))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo", per_page=5000)
    assert result["count"] == 0
    assert "per_page=100" in client.get.await_args.args[0]


# --------------------------------------------------------- get_pull_request


async def test_get_pull_request_success(tools):
    response = _resp(
        json_data={
            "number": 12,
            "title": "Add feature",
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"ref": "issue/705"},
            "base": {"ref": "main"},
            "additions": 10,
            "deletions": 2,
            "changed_files": 3,
            "body": "Body",
            "user": {"login": "phalouvas"},
            "html_url": "https://github.com/owner/repo/pull/12",
            "created_at": "2026-12-14T00:00:00Z",
            "updated_at": "2026-12-14T00:00:00Z",
            "merged_at": None,
        }
    )
    client = _client(response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_pull_request"](repo="owner/repo", pull_number=12)

    assert result["head"] == "issue/705"
    assert result["base"] == "main"
    assert result["mergeable"] is True
    assert result["changed_files"] == 3
    assert "/repos/owner/repo/pulls/12" in client.get.await_args.args[0]


async def test_get_pull_request_rejects_invalid_number(tools):
    result = await tools["get_pull_request"](repo="owner/repo", pull_number=0)
    assert "Invalid pull request number" in result["error"]


# ------------------------------------------------------ list_workflow_runs


async def test_list_workflow_runs_success_with_filters(tools):
    response = _resp(
        json_data={
            "total_count": 1,
            "workflow_runs": [
                {
                    "id": 99,
                    "name": "CI",
                    "head_branch": "issue/705",
                    "head_sha": "abc123",
                    "status": "completed",
                    "conclusion": "success",
                    "event": "push",
                    "created_at": "2026-12-14T00:00:00Z",
                    "html_url": "https://github.com/owner/repo/actions/runs/99",
                }
            ],
        }
    )
    client = _client(response)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_workflow_runs"](
            repo="owner/repo", branch="issue/705", status="completed"
        )

    assert result["total_count"] == 1
    assert result["runs"][0]["conclusion"] == "success"
    endpoint = client.get.await_args.args[0]
    assert "/repos/owner/repo/actions/runs" in endpoint
    assert "branch=issue%2F705" in endpoint
    assert "status=completed" in endpoint


async def test_list_workflow_runs_rejects_unlisted_repo(tools):
    result = await tools["list_workflow_runs"](repo="other/repo")
    assert "not in the allowed list" in result["error"]


# ---------------------------------------------------------------- auth/errors


async def test_gitlab_provider_reports_unsupported(tools):
    from src.tools.github import build_github_tools

    gitlab = {
        tool.name: tool
        for tool in build_github_tools({"token": "t", "provider": "gitlab"})
    }
    result = await gitlab["get_issue"](repo="owner/repo", issue_number=1)
    assert "GitLab" in result["error"]


async def test_401_maps_to_authentication_error(tools):
    client = _client(_resp(status_code=401, text='{"message":"Bad credentials"}'))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo")
    assert "Authentication failed" in result["error"]
