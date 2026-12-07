# Copyright 2013-2021 Lawrence Livermore National Security, LLC and other
# Spack Project Developers. See the top-level COPYRIGHT file for details.
#
# SPDX-License-Identifier: (Apache-2.0 OR MIT)

import hashlib
import os
import struct
import urllib.parse

import aiohttp
import boto3
from datetime import datetime
import gidgethub
from gidgethub import aiohttp as gh_aiohttp
import re

from sh.contrib import git
import sh

from redis import Redis
from rq import get_current_job, Queue

import spackbot.comments as comments
import spackbot.grant_deferral as grant_deferral
import spackbot.helpers as helpers
from .auth import REQUESTER

logger = helpers.get_logger(__name__)

REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", "6379"))
TASK_QUEUE_SHORT = os.environ.get("TASK_QUEUE_SHORT", "tasks")
TASK_QUEUE_LONG = os.environ.get("TASK_QUEUE_LONG", "tasks_long")
QUERY_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"

# If we don't provide a timeout, the default in RQ is 180 seconds
WORKER_JOB_TIMEOUT = int(os.environ.get("WORKER_JOB_TIMEOUT", "21600"))

# We can only make the pipeline request with a GITLAB TOKEN
GITLAB_TOKEN = os.environ.get("GITLAB_TOKEN")

# Username paired with GITLAB_TOKEN for git smart-HTTP pushes to GitLab
GITLAB_SYNC_USER = os.environ.get("GITLAB_SYNC_USER", "spackbot")

# GitLab branches that "grant pipeline" pins as MR bases:
# pr-base/<pr number>/<target branch>
PINNED_BASE_PREFIX = "pr-base/"

redis = Redis(host=REDIS_HOST, port=REDIS_PORT)

allow_edits_url = (
    "https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/working-with-forks/"
    "allowing-changes-to-a-pull-request-branch-created-from-a-fork"
    "#enabling-repository-maintainer-permissions-on-existing-pull-requests"
)


def get_queue(name):
    return Queue(name=name, connection=redis)


def is_up_to_date(output):
    """
    A commit can fail if there are no changes!
    """
    return "nothing to commit" in output


async def check_gitlab_has_latest(
    gitlab_project_url, branch_name, pr_head_sha, gh, comments_url
):
    """
    Given the name of the branch supposedly pushed to gitlab, check if it
    is the latest revision found on github.  If gitlab doesn't have the
    latest, the pipeline cannot be run, so post a comment on the PR to
    explain why, if that is the case.

    Arguments:
        branch_name (str): Name of branch to query on GitLab for latest commit
        pr_head_sha (str): SHA of PR head from GitHub
        gh: GitHubAPI object for posting comments on the PR
        comments_url (str): URL to post any error message to

    Returns: True if gitlab has the latest revsion, False otherwise.
    """
    # Get the commit for the PR branch from GitLab to see what's been pushed there
    headers = {"PRIVATE-TOKEN": GITLAB_TOKEN}
    commit_url = f"{gitlab_project_url}/repository/commits/{branch_name}"
    gitlab_commit = await helpers.get(commit_url, headers)

    error_msg = comments.cannot_run_pipeline_comment

    if not gitlab_commit or "parent_ids" not in gitlab_commit:
        details = f"Unexpected response from gitlab: {gitlab_commit}"
        logger.debug(f"Problem with {branch_name}: {details}")
        msg = comments.format_generic_details_msg(error_msg, details)
        await gh.post(comments_url, {}, data={"body": msg})
        return False

    parent_ids = gitlab_commit["parent_ids"]

    if pr_head_sha not in parent_ids:
        pids = [pid[:7] for pid in parent_ids]
        details = f"pr head: {pr_head_sha[:7]}, gitlab commit parents: {pids}"
        logger.debug(f"Problem with {branch_name}: {details}")
        msg = comments.format_generic_details_msg(error_msg, details)
        await gh.post(comments_url, {}, data={"body": msg})
        return False

    return True


def post_failure_message(job, msg):
    """
    Get the api token from the job metadata, use it to post a comment on
    the PR containing the excepttion encountered and stack trace.

    """
    token = None
    if "token" in job.meta:
        token = job.meta["token"]

    url = job.meta["post_comments_url"]
    data = {"body": msg}

    helpers.synchronous_http_request(url, data=data, token=token)
    logger.error(msg)


def report_style_failure(job, connection, type, value, traceback):
    user_msg = comments.format_error_message(
        "I encountered an error attempting to format style.", type, value, traceback
    )
    post_failure_message(job, user_msg)


def report_pipeline_failure(job, connection, type, value, traceback):
    user_msg = comments.format_error_message(
        "I encountered an error attempting to run the pipeline.",
        type,
        value,
        traceback,
    )
    post_failure_message(job, user_msg)


async def run_pipeline_task(event):
    """
    Send an api request to gitlab telling it to run a pipeline on the
    PR branch for the associated PR.  If the job metadata includes the
    "rebuild_everything" key set to True, then this method will take the
    extra couple steps to trigger a pipeline that will rebuild all specs
    from source.  This involves clearing the dedicated mirror for the
    associated PR, and setting the "SPACK_PRUNE_UNTOUCHED" env var to
    False (so that pipeline generation doesn't trim jobs for specs it
    thinks aren't touched by the PR).
    """
    job = get_current_job()
    token = job.meta["token"]
    rebuild_everything = job.meta.get("rebuild_everything")
    event_project = event.data["repository"]["name"]

    async with aiohttp.ClientSession() as session:
        gh = gh_aiohttp.GitHubAPI(session, REQUESTER, oauth_token=token)

        comments_url = event.data["issue"]["comments_url"]

        # Early exit if not authenticated
        if not GITLAB_TOKEN:
            msg = "I'm not able to run the pipeline now because I don't have authentication."
            await gh.post(comments_url, {}, data={"body": msg})
            return

        # Get the pull request number
        pr_url = event.data["issue"]["pull_request"]["url"]
        *_, number = pr_url.split("/")

        # We need the pull request branch
        pr = await gh.getitem(pr_url)

        # Get the sender of the PR - do they have write?
        sender = event.data["sender"]["login"]
        repository = event.data["repository"]
        collaborators_url = repository["collaborators_url"]
        author = pr["user"]["login"]

        # If it's the PR author, we allow it
        if author == sender:
            logger.info(
                f"Author {author} of PR #{number} is requesting a pipeline run."
            )

        # If they don't have write, we don't allow the command
        elif not await helpers.found(
            gh.getitem(collaborators_url, {"collaborator": sender})
        ):
            logger.info(f"Not found: {sender}")
            msg = f"Sorry {sender}, I cannot do that for you. Only users with write can make this request!"
            await gh.post(comments_url, {}, data={"body": msg})
            return

        # We need the branch name plus number to assemble the GitLab CI api requests
        branch = pr["head"]["ref"]
        pr_mirror_key = f"pr{number}_{branch}"
        branch = urllib.parse.quote_plus(pr_mirror_key)

        # If gitlab doesn't have the latest PR head sha from GitHub, we can't run the
        # pipeline.
        head_sha = pr["head"]["sha"]
        if not await check_gitlab_has_latest(
            helpers.PROJECTS[event_project].gitlab_project_url,
            branch,
            head_sha,
            gh,
            comments_url,
        ):
            return

        url = f"{helpers.PROJECTS[event_project].gitlab_project_url}/pipeline?ref={branch}"

        if rebuild_everything:
            # Rebuild everything is accomplished by telling spack pipeline generation
            # not to do any of the normal pruning (DAG pruning, untouched spec pruning).
            # But we also wipe out the contents of the PR-specific mirror.  See docs on
            # use of variables:
            #
            #    https://docs.gitlab.com/ee/api/index.html#array-of-hashes
            #
            # Also see issue contradicting the docs:
            #
            #    https://gitlab.com/gitlab-org/gitlab/-/issues/23394
            #
            url = (
                f"{url}&variables[][key]=SPACK_PRUNE_UNTOUCHED&variables[][value]=False"
            )
            url = f"{url}&variables[][key]=SPACK_PRUNE_UP_TO_DATE&variables[][value]=False"
            mirror_template = urllib.parse.quote_plus("single-src-pr-mirrors.yaml.in")
            url = f"{url}&variables[][key]=PIPELINE_MIRROR_TEMPLATE&variables[][value]={mirror_template}"

            logger.info(
                f"Deleting {helpers.pr_mirror_base_url}/{pr_mirror_key} for rebuild request by {sender}"
            )

            pr_url = helpers.s3_parse_url(
                f"{helpers.pr_mirror_base_url}/{pr_mirror_key}"
            )
            # Wipe out PR binary mirror contents
            s3 = boto3.resource("s3")
            bucket = s3.Bucket(pr_url.get("bucket"))
            bucket.objects.filter(Prefix=pr_url.get("prefix")).delete()

        # Use helpers.post because it creates a new session (and here we are
        # communicating with gitlab rather than github).
        headers = {"PRIVATE-TOKEN": GITLAB_TOKEN}
        logger.info(f"{sender} triggering pipeline, url = {url}")
        result = await helpers.post(url, headers)

        detailed_status = result.get("detailed_status", {})
        if "details_path" in detailed_status:
            url = urllib.parse.urljoin(
                helpers.PROJECTS[event_project].gitlab_url,
                detailed_status["details_path"],
            )
            logger.info(f"Triggering pipeline on {branch}: {url}")
            msg = f"I've started that [pipeline]({url}) for you!"
            await gh.post(comments_url, {}, data={"body": msg})
        else:
            logger.info(f"Problem triggering pipeline on {branch}")
            logger.info(result)
            msg = "I had a problem triggering the pipeline."
            await gh.post(comments_url, {}, data={"body": msg})


def report_grant_pipeline_failure(job, connection, type, value, traceback):
    user_msg = comments.format_error_message(
        "I encountered an error attempting to grant the pipeline.",
        type,
        value,
        traceback,
    )
    post_failure_message(job, user_msg)


def _gitlab_error_msg(msg, status, body):
    return comments.format_generic_details_msg(
        msg, f"GitLab responded with status {status}: {body}"
    )


def pinned_base_branch(pr_number, target):
    """
    GitLab branch a PR's merge request targets, pinned to a target-branch
    commit with a finished pipeline.

    It can't be ``<target>/...``: git won't allow ``develop/1234`` next to an
    existing ``develop`` branch.
    """
    return f"{PINNED_BASE_PREFIX}{pr_number}/{target}"


def _empty_packfile():
    """A valid git packfile with no objects (for ref-only updates)."""
    header = b"PACK" + struct.pack(">II", 2, 0)
    return header + hashlib.sha1(header).digest()


async def point_gitlab_branch(dest_url, branch, sha):
    """
    Create or move ``refs/heads/<branch>`` on GitLab to ``sha``, a commit
    GitLab already has. This is a ref-only push, so no objects are sent.

    If the update is rejected but the branch already points at ``sha`` (a
    concurrent grant got there first), that counts as success.

    Returns True if the ref was changed, False if it was already at ``sha``.
    """
    from repligit.asyncio import ls_remote, send_pack
    from repligit.exceptions import RepligitError

    auth = {"username": GITLAB_SYNC_USER, "password": GITLAB_TOKEN}
    ref = f"refs/heads/{branch}"

    gl_refs = await ls_remote(dest_url, **auth)
    from_sha = gl_refs.get(ref, "0" * 40)
    if from_sha == sha:
        return False

    try:
        await send_pack(dest_url, ref, from_sha, sha, _empty_packfile(), **auth)
    except RepligitError:
        if (await ls_remote(dest_url, **auth)).get(ref) == sha:
            return False
        raise
    return True


async def has_write_access(gh, repo_api_url, user):
    """
    Return True if ``user`` has write (or maintain/admin) permission on the
    repository at ``repo_api_url`` (e.g. https://api.github.com/repos/spack/spack).

    The plain collaborators check also matches read-only org members, so ask
    for the user's effective permission level instead.
    """
    result = await helpers.found(
        gh.getitem(f"{repo_api_url}/collaborators/{user}/permission")
    )
    if not isinstance(result, dict):
        return False
    # "maintain" is reported as permission "write"; role_name carries the detail
    return result.get("permission") in ("admin", "write")


async def pr_fork_point(gh, repo_api_url, target, head_sha):
    """The commit of ``target`` that the PR head is based on (their merge base)."""
    cmp = await gh.getitem(
        f"{repo_api_url}/compare/{target}...{head_sha}", {"per_page": 1}
    )
    return cmp["merge_base_commit"]["sha"]


async def is_ancestor(gh, repo_api_url, ancestor_sha, sha):
    """True if ``ancestor_sha`` is ``sha`` or one of its ancestors."""
    if ancestor_sha == sha:
        return True
    cmp = await gh.getitem(
        f"{repo_api_url}/compare/{ancestor_sha}...{sha}", {"per_page": 1}
    )
    return cmp["status"] in ("ahead", "identical")


async def sync_branch_to_gitlab(src_url, dest_url, branch, sha):
    """
    Push ``sha`` from ``src_url`` to ``refs/heads/<branch>`` on ``dest_url``
    using repligit (pure git smart-HTTP, no local clone).

    Returns True if a push was performed, False if GitLab was already up to date.
    """
    # Lazy import: repligit requires python >= 3.10 and is only installed in
    # the worker image, while the web server imports this module to enqueue.
    from repligit.asyncio import fetch_pack, ls_remote, send_pack

    auth = {"username": GITLAB_SYNC_USER, "password": GITLAB_TOKEN}
    ref = f"refs/heads/{branch}"

    gl_refs = await ls_remote(dest_url, **auth)
    from_sha = gl_refs.get(ref, "0" * 40)
    if from_sha == sha:
        return False

    packfile = await fetch_pack(src_url, sha, set(gl_refs.values()))
    if packfile is None:
        raise RuntimeError(f"Unrecognized response fetching {sha} from {src_url}")

    await send_pack(dest_url, ref, from_sha, sha, packfile, **auth)
    return True


async def grant_pipeline_task(event):
    """
    Grant a GitLab pipeline for a GitHub PR:

    1. Find the latest finished pipeline on the PR's target branch. If the PR
       forked from the target branch after that pipeline's commit (or there is
       no finished pipeline), there is nothing pinnable to target yet: report
       the deferral to the main process via ``grant_deferral.defer``, comment
       once per grant command, and return "deferred".
    2. Create or move this PR's pinned base branch
       ``pr-base/<pr number>/<target branch>`` to the pipeline's commit.
    3. Sync the PR head (without a merge commit) to the GitLab branch
       ``<head repo full name>/<head branch>/<pr number>``.
    4. Open (or retarget) a GitLab merge request from the synced branch into
       the pinned base branch, starting a pipeline if nothing else did.
    """
    from repligit.exceptions import RepligitError

    job = get_current_job()
    token = job.meta["token"]
    event_project = event.data["repository"]["name"]
    project = helpers.PROJECTS[event_project]
    gl_api = project.gitlab_project_url

    async with aiohttp.ClientSession() as session:
        gh = gh_aiohttp.GitHubAPI(session, REQUESTER, oauth_token=token)
        comments_url = event.data["issue"]["comments_url"]

        async def reply(msg):
            await gh.post(comments_url, {}, data={"body": msg})

        if not GITLAB_TOKEN:
            await reply(
                "I'm not able to grant a pipeline now because I don't have authentication."
            )
            return

        pr_url = event.data["issue"]["pull_request"]["url"]
        pr = await gh.getitem(pr_url)

        # Only users with write access to the PR's *target* (base) repository may
        # grant pipelines. Never consult the head (source) repo: a fork author
        # always has write access to their own fork.
        sender = event.data["sender"]["login"]
        base_repo_url = pr["base"]["repo"]["url"]
        if not await has_write_access(gh, base_repo_url, sender):
            logger.info(
                f"grant pipeline denied for {sender} on {pr['base']['repo']['full_name']}"
            )
            await reply(
                f"Sorry {sender}, I cannot do that for you. Only users with write can make this request!"
            )
            return

        deferral_key = grant_deferral.key_for_event(event.data)
        if pr["state"] != "open":
            logger.info(f"PR {deferral_key} is {pr['state']}, not granting")
            grant_deferral.clear(redis, deferral_key)
            return

        number = pr["number"]
        head_sha = pr["head"]["sha"]
        target = pr["base"]["ref"]
        head_repo = pr["head"]["repo"]
        # The head repo is None if the fork was deleted
        head_repo_name = head_repo["full_name"] if head_repo else "unknown"
        sync_branch = f"{head_repo_name}/{pr['head']['ref']}/{number}"

        async def defer(reason):
            """Report the deferral to the main process and tell the PR (once)."""
            grant_deferral.defer(redis, event.data)
            if not await grant_deferral.deferral_commented_since_last_grant(
                gh, comments_url
            ):
                await reply(grant_deferral.deferral_message(reason))
            return "deferred"

        # Select the base from the latest finished target pipeline. This happens
        # before any side effects so a deferred grant doesn't touch GitLab.
        status, pipelines = await helpers.gitlab_request(
            "GET",
            f"{gl_api}/pipelines",
            params={
                "ref": target,
                "scope": "finished",
                "order_by": "id",
                "sort": "desc",
                "per_page": 1,
            },
        )
        if status != 200:
            await reply(
                _gitlab_error_msg(
                    "I couldn't grant the pipeline due to a GitLab error.",
                    status,
                    pipelines,
                )
            )
            return
        if not pipelines:
            return await defer(
                f"there is no finished pipeline on `{target}` in GitLab to use as a base."
            )

        base_pipeline = pipelines[0]
        base_sha = base_pipeline["sha"]

        # The PR can only target the pinned base if it forked from `target` at or
        # before the pipeline's commit. Otherwise the merge would pull in target
        # commits that no finished pipeline has covered yet.
        fork_point = await pr_fork_point(gh, base_repo_url, target, head_sha)
        if not await is_ancestor(gh, base_repo_url, fork_point, base_sha):
            return await defer(
                f"it is based on `{target}` at {fork_point[:7]}, which is newer than "
                f"the latest finished `{target}` pipeline in GitLab "
                f"([{base_pipeline['id']}]({base_pipeline.get('web_url', '')}) at {base_sha[:7]})."
            )

        status, gl_project = await helpers.gitlab_request("GET", gl_api)
        if status != 200:
            await reply(
                _gitlab_error_msg(
                    "I couldn't grant the pipeline due to a GitLab error.",
                    status,
                    gl_project,
                )
            )
            return
        dest_url = gl_project["http_url_to_repo"]

        # Point this PR's pinned base branch at the pipeline commit. The name is
        # stable per PR, so a later grant just moves it forward. This happens
        # before the source push so the resulting MR pipeline uses the new base.
        base_branch = pinned_base_branch(number, target)
        try:
            base_moved = await point_gitlab_branch(dest_url, base_branch, base_sha)
        except (RepligitError, aiohttp.ClientError) as e:
            logger.exception(f"Failed to point {base_branch} at {base_sha}")
            await reply(
                comments.format_generic_details_msg(
                    f"I couldn't grant the pipeline: updating base branch `{base_branch}` failed due to a GitLab error.",
                    f"{type(e).__name__}: {e}",
                )
            )
            return
        logger.info(
            f"{'Moved' if base_moved else 'Already at'}: {base_branch} @ {base_sha}"
        )

        # Sync the PR head. Fetch from the base repo: GitHub keeps
        # refs/pull/<N>/head there, so the head commit is available even when
        # the fork is gone.
        src_url = pr["base"]["repo"]["clone_url"]
        try:
            pushed = await sync_branch_to_gitlab(
                src_url, dest_url, sync_branch, head_sha
            )
        except (RepligitError, aiohttp.ClientError) as e:
            logger.exception(f"Failed to sync {sync_branch} to GitLab")
            await reply(
                comments.format_generic_details_msg(
                    "I couldn't grant the pipeline because I could not sync the branch to GitLab.",
                    f"{type(e).__name__}: {e}",
                )
            )
            return
        logger.info(
            f"{'Pushed' if pushed else 'Already up to date'}: {sync_branch} @ {head_sha}"
        )

        # Open a merge request against the pinned base branch
        description = (
            f"Pipeline granted for {pr['html_url']} by @{sender} on GitHub.\n\n"
            f"Base: `{target}` at pipeline {base_pipeline.get('web_url', base_pipeline['id'])}"
        )
        status, mr = await helpers.gitlab_request(
            "POST",
            f"{gl_api}/merge_requests",
            data={
                "source_branch": sync_branch,
                "target_branch": base_branch,
                "title": f"GitHub PR #{number}: {pr['title']}",
                "description": description,
                "remove_source_branch": False,
            },
        )
        mr_existed = status == 409
        if mr_existed:
            # An open MR already exists for this source branch. Retarget it in
            # case the PR's target branch changed since the last grant.
            status, mrs = await helpers.gitlab_request(
                "GET",
                f"{gl_api}/merge_requests",
                params={"source_branch": sync_branch, "state": "opened"},
            )
            if status == 200 and mrs:
                status, mr = await helpers.gitlab_request(
                    "PUT",
                    f"{gl_api}/merge_requests/{mrs[0]['iid']}",
                    data={"target_branch": base_branch, "description": description},
                )
            else:
                mr = mrs

        if status not in (200, 201):
            await reply(
                _gitlab_error_msg(
                    "I couldn't grant the pipeline: opening the GitLab merge request failed.",
                    status,
                    mr,
                )
            )
            return

        # A new MR or a source push starts a pipeline on its own. For an existing
        # MR with an unchanged source (e.g. only the base moved), start one
        # explicitly so the grant always results in a run.
        if mr_existed and not pushed:
            status, body = await helpers.gitlab_request(
                "POST", f"{gl_api}/merge_requests/{mr['iid']}/pipelines"
            )
            if status != 201:
                await reply(
                    _gitlab_error_msg(
                        "I updated the merge request but couldn't start its pipeline.",
                        status,
                        body,
                    )
                )
                return

        # A user-issued grant may succeed while an older deferral is still queued
        grant_deferral.clear(redis, deferral_key)
        logger.info(f"Granted pipeline for PR #{number}: {mr['web_url']}")
        await reply(
            f"I've granted a pipeline for this PR in [this merge request]({mr['web_url']}), "
            f"based on `{target}` at pipeline [{base_pipeline['id']}]({base_pipeline.get('web_url', '')})."
        )


# Pipeline statuses that mean a pipeline is still pending or running
ACTIVE_PIPELINE_STATUSES = (
    "created",
    "waiting_for_resource",
    "preparing",
    "pending",
    "running",
)

# Protected-branch syncs only move a ref and push new commits
PROTECTED_SYNC_JOB_TIMEOUT = int(os.environ.get("PROTECTED_SYNC_JOB_TIMEOUT", 600))


class GitLabError(Exception):
    def __init__(self, what, status, body):
        super().__init__(f"{what}: GitLab responded with status {status}: {body}")


async def active_gitlab_pipeline(gl_api, ref):
    """The newest pending or running pipeline on ``ref``, or None."""
    for status in ACTIVE_PIPELINE_STATUSES:
        code, pipelines = await helpers.gitlab_request(
            "GET",
            f"{gl_api}/pipelines",
            params={"ref": ref, "status": status, "per_page": 1},
        )
        if code != 200:
            raise GitLabError(f"listing {status} pipelines on {ref}", code, pipelines)
        if pipelines:
            return pipelines[0]
    return None


def report_protected_sync_failure(job, connection, type, value, traceback):
    """Retry a crashed protected-branch sync after the cooldown."""
    key = job.meta.get("deferral_key")
    logger.error(f"Protected branch sync {key} failed: {type.__name__}: {value}")
    if key:
        grant_deferral.defer_protected_sync(redis, key)


async def sync_protected_branch_task(data):
    """
    Sync a pushed commit of a protected GitHub branch to the same GitLab branch.

    ``data`` is a queued entry from ``grant_deferral.protected_entry``; these
    tasks are only enqueued by the main process from the deferral queue, which
    runs at most one per branch at a time. The sync:

    - is deferred (``grant_deferral.defer_protected_sync``) while GitLab has a
      pending or running pipeline on the branch;
    - is fast-forward only: the GitLab branch head must be an ancestor of the
      commit, otherwise it is dropped with an error;
    - never opens a merge request.

    The entry is finished with ``grant_deferral.finish_protected_sync``, which
    requeues it right away if a newer push arrived meanwhile.
    """
    repo = data["repository"]
    branch = data["branch"]
    sha = data["sha"]
    key = grant_deferral.entry_key_for(data)
    gl_api = helpers.PROJECTS[repo["name"]].gitlab_project_url

    def finish(result):
        if grant_deferral.finish_protected_sync(redis, key, sha):
            logger.info(f"{key} was pushed again during the sync, requeued")
        return result

    if not GITLAB_TOKEN:
        logger.error(f"Can't sync {key}: GITLAB_TOKEN is not set")
        return finish("no-token")

    active = await active_gitlab_pipeline(gl_api, branch)
    if active:
        logger.info(
            f"Deferring sync of {key} @ {sha}: pipeline {active['id']} is {active['status']}"
        )
        grant_deferral.defer_protected_sync(redis, key)
        return "deferred"

    status, gl_project = await helpers.gitlab_request("GET", gl_api)
    if status != 200:
        raise GitLabError("reading the project", status, gl_project)
    dest_url = gl_project["http_url_to_repo"]

    from repligit.asyncio import ls_remote

    gl_head = (
        await ls_remote(dest_url, username=GITLAB_SYNC_USER, password=GITLAB_TOKEN)
    ).get(f"refs/heads/{branch}")
    if gl_head == sha:
        logger.info(f"{key} is already at {sha} on GitLab")
        return finish("up-to-date")

    if gl_head:
        token = get_current_job().meta["token"]
        async with aiohttp.ClientSession() as session:
            gh = gh_aiohttp.GitHubAPI(session, REQUESTER, oauth_token=token)
            try:
                fast_forward = await is_ancestor(gh, repo["url"], gl_head, sha)
            except gidgethub.HTTPException as e:
                # e.g. the GitLab head is a commit GitHub doesn't have
                logger.warning(f"Comparing {gl_head}...{sha} failed: {e}")
                fast_forward = False
        if not fast_forward:
            logger.error(
                f"Not syncing {key}: GitLab head {gl_head} is not an ancestor of {sha} "
                "(protected branches only fast-forward)"
            )
            return finish("not-fast-forward")

    await sync_branch_to_gitlab(repo["clone_url"], dest_url, branch, sha)
    logger.info(f"Synced {key}: {gl_head or '(new)'} -> {sha}")
    return finish("synced")


async def fix_style_task(event):
    """
    We first retrieve metadata about the pull request. If the request comes
    from anyone with write access to the repository, we commit, and we commit
    under the identity of the original person that opened the PR.
    """
    job = get_current_job()
    token = job.meta["token"]

    async with aiohttp.ClientSession() as session:
        gh = gh_aiohttp.GitHubAPI(session, REQUESTER, oauth_token=token)

        pr_url = event.data["issue"]["pull_request"]["url"]

        pr = await gh.getitem(pr_url)

        logger.debug("GitHub PR")
        logger.debug(pr)

        # Get the sender of the PR - do they have write?
        sender = event.data["sender"]["login"]
        repository = event.data["repository"]
        collaborators_url = repository["collaborators_url"]
        author = pr["user"]["login"]

        logger.debug(
            f"sender = {sender}, repo = {repository}, collabs_url = {collaborators_url}"
        )

        # If they didn't create the PR and don't have write, we don't allow the command
        if sender != author and not await helpers.found(
            gh.getitem(collaborators_url, {"collaborator": sender})
        ):
            msg = f"Sorry {sender}, I cannot do that for you. Only {author} and users with write can make this request!"
            await gh.post(event.data["issue"]["comments_url"], {}, data={"body": msg})
            return

        # Tell the user the style fix is going to take a minute or two
        message = "Let me see if I can fix that for you!"
        await gh.post(event.data["issue"]["comments_url"], {}, data={"body": message})

        # Get the username of the original committer
        user = pr["user"]["login"]

        # We need the user id if the user is before July 18, 2017.  See note about why
        # here:
        #
        #     https://docs.github.com/en/account-and-profile/setting-up-and-managing-your-personal-account-on-github/managing-email-preferences/setting-your-commit-email-address
        #
        email = await helpers.get_user_email(gh, user)

        # We need to use the git url with ssh
        remote_branch = pr["head"]["ref"]
        local_branch = "spackbot-style-check-working-branch"
        repo_name = pr["head"]["repo"]["name"]
        ssh_url = pr["head"]["repo"]["ssh_url"]
        fork_url = pr["head"]["repo"]["ssh_url"]

        logger.info(
            f"fix_style_task, user = {user}, email = {email}, fork = {fork_url}, branch = {remote_branch}\n"
        )

        # Style tool is run from the root dir expressed as {0}
        upstream_url = helpers.PROJECTS[repo_name].upstream_url
        if repo_name == "spack":
            style_tool = (
                "bin/spack",
                ["--color", "never", "style", "--fix", "--root", "{0}"],
            )
        elif repo_name == "spack-packages":
            # Packages calls black directly per changed file
            style_tool = (".ci/style_check.sh", ["--fix"])

        # At this point, we can clone the repository and make the change
        with helpers.temp_dir() as cwd:
            # Clone a fresh spack develop to use for spack style
            git.clone(upstream_url, "develop")

            if os.path.exists(f"{cwd}/develop/{style_tool[0]}"):
                fix_style_command = sh.Command(f"{cwd}/develop/{style_tool[0]}")
            else:
                fix_style_command = sh.Command(f"{style_tool[0]}")

            # clone the develop repository to another folder for our PR
            git.clone("develop", "fork")

            os.chdir("fork")
            if repo_name == "spack-packages":
                # We need to clone spack in order to use the style script
                spack_upstream_url = helpers.PROJECTS["spack"].upstream_url
                git.clone("--depth", "1", spack_upstream_url, "spack-core")

            git.config("user.name", user)
            git.config("user.email", email)

            # This will authenticate the push with the added ssh credentials
            git.remote("add", "upstream", ssh_url)
            git.remote("set-url", "origin", fork_url)

            # we're on upstream/develop. Fetch just the PR branch
            helpers.run_command(
                git, ["fetch", "origin", f"{remote_branch}:{local_branch}"]
            )

            # check out the PR branch
            helpers.run_command(git, ["checkout", local_branch])

            # Run the style check and save the message for the user
            check_dir = os.getcwd()
            res, err = helpers.run_command(
                fix_style_command, [arg.format(check_dir) for arg in style_tool[1]]
            )
            logger.debug("style [output]")
            logger.debug(res)
            logger.debug("style [error]")
            logger.debug(err)

            message = comments.get_style_message(res)

            # Commit (allow for no changes)
            res, err = helpers.run_command(
                git,
                [
                    "commit",
                    "-a",
                    "-m",
                    f"[{helpers.botname}] updating style on behalf of {user}",
                ],
            )

            # Continue differently if the branch is up to date or not
            if is_up_to_date(res):
                logger.info("Unable to make any further changes")
                message += "\nI wasn't able to make any further changes, but please see the message above for remaining issues you can fix locally!"
                await gh.post(
                    event.data["issue"]["comments_url"], {}, data={"body": message}
                )
                return

            message += "\n\nI've updated the branch with style fixes."

            # Finally, try to push, update the message if permission not allowed
            try:
                helpers.run_command(
                    git, ["push", "origin", f"{local_branch}:{remote_branch}"]
                )
            except Exception:
                logger.error("Unable to push to branch")
                message += (
                    f"\n\nBut it looks like I'm not able to push to your branch. 😭️"
                    f" Did you check [Allow edits from maintainers]({allow_edits_url})"
                    f" when you opened the PR?"
                )

            await gh.post(
                event.data["issue"]["comments_url"], {}, data={"body": message}
            )


async def copy_pr_mirror(pr_mirror_url, shared_pr_mirror_url):
    """Copy between the S3 per-pr mirror and the shared pr mirror.

    Parameters:
        pr_mirror_url        (string): URL to S3 mirror for a PR
        shared_pr_mirror_url (string): URL to S3 mirror for shared PR binaries
    """
    pr_url = helpers.s3_parse_url(pr_mirror_url)
    shared_pr_url = helpers.s3_parse_url(shared_pr_mirror_url)

    s3 = boto3.resource("s3")
    pr_bucket_name = pr_url.get("bucket")
    pr_bucket = s3.Bucket(pr_bucket_name)
    pr_mirror_prefix = pr_url.get("prefix")

    shared_pr_bucket = s3.Bucket(shared_pr_url.get("bucket"))
    shared_pr_mirror_prefix = shared_pr_url.get("prefix")

    # Files extensions to copy
    extensions = (".spack", ".spec.json", ".spec.yaml", ".spec.json.sig")

    for obj in pr_bucket.objects.filter(Prefix=pr_mirror_prefix):
        if obj.key.endswith(extensions):
            # Create a new opject replacing the first instance of the pr_mirror_prefix
            # with the shared_pr_mirror_prefix.
            new_obj = shared_pr_bucket.Object(
                obj.key.replace(pr_mirror_prefix, shared_pr_mirror_prefix, 1)
            )
            # Copy the PR mirror object to the new object in the shared PR mirror
            new_obj.copy(
                {
                    "Bucket": pr_bucket_name,
                    "Key": obj.key,
                }
            )


async def delete_pr_mirror(pr_mirror_url):
    """Delete a mirror from S3. This routine was written for PR mirrors
    but is general enough to be used to delete any S3 mirror.

        Parameters:
            pr_mirror_url (string): URL to S3 mirror
    """
    pr_url = helpers.s3_parse_url(pr_mirror_url)

    s3 = boto3.resource("s3")
    pr_bucket = s3.Bucket(pr_url.get("bucket"))
    pr_mirror_prefix = pr_url.get("prefix")
    pr_bucket.objects.filter(Prefix=pr_mirror_prefix).delete()


def list_ci_stacks(spack_root):
    """Loop through the CI stacks in the spack repo.

    Parameters:
        spack_root (path): Root of a spack clone
    """
    pipeline_root = f"{spack_root}/share/spack/gitlab/cloud_pipelines/stacks/"
    for stack in os.listdir(pipeline_root):
        if os.path.isfile(f"{pipeline_root}/{stack}/spack.yaml"):
            yield stack


def hash_from_key(key):
    """This works because we guarentee the hash is in the key string.
    If this assumption is ever broken, this code will break.

        Parameters:
            key (string): File/Object name that contains a spack package concrete
                          hash.
    """
    h = None
    # hash is 32 chars long between a "-" and a "."
    # examples include:
    # linux-ubuntu18.04-x86_64-gcc-8.4.0-armadillo-10.5.0-gq3ijjrtnzgpm4bvuamjr6wa7hzxkypz.spack
    # linux-ubuntu18.04-x86_64-gcc-8.4.0-armadillo-10.5.0-gq3ijjrtnzgpm4bvuamjr6wa7hzxkypz.spec.json
    h = re.findall(r"-([a-zA-Z0-9]{32,32})\.", key.lower())
    if len(h) > 1:
        # Error, multiple matches are ambigious
        h = None
    elif h:
        h = h[0]
    return h


def check_skip_job(job=None):
    """Check if there is another job in the queue that is of the same type.

    Parameters:
        job (rq.Job): Job to check (default=rq.get_current_job)
    """

    if not job:
        job = get_current_job()

    job_type = job.meta.get("type", "-")
    skip = False
    logger.debug(f"-- Checking skip job({job.id}): {job_type}")
    # Check if another job of this type is queued
    queue = get_queue(job.origin)
    for _job in queue.jobs:
        _job_type = _job.meta["type"]
        logger.debug(f"-- job({_job.id}): {_job_type}")
        if _job.meta["type"] == job_type:
            skip = True
            break

    if skip:
        logger.debug(f"Skipping {job_type} job")
        pr_number = job.meta.get("pr_number", None)
        if pr_number:
            logger.debug(f"PR: https://github.com/spack/spack/pull/{pr_number}")

    return skip


# Prune per stack mirror
async def prune_mirror_duplicates(shared_pr_mirror_url, publish_mirror_url):
    """Prune objects from the S3 mirror for shared PR binaries that have been published to the
    develop mirror or have expired.

        Parameters:
            shared_pr_mirror_url (string): URL to S3 mirror for shared PR binaries
            publish_mirror_url   (string): URL to S3 mirror for published PR binaries
    """

    # Current job stack
    if check_skip_job():
        return

    s3 = boto3.resource("s3")

    with helpers.temp_dir() as cwd:
        git.clone(
            "--branch",
            helpers.pr_expected_base,
            "--depth",
            1,
            helpers.PROJECTS["spack-packages"].upstream_url,
            "spack",
        )

        for stack in list_ci_stacks(f"{cwd}/spack"):
            shared_pr_url = helpers.s3_parse_url(
                shared_pr_mirror_url.format_map({"stack": stack})
            )
            shared_pr_bucket_name = shared_pr_url.get("bucket")
            shared_pr_bucket = s3.Bucket(shared_pr_bucket_name)
            shared_pr_mirror_prefix = shared_pr_url.get("prefix")

            publish_url = helpers.s3_parse_url(
                publish_mirror_url.format_map({"stack": stack})
            )
            publish_bucket = s3.Bucket(publish_url.get("bucket"))
            publish_mirror_prefix = publish_url.get("prefix")

            # All of the expected possible spec file extensions
            extensions = (".spec.json", ".spec.yaml", ".spec.json.sig")

            # Get the current time for age based pruning
            now = datetime.now()
            delete_specs = set()
            shared_pr_specs = set()
            for obj in shared_pr_bucket.objects.filter(
                Prefix=shared_pr_mirror_prefix,
            ):
                # Need to convert from aware to naive time to get delta
                last_modified = obj.last_modified.replace(tzinfo=None)
                # Prune obj.last_modified > helpers.shared_pr_mirror_retire_after_days
                # (default: 7) days to avoid storing cached objects that only
                # existed during development.
                # Anything older than the retirement age should just be indesciminately
                # pruned
                if (
                    now - last_modified
                ).days >= helpers.shared_pr_mirror_retire_after_days:
                    logger.debug(
                        f"pr mirror pruning {obj.key} from s3://{shared_pr_bucket_name}: "
                        "reason(age)"
                    )
                    obj.delete()

                    # Grab the hash from the object, to ensure all of the files associated with
                    # it are also removed.
                    spec_hash = hash_from_key(obj.key)
                    if spec_hash:
                        delete_specs.add(spec_hash)
                    continue

                if not obj.key.endswith(extensions):
                    continue

                # Get the hashes in the shared PR bucket.
                spec_hash = hash_from_key(obj.key)
                if spec_hash:
                    shared_pr_specs.add(spec_hash)
                else:
                    logger.error(
                        f"Encountered spec file without hash in name: {obj.key}"
                    )

            # Check in the published base branch bucket for duplicates to delete
            for obj in publish_bucket.objects.filter(
                Prefix=publish_mirror_prefix,
            ):
                if not obj.key.endswith(extensions):
                    continue

                spec_hash = hash_from_key(obj.key.lower())
                if spec_hash in shared_pr_specs:
                    delete_specs.add(spec_hash)

            # Also look at the .spack files for deletion
            extensions = (".spack", *extensions)

            # Delete all of the objects with marked hashes
            for obj in shared_pr_bucket.objects.filter(
                Prefix=shared_pr_mirror_prefix,
            ):
                if not obj.key.endswith(extensions):
                    continue

                if hash_from_key(obj.key) in delete_specs:
                    logger.debug(
                        f"pr mirror pruning {obj.key} from s3://{shared_pr_bucket_name}: "
                        "reason(published)"
                    )
                    obj.delete()


# Upate index per stack mirror
async def update_mirror_index(base_mirror_url):
    """Use spack buildcache command to update index for each Spack CI stack mirror.

    Parameters:
        base_mirror_url (string): Base URL to S3 mirror with the format placeholder {stack}
                             where the stack name will go in the URL.
    """

    # Current job stack
    if check_skip_job():
        return

    with helpers.temp_dir() as cwd:
        git.clone(
            "--branch",
            helpers.pr_expected_base,
            "--depth",
            1,
            helpers.PROJECTS["spack-packages"].upstream_url,
            "spack",
        )
        spack = sh.Command(f"{cwd}/spack/bin/spack")

        for stack in list_ci_stacks(f"{cwd}/spack"):
            stack_mirror_url = base_mirror_url.format_map({"stack": stack})
            print(f"Updating binary index at {stack_mirror_url}")
            helpers.run_command(
                spack,
                [
                    "-d",
                    "buildcache",
                    "update-index",
                    f"{stack_mirror_url}",
                ],
            )
