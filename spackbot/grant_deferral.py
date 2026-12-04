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
"""

import json
import os
import re
import time
from typing import Iterator, List, Optional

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
    Main-process side: yield the event payload of every deferred grant whose
    cooldown has expired, removing each from the queue.

    ZREM is the claim, so if several server replicas poll at once, only one of
    them picks up each entry.
    """
    now = time.time() if now is None else now
    due: List[bytes] = conn.zrangebyscore(SCHEDULE_KEY, "-inf", now)
    for member in due:
        if not conn.zrem(SCHEDULE_KEY, member):
            continue  # claimed by someone else
        raw = conn.hget(DATA_KEY, member)
        conn.hdel(DATA_KEY, member)
        if raw is None:
            continue
        yield json.loads(raw)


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
