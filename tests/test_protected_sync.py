import asyncio
import http
import sys
import types
from unittest import mock

import fakeredis
import gidgethub
import pytest

import spackbot.grant_deferral as grant_deferral
import spackbot.workers as workers

GL = "https://gitlab.example/api/v4/projects/57"
DEST = "https://gitlab.example/spack.git"
KEY = "spack/spack-packages@develop"
COOLDOWN = grant_deferral.COOLDOWN_SECONDS
LEASE = grant_deferral.PROTECTED_LEASE_SECONDS

OLD = "1" * 40
NEW = "2" * 40
NEWER = "3" * 40


def push_event(sha=NEW, ref="refs/heads/develop", deleted=False):
    return {
        "ref": ref,
        "after": sha,
        "deleted": deleted,
        "installation": {"id": 42},
        "repository": {
            "name": "spack-packages",
            "full_name": "spack/spack-packages",
            "url": "https://api.github.com/repos/spack/spack-packages",
            "clone_url": "https://github.com/spack/spack-packages.git",
        },
    }


def entry(sha=NEW):
    return grant_deferral.protected_entry(push_event(sha), "develop")


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    conn = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(workers, "redis", conn)
    return conn


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setattr(workers, "GITLAB_TOKEN", "glpat")
    project = mock.Mock(gitlab_project_url=GL)
    monkeypatch.setitem(workers.helpers.PROJECTS, "spack-packages", project)


@pytest.fixture
def gitlab_head(monkeypatch):
    """Set the GitLab head of develop seen by repligit's ls_remote."""
    state = {"refs": {}}

    async def ls_remote(url, username=None, password=None):
        return dict(state["refs"])

    aio = types.ModuleType("repligit.asyncio")
    aio.ls_remote = ls_remote
    monkeypatch.setitem(sys.modules, "repligit", types.ModuleType("repligit"))
    monkeypatch.setitem(sys.modules, "repligit.asyncio", aio)

    def set_head(sha):
        state["refs"] = {"refs/heads/develop": sha} if sha else {}

    return set_head


def score(conn):
    return conn.zscore(grant_deferral.SCHEDULE_KEY, KEY)


def stored_sha(conn):
    raw = conn.hget(grant_deferral.DATA_KEY, KEY)
    return None if raw is None else grant_deferral.json.loads(raw)["sha"]


def run_sync(
    conn,
    data,
    *,
    active=None,
    ancestor=True,
    on_sync=None,
    now=5000,
):
    """
    Run sync_protected_branch_task. ``active`` maps a pipeline status to the
    pipelines GitLab lists for it (none by default).
    """
    active = active or {}

    async def gitlab_request(method, url, params=None, data=None):
        if url == f"{GL}/pipelines":
            return 200, active.get(params["status"], [])
        if url == GL:
            return 200, {"http_url_to_repo": DEST}
        raise AssertionError(f"unexpected GitLab call {method} {url}")

    async def sync(src, dest, branch, sha):
        if on_sync:
            on_sync()
        return True

    if isinstance(ancestor, Exception):
        is_ancestor = mock.AsyncMock(side_effect=ancestor)
    else:
        is_ancestor = mock.AsyncMock(return_value=ancestor)

    sync_mock = mock.AsyncMock(side_effect=sync)
    with mock.patch.object(
        workers.helpers, "gitlab_request", gitlab_request
    ), mock.patch.object(
        workers, "sync_branch_to_gitlab", sync_mock
    ), mock.patch.object(
        workers, "is_ancestor", is_ancestor
    ), mock.patch.object(
        workers, "get_current_job", return_value=mock.Mock(meta={"token": "t"})
    ), mock.patch.object(
        grant_deferral.time, "time", return_value=now
    ):
        result = asyncio.run(workers.sync_protected_branch_task(data))
    return result, sync_mock, is_ancestor


def claim(conn, now):
    return list(grant_deferral.claim_due(conn, now=now))


# ------------------------------------------------------------------- queue


def test_push_overwrites_data_but_not_schedule(fake_redis):
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=100)
    grant_deferral.defer_protected_sync(fake_redis, KEY, now=200)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEWER), now=300)

    assert fake_redis.zcard(grant_deferral.SCHEDULE_KEY) == 1
    assert score(fake_redis) == 200 + COOLDOWN  # the deferral stands
    assert stored_sha(fake_redis) == NEWER  # latest push wins


def test_claim_leases_protected_entry_so_pushes_dont_start_a_second_sync(
    fake_redis,
):
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=100)
    assert claim(fake_redis, 100) == [entry(NEW)]

    # Still in the schedule (leased) with its data kept
    assert score(fake_redis) == 100 + LEASE
    grant_deferral.queue_protected_sync(fake_redis, entry(NEWER), now=110)
    assert claim(fake_redis, 120) == []
    assert stored_sha(fake_redis) == NEWER

    # A crashed worker never finishes: the lease expires and it is retried
    assert claim(fake_redis, 100 + LEASE) == [entry(NEWER)]


def test_finish_drops_entry_when_no_newer_push(fake_redis):
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=100)
    claim(fake_redis, 100)
    assert grant_deferral.finish_protected_sync(fake_redis, KEY, NEW) is False
    assert score(fake_redis) is None and stored_sha(fake_redis) is None


def test_finish_requeues_newer_push_immediately(fake_redis):
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=100)
    claim(fake_redis, 100)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEWER), now=110)
    assert grant_deferral.finish_protected_sync(fake_redis, KEY, NEW, now=120)
    assert score(fake_redis) == 120
    assert claim(fake_redis, 120) == [entry(NEWER)]


def test_pr_grants_and_protected_syncs_share_the_queue(fake_redis):
    pr_event = {
        "installation": {"id": 42},
        "repository": {"name": "spack-packages", "full_name": "spack/spack-packages"},
        "issue": {"number": 1234},
    }
    grant_deferral.defer(fake_redis, pr_event, now=0)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    claimed = claim(fake_redis, COOLDOWN)
    assert pr_event in claimed and entry(NEW) in claimed
    # The PR grant is removed, the protected sync stays leased
    assert fake_redis.zcard(grant_deferral.SCHEDULE_KEY) == 1
    assert fake_redis.hkeys(grant_deferral.DATA_KEY) == [KEY.encode()]


# ------------------------------------------------------------------ worker


def test_running_pipeline_defers_without_touching_gitlab(fake_redis, gitlab_head):
    gitlab_head(OLD)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    claim(fake_redis, 0)
    result, sync, _ = run_sync(
        fake_redis, entry(NEW), active={"running": [{"id": 9, "status": "running"}]}
    )
    assert result == "deferred"
    sync.assert_not_called()
    assert score(fake_redis) == 5000 + COOLDOWN
    assert stored_sha(fake_redis) == NEW


@pytest.mark.parametrize("status", workers.ACTIVE_PIPELINE_STATUSES)
def test_every_pending_or_running_status_defers(fake_redis, gitlab_head, status):
    gitlab_head(OLD)
    result, sync, _ = run_sync(
        fake_redis, entry(NEW), active={status: [{"id": 9, "status": status}]}
    )
    assert result == "deferred"
    sync.assert_not_called()


def test_fast_forward_is_synced_and_finished(fake_redis, gitlab_head):
    gitlab_head(OLD)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    claim(fake_redis, 0)
    result, sync, is_ancestor = run_sync(fake_redis, entry(NEW))

    assert result == "synced"
    is_ancestor.assert_awaited_once()
    assert is_ancestor.call_args.args[1:] == (
        "https://api.github.com/repos/spack/spack-packages",
        OLD,
        NEW,
    )
    sync.assert_awaited_once_with(
        "https://github.com/spack/spack-packages.git", DEST, "develop", NEW
    )
    assert score(fake_redis) is None and stored_sha(fake_redis) is None


def test_new_gitlab_branch_needs_no_ancestry_check(fake_redis, gitlab_head):
    gitlab_head(None)
    result, sync, is_ancestor = run_sync(fake_redis, entry(NEW))
    assert result == "synced"
    is_ancestor.assert_not_called()
    sync.assert_awaited_once()


def test_already_synced_is_a_noop(fake_redis, gitlab_head):
    gitlab_head(NEW)
    result, sync, _ = run_sync(fake_redis, entry(NEW))
    assert result == "up-to-date"
    sync.assert_not_called()


def test_non_fast_forward_is_dropped(fake_redis, gitlab_head):
    gitlab_head(OLD)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    claim(fake_redis, 0)
    result, sync, _ = run_sync(fake_redis, entry(NEW), ancestor=False)
    assert result == "not-fast-forward"
    sync.assert_not_called()
    assert score(fake_redis) is None


def test_gitlab_head_unknown_to_github_is_not_fast_forward(fake_redis, gitlab_head):
    gitlab_head(OLD)
    error = gidgethub.BadRequest(http.HTTPStatus.NOT_FOUND)
    result, sync, _ = run_sync(fake_redis, entry(NEW), ancestor=error)
    assert result == "not-fast-forward"
    sync.assert_not_called()


def test_push_during_sync_requeues_newest_commit(fake_redis, gitlab_head):
    gitlab_head(OLD)
    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    claim(fake_redis, 0)

    def pushed_again():
        grant_deferral.queue_protected_sync(fake_redis, entry(NEWER), now=10)

    result, _, _ = run_sync(fake_redis, entry(NEW), on_sync=pushed_again, now=20)
    assert result == "synced"
    assert score(fake_redis) == 20
    assert claim(fake_redis, 20) == [entry(NEWER)]


def test_crashed_sync_is_retried_after_cooldown(fake_redis):
    job = mock.Mock(meta={"deferral_key": KEY})
    with mock.patch.object(grant_deferral.time, "time", return_value=1000):
        workers.report_protected_sync_failure(
            job, None, RuntimeError, RuntimeError("push rejected"), None
        )
    assert score(fake_redis) == 1000 + COOLDOWN


# ---------------------------------------------------------- push / main loop


def run_push(fake_redis, payload, protected=True):
    import spackbot.handlers.gitlab as gl_handlers

    gh = mock.Mock(getitem=mock.AsyncMock(return_value={"protected": protected}))
    with mock.patch.object(gl_handlers, "redis", fake_redis):
        asyncio.run(
            gl_handlers.queue_protected_branch_sync(mock.Mock(data=payload), gh)
        )
    return gh


def test_push_to_protected_branch_is_queued(fake_redis):
    gh = run_push(fake_redis, push_event(NEW))
    assert gh.getitem.call_args.args[0].endswith("/branches/develop")
    assert stored_sha(fake_redis) == NEW and score(fake_redis) is not None


def test_push_to_unprotected_branch_is_ignored(fake_redis):
    run_push(fake_redis, push_event(NEW), protected=False)
    assert fake_redis.zcard(grant_deferral.SCHEDULE_KEY) == 0


@pytest.mark.parametrize(
    "payload",
    [push_event(ref="refs/tags/v1.0"), push_event(deleted=True)],
    ids=["tag", "deleted"],
)
def test_tags_and_deletions_are_ignored(fake_redis, payload):
    gh = run_push(fake_redis, payload)
    gh.getitem.assert_not_called()
    assert fake_redis.zcard(grant_deferral.SCHEDULE_KEY) == 0


def test_main_process_starts_protected_sync(fake_redis):
    import spackbot.__main__ as main

    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    sync = mock.AsyncMock()
    with mock.patch.object(main, "worker_redis", fake_redis), mock.patch.object(
        main, "authenticate_installation", mock.AsyncMock(return_value="fresh")
    ), mock.patch.object(main.handlers, "sync_protected_branch", sync):
        asyncio.run(main.retry_deferred_grants())

    sync.assert_awaited_once_with(entry(NEW), "fresh")
    assert stored_sha(fake_redis) == NEW  # leased, not removed


def test_main_process_defers_protected_sync_it_cannot_start(fake_redis):
    import spackbot.__main__ as main

    grant_deferral.queue_protected_sync(fake_redis, entry(NEW), now=0)
    with mock.patch.object(main, "worker_redis", fake_redis), mock.patch.object(
        main,
        "authenticate_installation",
        mock.AsyncMock(side_effect=RuntimeError("github down")),
    ), mock.patch.object(grant_deferral.time, "time", return_value=50):
        asyncio.run(main.retry_deferred_grants())

    assert score(fake_redis) == 50 + COOLDOWN
