# Copyright 2013-2021 Lawrence Livermore National Security, LLC and other
# Spack Project Developers. See the top-level COPYRIGHT file for details.
#
# SPDX-License-Identifier: (Apache-2.0 OR MIT)

"""
Deferral queue for ``grant pipeline`` requests.

A grant is deferred when there is no pinnable base for the PR yet: the PR is
based on a commit of its target branch that is newer than the latest finished
GitLab pipeline on that branch (or there is no finished pipeline at all).

Workers report a deferral by calling :func:`defer`, which stores the triggering
event in Redis with a "retry not before" time. The main spackbot process owns
the schedule: it polls :func:`claim_due` and re-enqueues the grant with a fresh
installation token once the cooldown has passed.

Storage (one entry per PR, so repeated requests never duplicate work):

- ``SCHEDULE_KEY``: sorted set, member = ``<owner>/<repo>#<pr>``, score = due time
- ``DATA_KEY``: hash, field = the same member, value = JSON of the event payload

Protected branches share the same queue under the member
``<owner>/<repo>@<branch>``. Every GitHub push is queued (never synced
directly) by :func:`queue_protected_sync`, which overwrites the stored commit
but leaves an existing schedule entry alone. While a sync is in flight its
entry stays in the schedule as a lease (:func:`claim_due`), so at most one sync
per protected branch runs at a time and pushes during it only update the
stored commit, which :func:`finish_protected_sync` picks up afterwards.
"""

import json
import os
import re
import time
from typing import Iterator, List, Optional

from redis.exceptions import WatchError

import spackbot.helpers as helpers

logger = helpers.get_logger(__name__)

SCHEDULE_KEY = "spackbot:grant_deferred:schedule"
DATA_KEY = "spackbot:grant_deferred:data"

#: Cooldown before a deferred grant is retried (default 30 minutes)
COOLDOWN_SECONDS = int(os.environ.get("GRANT_DEFER_COOLDOWN_SECONDS", 30 * 60))
DEFERRAL_TTL = int(os.environ.get("GRANT_DEFERRAL_TTL", 60 * 60 * 24 * 2))
MAX_DEFERRAL_RETRY = int(DEFERRAL_TTL / COOLDOWN_SECONDS) + 1

#: How often the main process checks for due grants
POLL_SECONDS = int(os.environ.get("GRANT_DEFER_POLL_SECONDS", 60))

#: Marks a queued protected-branch sync (vs. a PR grant event payload)
PROTECTED_KIND = "protected-branch"

#: How long a claimed protected-branch sync may take before it is retried
PROTECTED_LEASE_SECONDS = int(os.environ.get("PROTECTED_SYNC_LEASE_SECONDS", 60 * 60))

#: Hidden marker identifying spackbot's deferral comments on a PR
DEFERRAL_MARKER = "<!-- spackbot:grant-pipeline-deferred -->"

#: Matches a user's grant command in a comment
GRANT_COMMAND_RE = re.compile(f"{helpers.botname} grant pipeline", re.IGNORECASE)


def entry_key(repo_full_name: str, pr_number) -> str:
    return f"{repo_full_name}#{pr_number}"


def key_for_event(event_data: dict) -> str:
    """Deferral key for an issue_comment event on a PR."""
    return entry_key(
        event_data["repository"]["full_name"], event_data["issue"]["number"]
    )


def defer(conn, event_data: dict, now: Optional[float] = None) -> str:
    """
    Worker side: report that the grant for this event must be retried later.

    Re-deferring an already queued PR replaces its payload (latest request
    wins) and restarts the cooldown.
    """
    now = time.time() if now is None else now
    key = key_for_event(event_data)
    pipe = conn.pipeline()
    pipe.hset(DATA_KEY, key, json.dumps(event_data))
    pipe.zadd(SCHEDULE_KEY, {key: now + COOLDOWN_SECONDS})
    pipe.execute()
    logger.info(f"Deferred grant pipeline for {key} for {COOLDOWN_SECONDS}s")
    return key


def clear(conn, key: str) -> None:
    """Drop a PR from the deferral queue (granted, closed, or not retryable)."""
    pipe = conn.pipeline()
    pipe.zrem(SCHEDULE_KEY, key)
    pipe.hdel(DATA_KEY, key)
    pipe.execute()


def claim_due(conn, now: Optional[float] = None) -> Iterator[dict]:
    """
    Main-process side: yield the payload of every queued entry that is due.

    ZREM is the claim, so if several server replicas poll at once, only one of
    them picks up each entry. PR grants are removed from the queue. Protected
    branch syncs go back in with a lease of ``PROTECTED_LEASE_SECONDS`` and
    keep their data, so new pushes can't start a second sync of the same
    branch; the worker finishes or re-defers the entry when it is done.
    """
    now = time.time() if now is None else now
    due: List[bytes] = conn.zrangebyscore(SCHEDULE_KEY, "-inf", now)
    for member in due:
        if not conn.zrem(SCHEDULE_KEY, member):
            continue  # claimed by someone else
        raw = conn.hget(DATA_KEY, member)
        if raw is None:
            continue
        data = json.loads(raw)
        if is_protected_entry(data):
            conn.zadd(SCHEDULE_KEY, {member: now + PROTECTED_LEASE_SECONDS})
        else:
            conn.hdel(DATA_KEY, member)
        yield data


def protected_key(repo_full_name: str, branch: str) -> str:
    return f"{repo_full_name}@{branch}"


def is_protected_entry(data: dict) -> bool:
    return data.get("kind") == PROTECTED_KIND


def protected_entry(push_event_data: dict, branch: str) -> dict:
    """The queued form of a push to a protected branch."""
    repo = push_event_data["repository"]
    return {
        "kind": PROTECTED_KIND,
        "installation": {"id": push_event_data["installation"]["id"]},
        "repository": {
            key: repo[key] for key in ("full_name", "name", "url", "clone_url")
        },
        "branch": branch,
        "sha": push_event_data["after"],
    }


def entry_key_for(data: dict) -> str:
    """Queue member for a claimed payload of either kind."""
    if is_protected_entry(data):
        return protected_key(data["repository"]["full_name"], data["branch"])
    return key_for_event(data)


def queue_protected_sync(conn, data: dict, now: Optional[float] = None) -> str:
    """
    Queue a protected-branch sync of the pushed commit.

    The stored commit is always replaced (only the latest push matters), but
    the schedule is only set if the branch isn't already in it: an entry that
    is deferred or in flight keeps its time, which serializes syncs per branch.
    """
    now = time.time() if now is None else now
    key = entry_key_for(data)
    pipe = conn.pipeline()
    pipe.hset(DATA_KEY, key, json.dumps(data))
    pipe.zadd(SCHEDULE_KEY, {key: now}, nx=True)
    pipe.execute()
    logger.info(f"Queued protected branch sync for {key} @ {data['sha']}")
    return key


def defer_protected_sync(conn, key: str, now: Optional[float] = None) -> None:
    """
    Worker side: retry this branch after the cooldown (e.g. pipelines are
    still running). The stored commit is left alone, since a newer push may
    have replaced it in the meantime.
    """
    now = time.time() if now is None else now
    conn.zadd(SCHEDULE_KEY, {key: now + COOLDOWN_SECONDS})
    logger.info(f"Deferred protected branch sync {key} for {COOLDOWN_SECONDS}s")


def finish_protected_sync(conn, key: str, handled_sha: str, now=None) -> bool:
    """
    Worker side: ``handled_sha`` was synced (or never can be). Drop the entry,
    unless a newer push arrived meanwhile, in which case it is due right away.

    Returns True if the entry was rescheduled for a newer commit.
    """
    now = time.time() if now is None else now
    with conn.pipeline() as pipe:
        while True:
            try:
                pipe.watch(DATA_KEY)
                raw = pipe.hget(DATA_KEY, key)
                newer = raw is not None and json.loads(raw)["sha"] != handled_sha
                pipe.multi()
                if newer:
                    pipe.zadd(SCHEDULE_KEY, {key: now})
                else:
                    pipe.zrem(SCHEDULE_KEY, key)
                    pipe.hdel(DATA_KEY, key)
                pipe.execute()
                return newer
            except WatchError:
                continue


def is_bot(login: str) -> bool:
    return bool(re.search(helpers.alias_regex, login or ""))


async def deferral_commented_since_last_grant(gh, comments_url: str) -> bool:
    """
    True if spackbot already posted a deferral comment after the most recent
    ``grant pipeline`` command on the PR.
    """
    last_grant = -1
    last_deferral = -1
    index = 0
    async for comment in gh.getiter(comments_url):
        body = comment.get("body") or ""
        login = (comment.get("user") or {}).get("login", "")
        if is_bot(login):
            if DEFERRAL_MARKER in body:
                last_deferral = index
        elif GRANT_COMMAND_RE.search(body):
            last_grant = index
        index += 1
    return last_deferral > last_grant


def deferral_message(reason: str) -> str:
    minutes = max(1, COOLDOWN_SECONDS // 60)
    return (
        f"{DEFERRAL_MARKER}\n"
        f"I can't grant a pipeline for this PR yet: {reason}\n\n"
        f"I've deferred the request and will try again every {minutes} minutes "
        f"until a pinnable base is available. There's no need to ask again."
    )
