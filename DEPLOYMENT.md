# GitHub and Render deployment

The project is prepared for `anish03-hub` on GitHub and Render. The public repo and paid service have not been created merely by generating these files.

## Publish a new public repository

Create a new repository **after the brief unlock date**. Do not reuse a pre-existing repository. Suggested name: `tomato-live`. Keep it public and do not initialize a remote README if uploading this complete project.

With an authenticated GitHub CLI:

```sh
git init -b main
git add .
git commit -m "Build Tomato Live dispatch and tracking backend"
gh repo create anish03-hub/tomato-live --public --source=. --remote=origin --push
```

If this workspace is already initialized/committed, skip the matching steps. `.env`, local databases, caches and virtualenvs are ignored. The only committed webhook secret is the deliberately public `whsec_aiopen_r2_test` required by the evaluator. Inspect staged files before publishing. Check repo visibility and creation time on GitHub, and wait for CI to pass.

## Create the Render service

1. Sign into Render, choose **New → Blueprint**, and connect the new GitHub repository.
2. Review the proposed `tomato-live` Docker web service and its persistent disk. The Blueprint uses the `starter` plan, one instance, and a 1 GB disk. Confirm the actual recurring price in your account before creating it.
3. Enter `OPENAI_API_KEY` if you want live model tool calling. Leave it blank to explicitly use deterministic support. Do not put the key in GitHub, screenshots, or chat.
4. Apply the Blueprint after reviewing the resources and cost. It generates a stable JWT secret, enables eval hooks, configures the specified mock webhook secret, and mounts `/data`.
5. Wait for `/health` to return `200` with `status: "ok"`, and verify `/docs` and `/openapi.json`.
6. Run the simulator against the assigned Render URL on a clean test deployment:

```sh
uv run python scripts/simulate.py --url https://YOUR-SERVICE.onrender.com --orders 300 --riders 100 --duration 120
```

7. Test a fresh customer in an incognito window. `/docs` is public; protected endpoints require tokens created by the eval hook. Check SSE updates, duplicate webhooks, and support `mode`.
8. Keep billing, service, disk, and environment variables intact through **31 January**. A one-time health check cannot guarantee future availability; monitor health and disk use throughout the evaluation period.

Render's default filesystem is ephemeral, so this implementation must not run on a service without its persistent disk. A paid disk-backed service is used to preserve state across deploys and restarts. See [Render persistent disk documentation](https://render.com/docs/disks) and [Blueprint reference](https://render.com/docs/blueprint-spec).

The Docker image runs as an unprivileged user. If a provider mounts a disk with incompatible ownership, grant UID 10001 access to `/data` using the provider's disk setup controls before starting. Do not solve persistent-storage issues by putting the database on ephemeral storage.

## Backups

```sh
uv run python scripts/backup.py /safe/backup/tomato-2026-12-26.db --source /data/tomato.db
```

Use a new destination each time; existing backups are not overwritten. The SQLite backup API safely includes committed WAL state. Export backups off the service disk. To restore, stop the service and restore a verified backup to the configured database path, keeping the matching JWT secret if tokens should remain valid.

## Submission text (three lines)

```text
Built a FastAPI backend with payment-gated orders, idempotent checkout, and asynchronous nearest-rider dispatch with transactional capacity reservations.
Added authenticated SSE tracking, live ETA updates, signed replay-safe payment webhooks, and order-data tools for grounded support and ops delay classification.
Included concurrency tests, a 100-rider simulator, OpenAPI docs, and a persistent-disk Render deployment configuration.
```

Use the real public repository URL and verified live Render URL in the submission form. Do not attest to independent authorship or live deployment beyond what is true; the README contains the AI assistance log. Submission itself locks the links and is left to the applicant.
