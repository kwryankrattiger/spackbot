# Copyright 2013-2021 Lawrence Livermore National Security, LLC and other
# Spack Project Developers. See the top-level COPYRIGHT file for details.
#
# SPDX-License-Identifier: (Apache-2.0 OR MIT)

import asyncio
import contextlib
import os

import aiohttp
from aiohttp import web
from dotenv import load_dotenv
from gidgethub import sansio
from gidgethub import aiohttp as gh_aiohttp
from . import grant_deferral, handlers
from .routes import router
from .auth import authenticate_installation
from .helpers import get_logger
from .workers import redis as worker_redis

# take environment variables from .env file (if present)
load_dotenv()

logger = get_logger(__name__)

#: Location for authenticatd app to get a token for one of its installations
INSTALLATION_TOKEN_URL = "app/installations/{installation_id}/access_tokens"

#: get app parameters we expect in environment or .env
WEBHOOK_SECRET = os.environ.get("GITHUB_WEBHOOK_SECRET")
REQUESTER = os.environ.get("GITHUB_APP_REQUESTER")

routes = web.RouteTableDef()


@routes.post("/")
async def main(request):
    """Main entrypoint for all routes"""
    # read the GitHub webhook payload
    body = await request.read()

    # a representation of GitHub webhook event
    event = sansio.Event.from_http(request.headers, body, secret=WEBHOOK_SECRET)
    logger.info(f"Received event {event}")

    # get an installation token to make a GitHubAPI for API calls
    installation_id = event.data["installation"]["id"]
    token = await authenticate_installation(installation_id)

    dispatch_kwargs = {
        "token": token,
    }

    async with aiohttp.ClientSession() as session:
        gh = gh_aiohttp.GitHubAPI(session, REQUESTER, oauth_token=token)

        # call the appropriate callback for the event
        await router.dispatch(event, gh, session=session, **dispatch_kwargs)

    # return a "Success"
    return web.Response(status=200)


async def retry_deferred_grants():
    """
    Re-enqueue every deferred grant whose cooldown has expired.

    Workers only report deferrals (grant_deferral.defer); the schedule is owned
    here so each retry gets a fresh installation token, since tokens expire
    after an hour.
    """
    for data in grant_deferral.claim_due(worker_redis):
        key = grant_deferral.entry_key_for(data)
        if grant_deferral.is_protected_entry(data):
            try:
                token = await authenticate_installation(data["installation"]["id"])
                await handlers.sync_protected_branch(data, token)
            except Exception:
                logger.exception(f"Failed to start protected branch sync {key}")
                grant_deferral.defer_protected_sync(worker_redis, key)
            continue

        try:
            token = await authenticate_installation(data["installation"]["id"])
            event = sansio.Event(
                data, event="issue_comment", delivery_id=f"grant-retry:{key}"
            )
            logger.info(f"Retrying deferred grant pipeline for {key}")
            await handlers.grant_pipeline(event, None, token=token)
        except Exception:
            # Couldn't even enqueue (e.g. GitHub auth hiccup): try again later
            logger.exception(f"Failed to retry deferred grant for {key}")
            retry_counter = data.get("grant_retry_counter", 0)
            data["grant_retry_counter"] = retry_counter + 1

            # Retry the deferral if we haven't exceeded the max count
            if retry_counter < grant_deferral.MAX_DEFERRAL_RETRY:
                grant_deferral.defer(worker_redis, data)


async def grant_deferral_loop():
    while True:
        try:
            await retry_deferred_grants()
        except Exception:
            logger.exception("Error processing deferred grants")
        await asyncio.sleep(grant_deferral.POLL_SECONDS)


async def start_background_tasks(app):
    app["grant_deferral_loop"] = asyncio.create_task(grant_deferral_loop())


async def stop_background_tasks(app):
    app["grant_deferral_loop"].cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await app["grant_deferral_loop"]


if __name__ == "__main__":
    app = web.Application()
    app.add_routes(routes)
    app.on_startup.append(start_background_tasks)
    app.on_cleanup.append(stop_background_tasks)
    port = os.environ.get("PORT") or None
    if port:
        port = int(port)

    web.run_app(app, port=port)
