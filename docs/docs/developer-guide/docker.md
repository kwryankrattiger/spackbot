# Developer Steps with Local Docker

This was an initial brief guide to development that might be useful if you
don't want to use docker compose.

## 1. Required environment variables

To deploy this, you'll need several environment variables set:

* `GITHUB_PRIVATE_KEY`: Private key created by the GitHub app.
* `GITHUB_APP_IDENTIFIER`: ID of the app on GitHub.
* `GITHUB_APP_REQUESTER`: Account the app appears as.
* `GITLAB_TOKEN`: GitLab API token
* `GITLAB_SYNC_USER`: (optional, default `spackbot`) username paired with
  `GITLAB_TOKEN` when `grant pipeline` pushes PR branches to GitLab over HTTPS.
  The token needs `api` and `write_repository` scopes. That user must be able
  to force-push two kinds of branch: the synced PR branches
  (`<fork owner>/<repo>/<branch>/<PR number>`) and the per-PR pinned base
  branches (`pr-base/<PR number>/<target branch>`). Don't cover them with a
  protected-branch rule that blocks this.
* `GRANT_DEFER_COOLDOWN_SECONDS`: (optional, default `1800`) how long a deferred
  `grant pipeline` request waits before it is retried. A grant is deferred when
  the PR is based on a target-branch commit newer than the latest finished
  GitLab pipeline on that branch.
* `GRANT_DEFER_POLL_SECONDS`: (optional, default `60`) how often the spackbot
  server checks the deferral queue for grants that are due.
* `PROTECTED_SYNC_LEASE_SECONDS`: (optional, default `3600`) a push to a
  protected GitHub branch is synced to the same GitLab branch, one sync per
  branch at a time. If a sync hasn't finished after this long (e.g. its worker
  died), it is started again. Syncs wait while GitLab has a pending or running
  pipeline on the branch, retrying every `GRANT_DEFER_COOLDOWN_SECONDS`, and
  only fast-forward. The GitHub app must be subscribed to **push** events.
* `PROTECTED_SYNC_JOB_TIMEOUT`: (optional, default `600`) worker timeout for
  one protected-branch sync.
* `GITHUB_WEBHOOK_SECRET`: Secret for webhooks, set when you configured the
  GitHub app.

In a development environment, you can put these in a `.env` file in the
directory where you run the app. In production, they should be set as
secrets in the deployment environment (e.g., Kubernetes secrets).

## 2. Running the application

1. Get the root of this project in your `PYTHONPATH`
2. Run this:

   ```console
   $ python3 -m spackbot
   ```

You can also use the [container](https://hub.docker.com/r/spack/spackbot) to
run the application. It is built from the top-level `Dockerfile` and runs on
port 8080. You'll need to expose that port to run. You can pass an environment
file to docker as well. Here's an example:

```console
$ docker run --rm -it --env-file .env -p 8080:8080 spack/spackbot
```

Next you would want to [install the app](install)
