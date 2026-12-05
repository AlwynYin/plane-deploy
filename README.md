# plane-deploy

Run [Plane](https://github.com/makeplane/plane) Community Edition on [Railway](https://railway.com), with a Slack integration that the Community Edition does not ship.

| Directory | What it is | Railway service |
| --- | --- | --- |
| [`plane/`](plane/) | A Dockerfile on top of Plane's official all-in-one image, with five small patches for Railway | `plane` |
| [`slack-bridge/`](slack-bridge/) | A sidecar that connects Plane to Slack through Plane's public API and webhooks, and serves an event feed for agents | `plane-slack` |

Nothing here modifies Plane's source. Each service builds from its own directory: set the service's root directory to `/plane` or `/slack-bridge`.

## plane

`plane/Dockerfile` starts from `makeplane/plane-aio-community` (version in the `PLANE_VERSION` build argument) and runs `patch_image.py` at build time:

1. **Celery concurrency.** The worker starts one process per CPU core of the host. `CELERY_WORKER_CONCURRENCY` (default 2) caps it.
2. **Redis over IPv6.** The live server's Redis client only looks up IPv4 addresses. On an IPv6-only private network set `LIVE_REDIS_URL` to the Redis URL with `?family=0`.
3. **Logs.** Every process logs to the container's stdout and stderr instead of files on its disk.
4. **Sign-in email.** The sign-in page asks for the primary email of the user's GitHub account (label and placeholder), because access is by invitation to that address.
5. **Notifications for API comments.** Comments created or edited through the public API (agents, MCP, scripts) notify subscribers and @mentioned people, as comments made in the web app do. Upstream sends no notification for them.

Each patch fails the build if the upstream file no longer looks the way it expects, so a version bump cannot silently drop one.

The image needs these services beside it, as the upstream all-in-one image does: PostgreSQL, Redis, RabbitMQ and S3-compatible storage (a Railway bucket works).

| Variable | Value |
| --- | --- |
| `DOMAIN_NAME`, `APP_PROTOCOL` | Public host name, and `https` |
| `PORT` | `80`. Railway's health check uses `PORT`; the proxy in the image listens on 80. |
| `DATABASE_URL`, `REDIS_URL`, `AMQP_URL` | Connection URLs of the three services |
| `LIVE_REDIS_URL` | `REDIS_URL` plus `?family=0` (IPv6-only private networks) |
| `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET_NAME`, `AWS_S3_ENDPOINT_URL` | Object storage |
| `SECRET_KEY`, `LIVE_SERVER_SECRET_KEY` | Random secrets, for example `openssl rand -hex 32` |
| `CELERY_WORKER_CONCURRENCY`, `GUNICORN_WORKERS`, `FILE_SIZE_LIMIT` | Optional tuning |

Health check path: `/api/instances/`. The first start runs the database migrations and takes a few minutes, so allow a long timeout.

To upgrade Plane, change `PLANE_VERSION` in `plane/Dockerfile` and deploy. Read Plane's release notes first.

## slack-bridge

See [`slack-bridge/README.md`](slack-bridge/README.md) for what it does, its environment variables, and the Slack and Plane setup. It keeps its state in SQLite, so give the service a volume at `DATA_DIR`. Health check path: `/healthz`.

## License

[GNU Affero General Public License v3.0 only](LICENSE), the same license as Plane.
