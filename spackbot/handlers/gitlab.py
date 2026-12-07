# Copyright 2013-2021 Lawrence Livermore National Security, LLC and other
# Spack Project Developers. See the top-level COPYRIGHT file for details.
#
# SPDX-License-Identifier: (Apache-2.0 OR MIT)

import spackbot.grant_deferral as grant_deferral
import spackbot.helpers as helpers
import urllib.parse

from spackbot.workers import (
    PINNED_BASE_PREFIX,
    PROTECTED_SYNC_JOB_TIMEOUT,
    redis,
    grant_pipeline_task,
    run_pipeline_task,
    sync_protected_branch_task,
    report_grant_pipeline_failure,
    report_protected_sync_failure,
    report_pipeline_failure,
    get_queue,
    TASK_QUEUE_SHORT,
    WORKER_JOB_TIMEOUT,
)

logger = helpers.get_logger(__name__)


async def run_pipeline_rebuild_all(event, gh, **kwargs):
    """
    Run a pipeline that will force-rebuild everything from source
    """
    job_metadata = {
        "post_comments_url": event.data["issue"]["comments_url"],
        "rebuild_everything": True,
        "token": kwargs["token"],
    }

    task_q = get_queue(TASK_QUEUE_SHORT)
    scheduled_job = task_q.enqueue(
        run_pipeline_task,
        event,
        job_timeout=WORKER_JOB_TIMEOUT,
        meta=job_metadata,
        on_failure=report_pipeline_failure,
    )
    logger.info(f"Rebuild everything job enqueued: {scheduled_job.id}")


async def run_pipeline(event, gh, **kwargs):
    """
    Make a request to re-run a pipeline.
    """
    job_metadata = {
        "post_comments_url": event.data["issue"]["comments_url"],
        "token": kwargs["token"],
    }

    task_q = get_queue(TASK_QUEUE_SHORT)
    scheduled_job = task_q.enqueue(
        run_pipeline_task,
        event,
        job_timeout=WORKER_JOB_TIMEOUT,
        meta=job_metadata,
        on_failure=report_pipeline_failure,
    )
    logger.info(f"Run pipeline job enqueued: {scheduled_job.id}")


async def grant_pipeline(event, gh, **kwargs):
    """
    Sync the PR branch to GitLab and open a merge request against a branch
    pinned to the latest finished pipeline of the PR's target branch.
    """
    job_metadata = {
        "post_comments_url": event.data["issue"]["comments_url"],
        "token": kwargs["token"],
    }

    task_q = get_queue(TASK_QUEUE_SHORT)
    scheduled_job = task_q.enqueue(
        grant_pipeline_task,
        event,
        job_timeout=WORKER_JOB_TIMEOUT,
        meta=job_metadata,
        on_failure=report_grant_pipeline_failure,
    )
    logger.info(f"Grant pipeline job enqueued: {scheduled_job.id}")


async def queue_protected_branch_sync(event, gh):
    """
    A branch was pushed on GitHub: if it is protected, queue a sync of the new
    head to GitLab. The main process runs it from the deferral queue.
    """
    payload = event.data
    ref = payload["ref"]
    if not ref.startswith("refs/heads/") or payload.get("deleted"):
        return
    branch = ref[len("refs/heads/") :]

    repo_url = payload["repository"]["url"]
    gh_branch = await gh.getitem(f"{repo_url}/branches/{urllib.parse.quote(branch)}")
    if not gh_branch.get("protected"):
        return

    grant_deferral.queue_protected_sync(
        redis, grant_deferral.protected_entry(payload, branch)
    )


async def sync_protected_branch(data, token):
    """Enqueue a claimed protected-branch sync (called by the main process)."""
    key = grant_deferral.entry_key_for(data)
    task_q = get_queue(TASK_QUEUE_SHORT)
    scheduled_job = task_q.enqueue(
        sync_protected_branch_task,
        data,
        job_timeout=PROTECTED_SYNC_JOB_TIMEOUT,
        meta={"token": token, "deferral_key": key},
        on_failure=report_protected_sync_failure,
    )
    logger.info(f"Protected branch sync {key} enqueued: {scheduled_job.id}")


async def cancel_grant_deferral(event, gh):
    """Stop retrying a deferred grant once its PR is closed."""
    payload = event.data
    key = grant_deferral.entry_key(
        payload["repository"]["full_name"], payload["number"]
    )
    grant_deferral.clear(redis, key)


async def close_pr_gitlab_branch(event, gh):
    payload = event.data

    pr_number = payload["number"]
    pr_head = payload["pull_request"]["head"]
    pr_branch = pr_head["ref"]

    # Branch pushed by the external GitHub -> GitLab sync
    branches = [f"pr{pr_number}_{pr_branch}"]
    # Branch pushed by "grant pipeline" (head repo is None if the fork was deleted)
    head_repo_name = pr_head["repo"]["full_name"] if pr_head.get("repo") else "unknown"
    branches.append(f"{head_repo_name}/{pr_branch}/{pr_number}")

    event_project = payload["repository"]["name"]
    project_url = helpers.PROJECTS[event_project].gitlab_project_url

    # Every pinned base branch of this PR (one per target branch it has had)
    base_prefix = f"{PINNED_BASE_PREFIX}{pr_number}/"
    status, found = await helpers.gitlab_request(
        "GET",
        f"{project_url}/repository/branches",
        params={"search": f"^{base_prefix}", "per_page": 100},
    )
    if status == 200:
        branches.extend(b["name"] for b in found if b["name"].startswith(base_prefix))
    else:
        logger.error(f"Listing {base_prefix}* branches failed: {status} {found}")

    for branch in branches:
        quoted = urllib.parse.quote(branch, safe="")
        url = f"{project_url}/repository/branches/{quoted}"
        status, body = await helpers.gitlab_request("DELETE", url)
        if status not in (204, 404):
            logger.error(f"Deleting GitLab branch {branch} failed: {status} {body}")
