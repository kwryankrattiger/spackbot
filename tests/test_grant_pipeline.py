import asyncio
import copy
import http
import sys
import types
from unittest import mock

import fakeredis
import gidgethub
import pytest

import spackbot.grant_deferral as grant_deferral
import spackbot.workers as workers


class FakeRepligitError(Exception):
    pass


@pytest.fixture(autouse=True)
def fake_repligit(monkeypatch):
    """Provide a stand-in repligit package (only installed in the worker image)."""
    pkg = types.ModuleType("repligit")
    exc = types.ModuleType("repligit.exceptions")
    exc.RepligitError = FakeRepligitError
    aio = types.ModuleType("repligit.asyncio")
    aio.ls_remote = mock.AsyncMock()
    aio.fetch_pack = mock.AsyncMock()
    aio.send_pack = mock.AsyncMock()
    monkeypatch.setitem(sys.modules, "repligit", pkg)
    monkeypatch.setitem(sys.modules, "repligit.exceptions", exc)
    monkeypatch.setitem(sys.modules, "repligit.asyncio", aio)
    return aio


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    conn = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(workers, "redis", conn)
    return conn


GL = "https://gitlab.example/api/v4/projects/57"
SYNC_BRANCH = "alice/spack-packages/fix-zlib/1234"
BASE_API = "https://api.github.com/repos/spack/spack-packages"
HEAD_API = "https://api.github.com/repos/alice/spack-packages"
DEFERRAL_KEY = "spack/spack-packages#1234"

HEAD_SHA = "a" * 40
PIPELINE_SHA = "b" * 40
OLD_FORK_POINT = "c" * 40  # older than the pipeline commit
NEW_FORK_POINT = "d" * 40  # newer than the pipeline commit

PR = {
    "number": 1234,
    "state": "open",
    "title": "zlib: fix build",
    "html_url": "https://github.com/spack/spack-packages/pull/1234",
    "head": {
        "sha": HEAD_SHA,
        "ref": "fix-zlib",
        "repo": {"full_name": "alice/spack-packages", "url": HEAD_API},
    },
    "base": {
        "ref": "develop",
        "repo": {
            "full_name": "spack/spack-packages",
            "url": BASE_API,
            "clone_url": "https://github.com/spack/spack-packages.git",
        },
    },
}

BASE_PERMISSION_URL = f"{BASE_API}/collaborators/maintainer/permission"
HEAD_PERMISSION_URL = f"{HEAD_API}/collaborators/maintainer/permission"

EVENT_DATA = {
    "installation": {"id": 42},
    "repository": {"name": "spack-packages", "full_name": "spack/spack-packages"},
    "issue": {
        "number": 1234,
        "comments_url": "comments",
        "pull_request": {"url": "pr_url"},
    },
    "sender": {"login": "maintainer"},
}
EVENT = mock.Mock(data=EVENT_DATA)

PIPELINE = {"id": 99, "sha": PIPELINE_SHA, "web_url": "https://gitlab.example/p/99"}
MR = {"iid": 7, "web_url": "https://gitlab.example/mr/7"}

PIPELINES_OK = (200, [PIPELINE])
PROJECT_OK = (200, {"http_url_to_repo": "https://gitlab.example/spack.git"})

GRANT_COMMENT = {"user": {"login": "maintainer"}, "body": "@spackbot grant pipeline"}
DEFERRAL_COMMENT = {
    "user": {"login": "spackbot[bot]"},
    "body": grant_deferral.deferral_message("reasons"),
}


def run_task(
    gitlab_responses,
    permissions=None,
    sync=None,
    point=None,
    fork_point=OLD_FORK_POINT,
    pr=None,
    pr_comments=(),
):
    """
    Run grant_pipeline_task with the given ordered GitLab (status, body) list.

    ``permissions`` maps a GitHub permission URL to the permission level the
    sender has there; any URL not listed returns 404. Defaults to write on the
    base (target) repository.
    """
    if permissions is None:
        permissions = {BASE_PERMISSION_URL: "write"}
    pr = pr or PR

    gh = mock.Mock()
    gh.post = mock.AsyncMock()
    gh.requested = []

    async def getitem(url, *args):
        gh.requested.append(url)
        if url == "pr_url":
            return pr
        if url in permissions:
            return {"permission": permissions[url]}
        if url == f"{BASE_API}/compare/develop...{HEAD_SHA}":
            return {"merge_base_commit": {"sha": fork_point}}
        if url == f"{BASE_API}/compare/{OLD_FORK_POINT}...{PIPELINE_SHA}":
            return {"status": "ahead"}
        if url == f"{BASE_API}/compare/{NEW_FORK_POINT}...{PIPELINE_SHA}":
            return {"status": "behind"}
        raise gidgethub.HTTPException(http.HTTPStatus.NOT_FOUND)

    async def getiter(url, *args):
        assert url == "comments"
        for c in pr_comments:
            yield c

    gh.getitem = getitem
    gh.getiter = getiter

    gitlab = mock.AsyncMock(side_effect=list(gitlab_responses))
    # A shared parent mock records the order of the two git pushes
    pushes = mock.Mock()
    pushes.sync = sync or mock.AsyncMock(return_value=True)
    pushes.point = point or mock.AsyncMock(return_value=True)

    project = mock.Mock(gitlab_project_url=GL)
    with mock.patch.object(workers, "GITLAB_TOKEN", "tok"), mock.patch.object(
        workers, "get_current_job", return_value=mock.Mock(meta={"token": "t"})
    ), mock.patch.object(
        workers.gh_aiohttp, "GitHubAPI", return_value=gh
    ), mock.patch.object(
        workers.helpers, "gitlab_request", gitlab
    ), mock.patch.object(
        workers, "sync_branch_to_gitlab", pushes.sync
    ), mock.patch.object(
        workers, "point_gitlab_branch", pushes.point
    ), mock.patch.dict(
        workers.helpers.PROJECTS, {"spack-packages": project}
    ):
        result = asyncio.run(workers.grant_pipeline_task(EVENT))

    posted = [c.kwargs["data"]["body"] for c in gh.post.call_args_list]
    run_task.gh = gh
    run_task.result = result
    run_task.pushes = pushes
    return posted, gitlab, pushes.sync


def is_deferred(conn):
    return conn.zscore(grant_deferral.SCHEDULE_KEY, DEFERRAL_KEY) is not None


# ---------------------------------------------------------------- happy paths


PINNED_BASE = "pr-base/1234/develop"
MR_EXISTS = (409, {"message": ["Another open merge request already exists"]})


def test_new_grant_pins_base_syncs_and_opens_mr():
    posted, gitlab, sync = run_task([PIPELINES_OK, PROJECT_OK, (201, MR)])
    dest = "https://gitlab.example/spack.git"
    # The base is moved before the source is pushed, so the push-triggered
    # pipeline sees the new base
    assert run_task.pushes.mock_calls == [
        mock.call.point(dest, PINNED_BASE, PIPELINE_SHA),
        mock.call.sync(
            "https://github.com/spack/spack-packages.git",
            dest,
            SYNC_BRANCH,
            HEAD_SHA,
        ),
    ]
    mr_call = gitlab.call_args_list[2]
    assert mr_call.args == ("POST", f"{GL}/merge_requests")
    assert mr_call.kwargs["data"]["source_branch"] == SYNC_BRANCH
    assert mr_call.kwargs["data"]["target_branch"] == PINNED_BASE
    assert gitlab.await_count == 3  # new MR starts its own pipeline
    assert len(posted) == 1 and MR["web_url"] in posted[0]


def test_pinned_base_name_is_per_pr_and_never_nests_under_target():
    assert workers.pinned_base_branch(1234, "develop") == PINNED_BASE
    assert not workers.pinned_base_branch(1234, "develop").startswith("develop/")


def test_fork_point_equal_to_pipeline_commit_is_pinnable():
    posted, _, _ = run_task(
        [PIPELINES_OK, PROJECT_OK, (201, MR)], fork_point=PIPELINE_SHA
    )
    assert MR["web_url"] in posted[-1]


def test_existing_mr_is_retargeted_and_pushed_source_triggers_pipeline():
    posted, gitlab, _ = run_task(
        [PIPELINES_OK, PROJECT_OK, MR_EXISTS, (200, [MR]), (200, MR)]
    )
    put = gitlab.call_args_list[4]
    assert put.args == ("PUT", f"{GL}/merge_requests/7")
    assert put.kwargs["data"]["target_branch"] == PINNED_BASE
    assert gitlab.await_count == 5  # no explicit pipeline: the push started one
    assert MR["web_url"] in posted[-1]


def test_existing_mr_with_unchanged_source_gets_explicit_pipeline():
    posted, gitlab, _ = run_task(
        [PIPELINES_OK, PROJECT_OK, MR_EXISTS, (200, [MR]), (200, MR), (201, {})],
        sync=mock.AsyncMock(return_value=False),
    )
    trigger = gitlab.call_args_list[5]
    assert trigger.args == ("POST", f"{GL}/merge_requests/7/pipelines")
    assert MR["web_url"] in posted[-1]


def test_explicit_pipeline_failure_reported():
    posted, _, _ = run_task(
        [PIPELINES_OK, PROJECT_OK, MR_EXISTS, (200, [MR]), (200, MR), (403, "no")],
        sync=mock.AsyncMock(return_value=False),
    )
    assert "couldn't start its pipeline" in posted[-1]


def test_success_clears_stale_deferral(fake_redis):
    grant_deferral.defer(fake_redis, EVENT_DATA)
    posted, _, _ = run_task([PIPELINES_OK, PROJECT_OK, (201, MR)])
    assert MR["web_url"] in posted[-1]
    assert not is_deferred(fake_redis)
    assert fake_redis.hlen(grant_deferral.DATA_KEY) == 0


# ------------------------------------------------------------- error paths


def test_base_branch_update_error_reported(fake_redis):
    point = mock.AsyncMock(side_effect=FakeRepligitError("pre-receive hook declined"))
    posted, gitlab, sync = run_task([PIPELINES_OK, PROJECT_OK], point=point)
    assert gitlab.await_count == 2  # no MR attempted
    sync.assert_not_awaited()
    assert "GitLab error" in posted[-1] and PINNED_BASE in posted[-1]
    assert "pre-receive hook declined" in posted[-1]
    assert not is_deferred(fake_redis)  # real errors are not deferred


def test_sync_failure_reported():
    sync = mock.AsyncMock(side_effect=FakeRepligitError("non-fast-forward"))
    posted, gitlab, _ = run_task([PIPELINES_OK, PROJECT_OK], sync=sync)
    assert gitlab.await_count == 2
    assert "could not sync" in posted[-1] and "non-fast-forward" in posted[-1]


# ------------------------------------------------- point_gitlab_branch (git)


def run_point(fake_repligit, remote_before, remote_after=None, send_error=None):
    fake_repligit.ls_remote.side_effect = [remote_before, remote_after or {}]
    if send_error:
        fake_repligit.send_pack.side_effect = send_error
    with mock.patch.object(workers, "GITLAB_TOKEN", "tok"):
        return asyncio.run(
            workers.point_gitlab_branch("dest", PINNED_BASE, PIPELINE_SHA)
        )


def test_point_creates_branch_with_empty_pack(fake_repligit):
    assert run_point(fake_repligit, {}) is True
    (dest, ref, old, new, pack), auth = fake_repligit.send_pack.call_args
    assert (dest, ref, old, new) == (
        "dest",
        f"refs/heads/{PINNED_BASE}",
        "0" * 40,
        PIPELINE_SHA,
    )
    # A valid zero-object packfile: header + SHA-1 trailer
    assert pack[:12] == b"PACK\x00\x00\x00\x02\x00\x00\x00\x00" and len(pack) == 32
    assert auth == {"username": "spackbot", "password": "tok"}


def test_point_moves_existing_branch(fake_repligit):
    old = "e" * 40
    assert run_point(fake_repligit, {f"refs/heads/{PINNED_BASE}": old}) is True
    assert fake_repligit.send_pack.call_args.args[2] == old


def test_point_noop_when_already_there(fake_repligit):
    remote = {f"refs/heads/{PINNED_BASE}": PIPELINE_SHA}
    assert run_point(fake_repligit, remote) is False
    fake_repligit.send_pack.assert_not_awaited()


def test_point_race_already_at_sha_carries_on(fake_repligit):
    after = {f"refs/heads/{PINNED_BASE}": PIPELINE_SHA}
    result = run_point(
        fake_repligit, {}, remote_after=after, send_error=FakeRepligitError("stale")
    )
    assert result is False


def test_point_rejection_elsewhere_raises(fake_repligit):
    with pytest.raises(FakeRepligitError):
        run_point(fake_repligit, {}, send_error=FakeRepligitError("protected"))


def test_closed_pr_not_granted(fake_redis):
    grant_deferral.defer(fake_redis, EVENT_DATA)
    closed = copy.deepcopy(PR)
    closed["state"] = "closed"
    posted, gitlab, sync = run_task([], pr=closed)
    assert posted == [] and gitlab.await_count == 0
    sync.assert_not_awaited()
    assert not is_deferred(fake_redis)


# ------------------------------------------------------------- permissions


def test_permission_checked_on_target_repo():
    posted, _, _ = run_task([PIPELINES_OK, PROJECT_OK, (201, MR)])
    assert BASE_PERMISSION_URL in run_task.gh.requested
    assert HEAD_PERMISSION_URL not in run_task.gh.requested
    assert MR["web_url"] in posted[-1]


@pytest.mark.parametrize(
    "permissions",
    [
        {},  # not a collaborator anywhere
        {BASE_PERMISSION_URL: "read"},  # read-only on the target
        {BASE_PERMISSION_URL: "triage"},
        {HEAD_PERMISSION_URL: "admin"},  # owns the fork, nothing on the target
    ],
)
def test_without_target_write_rejected(permissions):
    posted, gitlab, sync = run_task([], permissions=permissions)
    assert gitlab.await_count == 0
    sync.assert_not_awaited()
    assert posted[-1].startswith("Sorry maintainer")


@pytest.mark.parametrize("level", ["write", "admin"])
def test_target_write_or_admin_allowed(level):
    posted, _, _ = run_task(
        [PIPELINES_OK, PROJECT_OK, (201, MR)],
        permissions={BASE_PERMISSION_URL: level},
    )
    assert MR["web_url"] in posted[-1]


# ---------------------------------------------------------------- deferral


def test_pr_newer_than_pinned_base_is_deferred(fake_redis):
    posted, gitlab, sync = run_task(
        [PIPELINES_OK], fork_point=NEW_FORK_POINT, pr_comments=[GRANT_COMMENT]
    )
    assert run_task.result == "deferred"
    assert gitlab.await_count == 1  # only the pipeline lookup: no side effects
    sync.assert_not_awaited()
    assert is_deferred(fake_redis)
    assert len(posted) == 1
    assert grant_deferral.DEFERRAL_MARKER in posted[0]
    assert NEW_FORK_POINT[:7] in posted[0] and PIPELINE_SHA[:7] in posted[0]


def test_no_finished_pipeline_is_deferred(fake_redis):
    posted, gitlab, sync = run_task([(200, [])], pr_comments=[GRANT_COMMENT])
    assert run_task.result == "deferred"
    sync.assert_not_awaited()
    assert is_deferred(fake_redis)
    assert "no finished pipeline" in posted[-1]


def test_deferral_comment_not_repeated_after_existing_deferral(fake_redis):
    posted, _, _ = run_task(
        [PIPELINES_OK],
        fork_point=NEW_FORK_POINT,
        pr_comments=[GRANT_COMMENT, DEFERRAL_COMMENT],
    )
    assert run_task.result == "deferred"
    assert is_deferred(fake_redis)
    assert posted == []


def test_deferral_comment_posted_again_after_new_grant_command():
    posted, _, _ = run_task(
        [PIPELINES_OK],
        fork_point=NEW_FORK_POINT,
        pr_comments=[GRANT_COMMENT, DEFERRAL_COMMENT, GRANT_COMMENT],
    )
    assert len(posted) == 1 and grant_deferral.DEFERRAL_MARKER in posted[0]


def test_comment_quoting_marker_from_user_does_not_count():
    """A user quoting the bot's deferral comment must not suppress the next one."""
    quoted = {"user": {"login": "someone"}, "body": DEFERRAL_COMMENT["body"]}
    posted, _, _ = run_task(
        [PIPELINES_OK],
        fork_point=NEW_FORK_POINT,
        pr_comments=[GRANT_COMMENT, quoted],
    )
    assert len(posted) == 1


# ------------------------------------------------------------ deferral queue


def test_queue_cooldown_and_claim(fake_redis):
    grant_deferral.defer(fake_redis, EVENT_DATA, now=1000)
    cooldown = grant_deferral.COOLDOWN_SECONDS
    assert cooldown == 30 * 60
    assert list(grant_deferral.claim_due(fake_redis, now=1000 + cooldown - 1)) == []
    claimed = list(grant_deferral.claim_due(fake_redis, now=1000 + cooldown))
    assert claimed == [EVENT_DATA]
    # Claiming removes the entry so it is only retried once
    assert list(grant_deferral.claim_due(fake_redis, now=10**10)) == []
    assert fake_redis.hlen(grant_deferral.DATA_KEY) == 0


def test_queue_redefer_keeps_one_entry_and_resets_cooldown(fake_redis):
    grant_deferral.defer(fake_redis, EVENT_DATA, now=1000)
    grant_deferral.defer(fake_redis, EVENT_DATA, now=2000)
    assert fake_redis.zcard(grant_deferral.SCHEDULE_KEY) == 1
    assert (
        fake_redis.zscore(grant_deferral.SCHEDULE_KEY, DEFERRAL_KEY)
        == 2000 + grant_deferral.COOLDOWN_SECONDS
    )


def test_main_process_retries_due_grants(fake_redis):
    import spackbot.__main__ as main

    grant_deferral.defer(fake_redis, EVENT_DATA, now=0)
    grant = mock.AsyncMock()
    with mock.patch.object(main, "worker_redis", fake_redis), mock.patch.object(
        main, "authenticate_installation", mock.AsyncMock(return_value="fresh")
    ) as auth, mock.patch.object(main.handlers, "grant_pipeline", grant):
        asyncio.run(main.retry_deferred_grants())

    auth.assert_awaited_once_with(42)
    grant.assert_awaited_once()
    event = grant.call_args.args[0]
    assert event.data == EVENT_DATA and event.event == "issue_comment"
    assert grant.call_args.kwargs == {"token": "fresh"}
    assert not is_deferred(fake_redis)


def test_main_process_requeues_when_retry_cannot_be_enqueued(fake_redis):
    import spackbot.__main__ as main

    grant_deferral.defer(fake_redis, EVENT_DATA, now=0)
    with mock.patch.object(main, "worker_redis", fake_redis), mock.patch.object(
        main,
        "authenticate_installation",
        mock.AsyncMock(side_effect=RuntimeError("github down")),
    ):
        asyncio.run(main.retry_deferred_grants())

    assert is_deferred(fake_redis)


# --------------------------------------------------------------- PR closed


def test_close_deletes_sync_and_all_pinned_base_branches():
    import spackbot.handlers.gitlab as gl_handlers

    event = mock.Mock(
        data={
            "number": 1234,
            "repository": {"name": "spack-packages"},
            "pull_request": {"head": copy.deepcopy(PR["head"])},
        }
    )
    listing = [
        {"name": "pr-base/1234/develop"},
        {"name": "pr-base/1234/releases/v1.0"},  # target changed during the PR
    ]
    gitlab = mock.AsyncMock(side_effect=[(200, listing)] + [(204, None)] * 4)
    project = mock.Mock(gitlab_project_url=GL)
    with mock.patch.object(
        gl_handlers.helpers, "gitlab_request", gitlab
    ), mock.patch.dict(gl_handlers.helpers.PROJECTS, {"spack-packages": project}):
        asyncio.run(gl_handlers.close_pr_gitlab_branch(event, None))

    search = gitlab.call_args_list[0]
    assert search.kwargs["params"]["search"] == "^pr-base/1234/"
    assert all(c.args[0] == "DELETE" for c in gitlab.call_args_list[1:])
    deleted = {c.args[1] for c in gitlab.call_args_list[1:]}
    base = f"{GL}/repository/branches/"
    assert deleted == {
        base + "pr1234_fix-zlib",
        base + "alice%2Fspack-packages%2Ffix-zlib%2F1234",
        base + "pr-base%2F1234%2Fdevelop",
        base + "pr-base%2F1234%2Freleases%2Fv1.0",
    }
