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


def _seq_client(*, get=None, post=None, put=None, patch=None, delete=None):
    """AsyncClient mock whose methods can be given response sequences."""
    client = AsyncMock()
    client.__aenter__.return_value = client
    for method, responses in (
        ("get", get),
        ("post", post),
        ("put", put),
        ("patch", patch),
        ("delete", delete),
    ):
        mock_method = AsyncMock()
        if isinstance(responses, (list, tuple)):
            mock_method.side_effect = list(responses)
        elif isinstance(responses, BaseException):
            mock_method.side_effect = responses
        elif responses is not None:
            mock_method.return_value = responses
        setattr(client, method, mock_method)
    return client


def _repo_response(**overrides):
    data = {
        "default_branch": "main",
        "private": False,
        "archived": False,
        "permissions": {"push": True, "pull": True, "admin": False},
        "allow_merge_commit": True,
        "allow_squash_merge": True,
        "allow_rebase_merge": True,
    }
    data.update(overrides)
    return _resp(json_data=data, headers={"X-OAuth-Scopes": "repo"})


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


# ------------------------------------------------- Issue #712 delivery tools


def test_delivery_verbs_are_registered_after_existing_ones(tools):
    names = list(tools)
    for name in (
        "get_repo_access",
        "create_branch",
        "commit_files",
        "create_tag",
        "create_release",
    ):
        assert name in tools
    # Appended after the pre-existing 15 verbs, in issue order.
    assert names[-7:] == [
        "get_repo_access",
        "create_branch",
        "commit_files",
        "create_tag",
        "create_release",
        # Issue #770 additions — appended so existing positions stay stable.
        "delete_branch",
        "wait_for_workflow_run",
    ]


async def test_get_repo_access_reports_delivery_capability(tools):
    client = _seq_client(get=_repo_response())
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_repo_access"](
            repo="owner/repo", branch="issue/701", base="main", tag="v4.1.2"
        )

    assert result["can_deliver"] is True
    assert all(result["capabilities"].values())
    assert result["blockers"] == []
    assert result["token"]["source"] == "tenant"
    assert result["token"]["scopes"] == ["repo"]
    assert result["repository"]["default_branch"] == "main"
    assert result["hub_tools"]["create_release"] == "create_release"
    assert "git push -u origin issue/701" in result["fallback_commands"]
    assert (
        "gh pr create --repo owner/repo --head issue/701 --base main --fill"
        in result["fallback_commands"]
    )
    assert any("v4.1.2" in command for command in result["fallback_commands"])
    assert "mock-tenant-token" not in str(result)


async def test_get_repo_access_reports_missing_push_permission(tools):
    client = _seq_client(
        get=_repo_response(permissions={"push": False, "pull": True, "admin": False})
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_repo_access"](repo="owner/repo")

    assert result["can_deliver"] is False
    assert all(value is False for value in result["capabilities"].values())
    codes = {blocker["code"] for blocker in result["blockers"]}
    assert "no_push_permission" in codes
    assert result["fallback_commands"]
    assert "cannot complete" in result["summary"].lower()


async def test_get_repo_access_no_token_does_not_call_github():
    from src.tools.github import build_github_tools

    no_token = {
        tool.name: tool
        for tool in build_github_tools({"allowed_repos": ["owner/repo"]})
    }
    with patch("src.tools.github.httpx.AsyncClient") as mock_client:
        result = await no_token["get_repo_access"](repo="owner/repo")

    mock_client.assert_not_called()
    assert result["can_deliver"] is False
    assert result["blockers"][0]["code"] == "no_token"
    assert result["token"] == {"source": "none", "scopes": None, "valid": None}


async def test_get_repo_access_reports_user_token_without_leaking_it():
    import json

    from src.tools.github import build_github_tools

    cred = Mock()
    cred.status = "active"
    cred.credentials = json.dumps({"access_token": "user-secret-token"})
    tools = {
        tool.name: tool
        for tool in build_github_tools(
            {"allowed_repos": ["owner/repo"]}, user_credentials=[cred]
        )
    }
    client = _seq_client(get=_repo_response())
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_repo_access"](repo="owner/repo")

    assert result["can_deliver"] is True
    assert result["token"]["source"] == "user"
    assert "user-secret-token" not in str(result)
    headers = client.get.await_args.kwargs["headers"]
    assert headers["Authorization"] == "Bearer user-secret-token"


async def test_get_repo_access_rejects_unlisted_repo(tools):
    result = await tools["get_repo_access"](repo="other/repo")
    assert result["can_deliver"] is False
    assert result["blockers"][0]["code"] == "repo_not_allowed"


async def test_get_repo_access_network_failure_is_not_a_branch_error(tools):
    import httpx

    client = _seq_client(get=httpx.ConnectError("no route"))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_repo_access"](repo="owner/repo")
    assert result["can_deliver"] is False
    network = [b for b in result["blockers"] if b["code"] == "network_unreachable"]
    assert len(network) == 1
    assert "egress/network failure" in network[0]["message"]


async def test_get_repo_access_archived_repository_blocks_delivery(tools):
    client = _seq_client(get=_repo_response(archived=True))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_repo_access"](repo="owner/repo")
    assert result["can_deliver"] is False
    assert any(b["code"] == "repository_archived" for b in result["blockers"])


async def test_get_repo_access_gitlab_reports_unsupported():
    from src.tools.github import build_github_tools

    gitlab = {
        tool.name: tool
        for tool in build_github_tools(
            {"token": "t", "provider": "gitlab", "allowed_repos": ["owner/repo"]}
        )
    }
    result = await gitlab["get_repo_access"](repo="owner/repo")
    assert result["can_deliver"] is False
    assert result["blockers"][0]["code"] == "unsupported_provider"


async def test_get_file_content_missing_ref_is_ref_not_found(tools):
    client = _seq_client(
        get=_resp(
            status_code=404,
            json_data={"message": "No commit found for the ref issue/701"},
        )
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_file_content"](
            repo="owner/repo", path="README.md", ref="issue/701"
        )
    assert result["error_kind"] == "ref_not_found"
    assert "issue/701" in result["error"]
    assert "not have been pushed" in result["error"]
    assert "not a repository-name or credential error" in result["error"]


async def test_generic_404_probes_repo_and_ref(tools):
    client = _seq_client(
        get=[
            _resp(status_code=404, json_data={"message": "Not Found"}),
            _repo_response(),
            _resp(
                status_code=404,
                json_data={"message": "No commit found for SHA: issue/701"},
            ),
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_file_content"](
            repo="owner/repo", path="README.md", ref="issue/701"
        )
    assert result["error_kind"] == "ref_not_found"
    assert "issue/701" in result["error"]


async def test_generic_404_with_missing_repo_is_repo_error(tools):
    client = _seq_client(
        get=[
            _resp(status_code=404, json_data={"message": "Not Found"}),
            _resp(status_code=404, json_data={"message": "Not Found"}),
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["get_file_content"](
            repo="owner/repo", path="README.md", ref="issue/701"
        )
    assert result["error_kind"] == "repo_not_found_or_no_access"
    assert "Repository 'owner/repo'" in result["error"]


async def test_403_permission_error_is_not_rate_limit(tools):
    client = _seq_client(
        get=_resp(
            status_code=403,
            json_data={"message": "Resource not accessible by personal access token"},
            text='{"message":"Resource not accessible by personal access token"}',
            headers={
                "X-Accepted-OAuth-Scopes": "repo",
                "X-OAuth-Scopes": "public_repo",
            },
        )
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo")
    assert result["error_kind"] == "insufficient_permissions"
    assert "permissions problem" in result["error"]
    assert "Required scopes: repo" in result["error"]


async def test_network_error_maps_to_network_unreachable(tools):
    import httpx

    client = _seq_client(get=httpx.ConnectError("connection blocked"))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo")
    assert result["error_kind"] == "network_unreachable"
    assert "egress/network failure" in result["error"]


async def test_timeout_maps_to_timeout_kind(tools):
    import httpx

    client = _seq_client(get=httpx.TimeoutException("Timed out"))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_commits"](repo="owner/repo")
    assert result["error_kind"] == "timeout"


async def test_list_pull_requests_empty_has_honest_metadata(tools):
    client = _seq_client(get=_resp(json_data=[]))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["list_pull_requests"](repo="owner/repo")
    assert result["total"] == 0
    assert result["count"] == 0
    assert result["state"] == "open"
    assert "not proof" in result["note"]


# ------------------------------------------------------------ create_branch


async def test_create_branch_success(tools):
    client = _seq_client(
        get=_resp(json_data={"sha": "source-sha"}),
        post=_resp(
            status_code=201,
            json_data={"ref": "refs/heads/issue/712", "object": {"sha": "source-sha"}},
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_branch"](
            repo="owner/repo", branch="issue/712", from_ref="main"
        )
    assert result["created"] is True
    assert result["sha"] == "source-sha"
    assert result["source"] == "main"
    post_call = client.post.await_args
    assert post_call.kwargs["json"] == {
        "ref": "refs/heads/issue/712",
        "sha": "source-sha",
    }


async def test_create_branch_existing_is_idempotent(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"sha": "source-sha"}),
            _resp(
                json_data={
                    "ref": "refs/heads/issue/712",
                    "object": {"sha": "existing-sha"},
                }
            ),
        ],
        post=_resp(
            status_code=422,
            json_data={"message": "Reference already exists"},
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_branch"](
            repo="owner/repo", branch="issue/712", from_ref="main"
        )
    assert result["created"] is False
    assert result["already_existed"] is True
    assert result["sha"] == "existing-sha"


async def test_create_branch_missing_source_is_ref_not_found(tools):
    client = _seq_client(
        get=_resp(
            status_code=404,
            json_data={"message": "No commit found for SHA: missing"},
        )
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_branch"](
            repo="owner/repo", branch="issue/712", from_ref="missing"
        )
    assert result["error_kind"] == "ref_not_found"
    assert "missing" in result["error"]


async def test_create_branch_without_token_returns_no_credentials():
    from src.tools.github import build_github_tools

    no_token = {
        tool.name: tool
        for tool in build_github_tools({"allowed_repos": ["owner/repo"]})
    }
    result = await no_token["create_branch"](
        repo="owner/repo", branch="issue/712", from_ref="main"
    )
    assert result["error_kind"] == "no_credentials"
    assert result["fallback_commands"]


# -------------------------------------------------------------- commit_files


async def test_commit_files_success(tools):
    from src.tools.github import _git_blob_sha

    blob_sha = _git_blob_sha(b"print('hi')\n")
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": blob_sha}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(
            json_data={"ref": "refs/heads/issue/712", "object": {"sha": "new-commit"}}
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/712",
            message="fix: thing",
            files=[
                {"path": "src/a.py", "content": "print('hi')\n"},
                {"path": "old.txt", "delete": True},
            ],
            expected_head_sha="head-sha",
        )
    assert result["committed"] is True
    assert result["commit_sha"] == "new-commit"
    assert result["parent_sha"] == "head-sha"
    assert result["files"] == [
        {"path": "src/a.py", "action": "written"},
        {"path": "old.txt", "action": "deleted"},
    ]
    # exactly one blob: the deleted file needs no blob
    assert client.post.await_count == 3
    tree_payload = client.post.await_args_list[1].kwargs["json"]
    assert tree_payload["base_tree"] == "base-tree"
    assert tree_payload["tree"][1]["sha"] is None
    patch_payload = client.patch.await_args.kwargs["json"]
    assert patch_payload == {"sha": "new-commit", "force": False}


async def test_commit_files_missing_branch_is_ref_not_found(tools):
    client = _seq_client(
        get=_resp(status_code=404, json_data={"message": "Branch not found"})
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/712",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
        )
    assert result["error_kind"] == "ref_not_found"
    assert "create_branch" in result["error"]


async def test_commit_files_head_mismatch_creates_nothing(tools):
    client = _seq_client(
        get=_resp(json_data={"object": {"sha": "head-sha"}}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/712",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
            expected_head_sha="other-sha",
        )
    assert result["error_kind"] == "head_mismatch"
    assert client.post.await_count == 0


async def test_commit_files_failure_before_ref_update_leaves_ref_untouched(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
        ],
        post=_resp(
            status_code=500,
            json_data={"message": "upstream boom"},
            text='{"message":"upstream boom"}',
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/712",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
        )
    assert result["stage"] == "blob"
    assert result["ref_updated"] is False
    assert client.patch.await_count == 0


async def test_commit_files_validates_paths(tools):
    result = await tools["commit_files"](
        repo="owner/repo",
        branch="issue/712",
        message="fix",
        files=[{"path": "../escape.txt", "content": "x"}],
    )
    assert result["error_kind"] == "validation_error"

    result = await tools["commit_files"](
        repo="owner/repo",
        branch="issue/712",
        message="fix",
        files=[],
    )
    assert result["error_kind"] == "validation_error"


# ---------------------------------------------------------------- create_tag


async def test_create_tag_existing_returns_existing(tools):
    client = _seq_client(
        get=_resp(json_data={"object": {"sha": "tag-ref-sha"}}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_tag"](repo="owner/repo", tag="v4.1.2")
    assert result["created"] is False
    assert result["already_existed"] is True
    assert result["ref_sha"] == "tag-ref-sha"
    assert client.post.await_count == 0


async def test_create_tag_annotated_success(tools):
    client = _seq_client(
        get=[
            _resp(status_code=404, json_data={"message": "Not Found"}),
            _repo_response(),
            _resp(
                status_code=404,
                json_data={"message": "No commit found for SHA: v4.1.2"},
            ),
            _resp(json_data={"sha": "target-sha"}),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": "tag-object-sha"}),
            _resp(
                status_code=201,
                json_data={"ref": "refs/tags/v4.1.2", "object": {"sha": "tag-object-sha"}},
            ),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_tag"](
            repo="owner/repo", tag="v4.1.2", target="main", message="release"
        )
    assert result["created"] is True
    assert result["annotated"] is True
    assert result["target_sha"] == "target-sha"
    assert result["ref_sha"] == "tag-object-sha"
    tag_object_payload = client.post.await_args_list[0].kwargs["json"]
    assert tag_object_payload["tag"] == "v4.1.2"
    assert tag_object_payload["object"] == "target-sha"
    ref_payload = client.post.await_args_list[1].kwargs["json"]
    assert ref_payload == {"ref": "refs/tags/v4.1.2", "sha": "tag-object-sha"}


# ------------------------------------------------------------ create_release


async def test_create_release_existing_tag(tools):
    client = _seq_client(
        get=_resp(json_data={"object": {"sha": "tag-sha"}}),
        post=_resp(
            status_code=201,
            json_data={
                "id": 99,
                "tag_name": "v4.1.2",
                "name": "v4.1.2",
                "html_url": "https://github.com/owner/repo/releases/tag/v4.1.2",
                "draft": False,
                "prerelease": False,
            },
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_release"](
            repo="owner/repo", tag="v4.1.2", name="v4.1.2", body="notes"
        )
    assert result["created"] is True
    assert result["release_id"] == 99
    assert result["tag_created_by_release"] is False
    payload = client.post.await_args.kwargs["json"]
    assert payload["tag_name"] == "v4.1.2"
    assert "target_commitish" not in payload


async def test_create_release_missing_tag_without_target_refuses(tools):
    client = _seq_client(
        get=[
            _resp(status_code=404, json_data={"message": "Not Found"}),
            _repo_response(),
            _resp(
                status_code=404,
                json_data={"message": "No commit found for SHA: v4.1.2"},
            ),
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_release"](repo="owner/repo", tag="v4.1.2")
    assert result["error_kind"] == "tag_not_found"
    assert "create_tag" in result["error"]
    assert client.post.await_count == 0


async def test_create_release_missing_tag_with_target_sets_commitish(tools):
    client = _seq_client(
        get=[
            _resp(status_code=404, json_data={"message": "Not Found"}),
            _repo_response(),
            _resp(
                status_code=404,
                json_data={"message": "No commit found for SHA: v4.1.2"},
            ),
        ],
        post=_resp(
            status_code=201,
            json_data={
                "id": 100,
                "tag_name": "v4.1.2",
                "name": "v4.1.2",
                "html_url": "https://github.com/owner/repo/releases/tag/v4.1.2",
                "draft": False,
                "prerelease": False,
            },
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_release"](
            repo="owner/repo", tag="v4.1.2", target="main"
        )
    assert result["created"] is True
    assert result["tag_created_by_release"] is True
    assert client.post.await_args.kwargs["json"]["target_commitish"] == "main"


async def test_create_release_already_exists_returns_existing(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "tag-sha"}}),
            _resp(
                json_data={
                    "id": 77,
                    "tag_name": "v4.1.2",
                    "name": "v4.1.2",
                    "html_url": "https://github.com/owner/repo/releases/tag/v4.1.2",
                    "draft": False,
                    "prerelease": False,
                }
            ),
        ],
        post=_resp(
            status_code=422,
            json_data={
                "message": "Validation Failed",
                "errors": [
                    {
                        "resource": "Release",
                        "code": "already_exists",
                        "field": "tag_name",
                    }
                ],
            },
        ),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["create_release"](repo="owner/repo", tag="v4.1.2")
    assert result["created"] is False
    assert result["already_existed"] is True
    assert result["release_id"] == 77


async def test_new_write_verbs_reject_gitlab():
    from src.tools.github import build_github_tools

    gitlab = {
        tool.name: tool
        for tool in build_github_tools(
            {"token": "t", "provider": "gitlab", "allowed_repos": ["owner/repo"]}
        )
    }
    branch = await gitlab["create_branch"](
        repo="owner/repo", branch="issue/712", from_ref="main"
    )
    tag = await gitlab["create_tag"](repo="owner/repo", tag="v1")
    release = await gitlab["create_release"](repo="owner/repo", tag="v1")
    for result in (branch, tag, release):
        assert result["error_kind"] == "unsupported_provider"
        assert "GitLab" in result["error"]


# ===========================================================================
# Issue #770 — delivery correctness: blob verification, delete_branch, labels
# ===========================================================================


async def test_commit_files_rejects_invalid_base64_before_any_request(tools):
    client = _seq_client()
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "a.bin", "content": "not base64!!", "encoding": "base64"}],
        )
    assert result["error_kind"] == "validation_error"
    assert "base64" in result["error"]
    assert client.get.await_count == 0
    assert client.post.await_count == 0


async def test_commit_files_content_mismatch_aborts_before_tree(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            # GET /git/blobs/{sha} — GitHub stored something else.
            _resp(
                json_data={
                    "content": "c2hvdWxkIG5vdCBiZSB0aGlz",
                    "encoding": "base64",
                }
            ),
        ],
        post=[_resp(status_code=201, json_data={"sha": "unexpected-blob-sha"})],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "src/a.py", "content": "print('hi')\n"}],
        )
    assert result["error_kind"] == "content_mismatch"
    assert result["stage"] == "blob"
    assert result["path"] == "src/a.py"
    assert result["ref_updated"] is False
    assert result["fallback_commands"]
    # one blob POST only: no tree, no commit, no ref PATCH
    assert client.post.await_count == 1
    assert client.patch.await_count == 0


async def test_commit_files_accepts_blob_when_refetched_content_matches(tools):
    import base64 as _b64

    body = b"print('hi')\n"
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _resp(
                json_data={
                    "content": _b64.b64encode(body).decode(),
                    "encoding": "base64",
                }
            ),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": "different-blob-id"}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "src/a.py", "content": "print('hi')\n"}],
        )
    assert result["committed"] is True
    assert result["commit_sha"] == "new-commit"


async def test_delete_branch_success(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "branch-head-sha"}}),
            _repo_response(default_branch="main"),
        ],
        delete=_resp(status_code=204),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["delete_branch"](repo="owner/repo", branch="issue/770")
    assert result["deleted"] is True
    assert result["already_gone"] is False
    assert result["deleted_sha"] == "branch-head-sha"
    assert result["manual_command"] == "git push origin --delete issue/770"
    assert client.delete.await_count == 1


async def test_delete_branch_already_gone_is_idempotent(tools):
    client = _seq_client(
        get=[
            # the ref itself is gone …
            _resp(status_code=404, json_data={"message": "Not Found"}),
            # … the repository is there …
            _repo_response(),
            # … and the commit probe confirms the ref is what is missing.
            _resp(status_code=404, json_data={"message": "No commit found for SHA"}),
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["delete_branch"](repo="owner/repo", branch="issue/770")
    assert result["deleted"] is False
    assert result["already_gone"] is True
    assert client.delete.await_count == 0


async def test_delete_branch_expected_sha_mismatch_deletes_nothing(tools):
    client = _seq_client(
        get=_resp(json_data={"object": {"sha": "actual-sha"}}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["delete_branch"](
            repo="owner/repo", branch="issue/770", expected_sha="other-sha"
        )
    assert result["error_kind"] == "head_mismatch"
    assert client.delete.await_count == 0


async def test_delete_branch_refuses_default_branch(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "main-sha"}}),
            _repo_response(default_branch="main"),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["delete_branch"](repo="owner/repo", branch="main")
    assert result["error_kind"] == "protected_ref"
    assert client.delete.await_count == 0


async def test_delete_branch_refuses_repo_outside_allowlist(tools):
    result = await tools["delete_branch"](repo="other/repo", branch="issue/770")
    assert result["error_kind"] == "repo_not_allowed"


async def test_delete_branch_gitlab_is_unsupported_provider():
    from src.tools.github import build_github_tools

    bundle = {
        tool.name: tool
        for tool in build_github_tools(
            {
                "provider": "gitlab",
                "token": "gl-token",
                "allowed_repos": ["owner/repo"],
            }
        )
    }
    result = await bundle["delete_branch"](repo="owner/repo", branch="issue/770")
    assert result["error_kind"] == "unsupported_provider"


async def test_delete_branch_without_token_returns_no_credentials():
    from src.tools.github import build_github_tools

    no_token = {
        tool.name: tool
        for tool in build_github_tools({"allowed_repos": ["owner/repo"]})
    }
    result = await no_token["delete_branch"](repo="owner/repo", branch="issue/770")
    assert result["error_kind"] == "no_credentials"


async def test_get_repo_access_reports_delete_branch_capability(tools):
    client = _seq_client(get=_repo_response())
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        report = await tools["get_repo_access"](repo="owner/repo")
    assert report["can_deliver"] is True
    assert report["capabilities"]["delete_branch"] is True
    assert report["hub_tools"]["delete_branch"] == "delete_branch"


# ------------------------------------------------------------ add_issue_labels


async def test_add_issue_labels_additive_default(tools):
    client = _seq_client(
        post=_resp(status_code=200, json_data=[{"name": "bug"}, {"name": "triage"}]),
        get=_resp(json_data=[{"name": "bug"}, {"name": "triage"}]),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["add_issue_labels"](
            repo="owner/repo", issue_number=7, labels=["triage"]
        )
    assert result["labels"] == ["bug", "triage"]
    assert result["added"] == ["triage"]
    assert result["removed"] == []
    assert result["replaced"] is False
    assert client.post.await_count == 1
    assert client.put.await_count == 0


async def test_add_issue_labels_replace_uses_put(tools):
    client = _seq_client(
        put=_resp(json_data=[{"name": "bug"}]),
        get=_resp(json_data=[{"name": "bug"}]),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["add_issue_labels"](
            repo="owner/repo", issue_number=7, labels=["bug"], replace=True
        )
    assert result["replaced"] is True
    assert result["labels"] == ["bug"]
    assert client.put.await_count == 1
    assert client.post.await_count == 0


async def test_add_issue_labels_remove_tolerates_missing(tools):
    client = _seq_client(
        delete=[
            _resp(status_code=200, json_data=[]),
            _resp(status_code=404, json_data={"message": "Label does not exist"}),
        ],
        get=_resp(json_data=[{"name": "bug"}]),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["add_issue_labels"](
            repo="owner/repo",
            issue_number=7,
            remove=["stale", "never-existed"],
        )
    assert result["removed"] == ["stale"]
    assert result["removed_missing"] == ["never-existed"]
    assert result["labels"] == ["bug"]
    assert client.delete.await_count == 2


async def test_add_issue_labels_requires_something_to_do(tools):
    result = await tools["add_issue_labels"](repo="owner/repo", issue_number=7)
    assert "error" in result
    assert "labels" in result["error"]


# ===========================================================================
# Issue #770 — commit_files "edits" mode (patch an existing file in place)
# ===========================================================================


def _contents_resp(path_sha: str, text: str, *, with_content: bool = True):
    import base64 as _b64

    data = {
        "type": "file",
        "path": "docs/a.md",
        "sha": path_sha,
        "size": len(text.encode("utf-8")),
        "encoding": "base64" if with_content else "none",
    }
    if with_content:
        data["content"] = _b64.b64encode(text.encode("utf-8")).decode()
    return _resp(json_data=data)


def _edit_chain(*, new_text: str, old_sha: str, with_content: bool = True,
                old_text: str = "line one\nline two\n"):
    """A commit_files HTTP script: head, tree, contents, blob, tree, commit, ref."""
    from src.tools.github import _git_blob_sha

    new_sha = _git_blob_sha(new_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text, with_content=with_content),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": new_sha}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )
    return client, new_sha


async def test_commit_files_edits_single_edit(tools):
    from src.tools.github import _git_blob_sha

    old_text = "line one\nline two\n"
    new_text = "line one\nline 2\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client, new_sha = _edit_chain(new_text=new_text, old_sha=old_sha)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: reword",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "line two", "new_string": "line 2"}],
            }],
        )
    assert result["committed"] is True
    assert result["commit_sha"] == "new-commit"
    assert result["files"] == [{
        "path": "docs/a.md",
        "action": "edited",
        "replacements": 1,
        "before_sha": old_sha,
        "after_sha": new_sha,
    }]
    # the blob POST carried the patched text, not the whole original
    blob_payload = client.post.await_args_list[0].kwargs["json"]
    assert blob_payload == {"content": new_text, "encoding": "utf-8"}


async def test_commit_files_edits_apply_in_order(tools):
    old_text = "a\nb\nc\n"
    new_text = "a\nB\nC\n"
    from src.tools.github import _git_blob_sha

    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client, _ = _edit_chain(new_text=new_text, old_sha=old_sha, old_text=old_text)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: caps",
            files=[{
                "path": "docs/a.md",
                "edits": [
                    {"old_string": "b", "new_string": "B"},
                    {"old_string": "c", "new_string": "C"},
                ],
            }],
        )
    assert result["committed"] is True
    assert result["files"][0]["replacements"] == 2
    assert client.post.await_args_list[0].kwargs["json"]["content"] == new_text


async def test_commit_files_edits_replace_all(tools):
    old_text = "x\nx\nx\n"
    new_text = "y\ny\ny\n"
    from src.tools.github import _git_blob_sha

    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client, _ = _edit_chain(new_text=new_text, old_sha=old_sha, old_text=old_text)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: rename",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "x", "new_string": "y", "replace_all": True}],
            }],
        )
    assert result["files"][0]["replacements"] == 3


async def test_commit_files_edits_conflict_writes_nothing(tools):
    from src.tools.github import _git_blob_sha

    old_text = "line one\nline two\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: reword",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "nope", "new_string": "x"}],
            }],
        )
    assert result["error_kind"] == "edit_conflict"
    assert result["stage"] == "read"
    assert result["ref_updated"] is False
    assert client.post.await_count == 0
    assert client.patch.await_count == 0


async def test_commit_files_edits_ambiguous_anchor(tools):
    from src.tools.github import _git_blob_sha

    old_text = "dup\ndup\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: dedupe",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "dup\n", "new_string": "one\n"}],
            }],
        )
    assert result["error_kind"] == "edit_ambiguous"
    assert client.post.await_count == 0


async def test_commit_files_edits_expected_blob_sha_mismatch(tools):
    from src.tools.github import _git_blob_sha

    old_text = "line one\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: reword",
            files=[{
                "path": "docs/a.md",
                "expected_blob_sha": "deadbeef" * 5,
                "edits": [{"old_string": "one", "new_string": "1"}],
            }],
        )
    assert result["error_kind"] == "blob_mismatch"
    assert result["stage"] == "read"
    assert result["expected_sha"] == "deadbeef" * 5
    assert result["actual_sha"] == old_sha
    assert client.post.await_count == 0


async def test_commit_files_edits_binary_file_is_not_text(tools):
    import base64 as _b64

    from src.tools.github import _git_blob_sha

    raw = b"\x00\x01\x02\xff\xfe"
    old_sha = _git_blob_sha(raw)
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _resp(json_data={
                "type": "file",
                "sha": old_sha,
                "size": len(raw),
                "encoding": "base64",
                "content": _b64.b64encode(raw).decode(),
            }),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="bin: patch",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "a", "new_string": "b"}],
            }],
        )
    assert result["error_kind"] == "edit_not_text"
    assert client.post.await_count == 0


async def test_commit_files_edits_too_large_refused(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _resp(json_data={
                "type": "file",
                "sha": "big-sha",
                "size": 5 * 1024 * 1024 + 1,
                "encoding": "none",
            }),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: patch",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "a", "new_string": "b"}],
            }],
        )
    assert result["error_kind"] == "edit_too_large"
    assert result["stage"] == "read"
    assert client.post.await_count == 0


async def test_commit_files_edits_noop_creates_no_commit(tools):
    from src.tools.github import _git_blob_sha

    old_text = "same\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: noop",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "same", "new_string": "same"}],
            }],
        )
    assert result["committed"] is False
    assert result["commit_sha"] is None
    assert result["files"][0]["action"] == "unchanged"
    assert "no commit" in result["note"].lower()
    assert client.post.await_count == 0
    assert client.patch.await_count == 0


async def test_commit_files_edits_missing_path_is_path_not_found(tools):
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _resp(status_code=404, json_data={"message": "Not Found"}),
        ],
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: patch",
            files=[{
                "path": "docs/missing.md",
                "edits": [{"old_string": "a", "new_string": "b"}],
            }],
        )
    assert result["error_kind"] == "path_not_found"
    assert result["stage"] == "read"
    assert "content" in result["error"]
    assert client.post.await_count == 0


async def test_commit_files_edits_rejects_content_and_delete_combination(tools):
    client = _seq_client()
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        both = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: bad",
            files=[{
                "path": "docs/a.md",
                "content": "x",
                "edits": [{"old_string": "a", "new_string": "b"}],
            }],
        )
        deleted = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: bad",
            files=[{
                "path": "docs/a.md",
                "delete": True,
                "edits": [{"old_string": "a", "new_string": "b"}],
            }],
        )
        empty = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: bad",
            files=[
                {"path": "docs/a.md", "edits": [{"old_string": "", "new_string": "b"}]},
                {"path": "docs/b.md", "edits": []},
            ],
        )
    assert both["error_kind"] == "validation_error"
    assert deleted["error_kind"] == "validation_error"
    assert empty["error_kind"] == "validation_error"


async def test_commit_files_edits_mixed_with_content_and_delete(tools):
    from src.tools.github import _git_blob_sha

    old_text = "old\n"
    new_text = "new\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    edited_sha = _git_blob_sha(new_text.encode("utf-8"))
    fresh_sha = _git_blob_sha(b"fresh\n")
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text),
        ],
        post=[
            # blob POST order follows the files list: edit, then content
            _resp(status_code=201, json_data={"sha": edited_sha}),
            _resp(status_code=201, json_data={"sha": fresh_sha}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="chore: mixed",
            files=[
                {
                    "path": "docs/a.md",
                    "edits": [{"old_string": "old", "new_string": "new"}],
                },
                {"path": "docs/new.md", "content": "fresh\n"},
                {"path": "docs/gone.md", "delete": True},
            ],
        )
    assert result["committed"] is True
    actions = [entry["action"] for entry in result["files"]]
    assert actions == ["edited", "written", "deleted"]
    tree_payload = client.post.await_args_list[2].kwargs["json"]
    assert [entry["path"] for entry in tree_payload["tree"]] == [
        "docs/a.md",
        "docs/new.md",
        "docs/gone.md",
    ]
    assert tree_payload["tree"][2]["sha"] is None


async def test_commit_files_edits_falls_back_to_blob_api_above_one_mib(tools):
    """A file the contents API returns without inline content is read via blobs."""
    import base64 as _b64

    from src.tools.github import _git_blob_sha

    old_text = "big body\n"
    new_text = "big BODY\n"
    old_sha = _git_blob_sha(old_text.encode("utf-8"))
    new_sha = _git_blob_sha(new_text.encode("utf-8"))
    client = _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
            _contents_resp(old_sha, old_text, with_content=False),
            _resp(json_data={
                "sha": old_sha,
                "size": len(old_text),
                "encoding": "base64",
                "content": _b64.b64encode(old_text.encode("utf-8")).decode(),
            }),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": new_sha}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="docs: shout",
            files=[{
                "path": "docs/a.md",
                "edits": [{"old_string": "body", "new_string": "BODY"}],
            }],
        )
    assert result["committed"] is True
    blob_url = client.get.await_args_list[3].args[0]
    assert f"/git/blobs/{old_sha}" in blob_url


# ===========================================================================
# Issue #770 — commit author/committer + wait_for_workflow_run
# ===========================================================================


def _commit_chain(*, commit_post_index: int = 2):
    """get: head, commit-tree; post: blob, tree, commit; patch: ref."""
    return _seq_client(
        get=[
            _resp(json_data={"object": {"sha": "head-sha"}}),
            _resp(json_data={"tree": {"sha": "base-tree"}}),
        ],
        post=[
            _resp(status_code=201, json_data={"sha": "blob-sha"}),
            _resp(status_code=201, json_data={"sha": "new-tree"}),
            _resp(status_code=201, json_data={"sha": "new-commit"}),
        ],
        patch=_resp(json_data={"ref": "refs/heads/issue/770"}),
    )


def _with_blob_sha(monkeypatch, text: str):
    from src.tools.github import _git_blob_sha

    monkeypatch.setattr("src.tools.github._git_blob_sha", lambda data: "blob-sha")


async def test_commit_files_sends_author_and_committer(tools, monkeypatch):
    monkeypatch.setattr("src.tools.github._git_blob_sha", lambda data: "blob-sha")
    client = _commit_chain()
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
            author_name="Ada Lovelace",
            author_email="ada@example.com",
            committer_name="Grace Hopper",
            committer_email="grace@example.com",
        )
    assert result["committed"] is True
    commit_payload = client.post.await_args_list[2].kwargs["json"]
    assert commit_payload["author"] == {
        "name": "Ada Lovelace",
        "email": "ada@example.com",
    }
    assert commit_payload["committer"] == {
        "name": "Grace Hopper",
        "email": "grace@example.com",
    }
    assert result["author"]["name"] == "Ada Lovelace"


async def test_commit_files_without_author_omits_identity_keys(tools, monkeypatch):
    monkeypatch.setattr("src.tools.github._git_blob_sha", lambda data: "blob-sha")
    client = _commit_chain()
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
        )
    assert result["committed"] is True
    commit_payload = client.post.await_args_list[2].kwargs["json"]
    assert "author" not in commit_payload
    assert "committer" not in commit_payload


async def test_commit_files_author_name_without_email_is_validation_error(tools):
    client = _seq_client()
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["commit_files"](
            repo="owner/repo",
            branch="issue/770",
            message="fix: thing",
            files=[{"path": "a.txt", "content": "x"}],
            author_name="Ada Lovelace",
        )
    assert result["error_kind"] == "validation_error"
    assert "author_email" in result["error"]
    assert client.get.await_count == 0


async def test_commit_files_author_email_without_at_is_validation_error(tools):
    result = await tools["commit_files"](
        repo="owner/repo",
        branch="issue/770",
        message="fix: thing",
        files=[{"path": "a.txt", "content": "x"}],
        author_name="Ada",
        author_email="not-an-email",
    )
    assert result["error_kind"] == "validation_error"


# ------------------------------------------------------- wait_for_workflow_run


async def test_wait_for_workflow_run_returns_completed_run(tools):
    client = _seq_client(
        get=[
            _resp(
                json_data={
                    "id": 42,
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": "abc",
                    "head_branch": "issue/770",
                    "html_url": "https://github.com/owner/repo/actions/runs/42",
                }
            )
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["wait_for_workflow_run"](
            repo="owner/repo", run_id=42, timeout_seconds=1, poll_seconds=1
        )
    assert result["state"] == "completed"
    assert result["conclusion"] == "success"
    assert result["run_id"] == 42
    assert "failed_jobs" not in result


async def test_wait_for_workflow_run_failure_lists_failed_jobs(tools):
    client = _seq_client(
        get=[
            _resp(
                json_data={
                    "id": 42,
                    "name": "CI",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_sha": "abc",
                    "head_branch": "issue/770",
                }
            ),
            _resp(
                json_data={
                    "jobs": [
                        {"name": "backend", "conclusion": "failure"},
                        {"name": "frontend", "conclusion": "success"},
                    ]
                }
            ),
        ]
    )
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["wait_for_workflow_run"](
            repo="owner/repo", run_id=42, timeout_seconds=1, poll_seconds=1
        )
    assert result["state"] == "completed"
    assert result["conclusion"] == "failure"
    assert result["failed_jobs"] == ["backend"]


async def test_wait_for_workflow_run_times_out_as_in_progress(tools, monkeypatch):
    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr("src.tools.github.asyncio.sleep", _no_sleep)
    in_progress = _resp(
        json_data={
            "id": 42,
            "name": "CI",
            "status": "in_progress",
            "conclusion": None,
            "head_sha": "abc",
            "head_branch": "issue/770",
        }
    )
    client = _seq_client(get=in_progress)
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["wait_for_workflow_run"](
            repo="owner/repo", run_id=42, timeout_seconds=1, poll_seconds=1
        )
    assert result["state"] == "in_progress"
    assert result["run_id"] == 42
    assert "call again" in result["note"]


async def test_wait_for_workflow_run_unknown_branch_is_not_found(tools):
    client = _seq_client(get=_resp(json_data={"workflow_runs": []}))
    with patch("src.tools.github.httpx.AsyncClient", return_value=client):
        result = await tools["wait_for_workflow_run"](
            repo="owner/repo", branch="issue/770", timeout_seconds=1, poll_seconds=1
        )
    assert result["state"] == "not_found"


async def test_wait_for_workflow_run_rejects_repo_outside_allowlist(tools):
    result = await tools["wait_for_workflow_run"](repo="other/repo", run_id=1)
    assert result["error_kind"] == "repo_not_allowed"


async def test_wait_for_workflow_run_rejects_gitlab():
    from src.tools.github import build_github_tools

    gitlab = {
        t.name: t
        for t in build_github_tools({"provider": "gitlab", "token": "t"})
    }
    result = await gitlab["wait_for_workflow_run"](repo="owner/repo", run_id=1)
    assert "GitLab" in result["error"]
