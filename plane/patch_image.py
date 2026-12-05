"""Build-time patches to the upstream Plane all-in-one image. Each one fails the build if
the upstream file no longer looks the way the patch expects."""
import re
from pathlib import Path


def replace_once(path: str, old: str, new: str) -> None:
    file = Path(path)
    text = file.read_text()
    if text.count(old) != 1:
        raise SystemExit(f"{path}: expected exactly one {old!r}, found {text.count(old)}")
    file.write_text(text.replace(old, new))


# 1. Celery starts one worker process per CPU core of the host, which on Railway is far
#    more than this instance needs and costs memory for each.
replace_once(
    "/app/backend/bin/docker-entrypoint-worker.sh",
    "celery -A plane worker -l info",
    'celery -A plane worker -l info --concurrency="${CELERY_WORKER_CONCURRENCY:-2}"',
)

# 2. Start the live server through the wrapper that fixes its Redis URL.
SUPERVISOR = "/etc/supervisor/conf.d/supervisor.conf"
replace_once(SUPERVISOR, 'command=sh -c "node /app/live/apps/live"', "command=/app/railway/live-start.sh")

# 3. Send every program's output to the container's stdout/stderr so Railway collects it,
#    instead of to files on the container's disk that nobody reads and that never rotate.
conf = Path(SUPERVISOR).read_text()
programs = len(re.findall(r"^\[program:", conf, flags=re.M))
conf = re.sub(r"^(stdout|stderr)_logfile(_maxbytes|_backups)?=.*\n", "", conf, flags=re.M)
conf = re.sub(r"^#\s*stderr_logfile=.*\n", "", conf, flags=re.M)
conf, replaced = re.subn(
    r"^(\[program:[^\]]+\]\n)",
    r"\1stdout_logfile=/dev/fd/1\nstdout_logfile_maxbytes=0\nstderr_logfile=/dev/fd/2\nstderr_logfile_maxbytes=0\n",
    conf,
    flags=re.M,
)
if programs < 7 or replaced != programs:
    raise SystemExit(f"supervisor.conf: expected at least 7 programs, patched {replaced} of {programs}")
conf = conf.replace("[supervisord]\n", "[supervisord]\nlogfile=/dev/null\nlogfile_maxbytes=0\n", 1)
Path(SUPERVISOR).write_text(conf)

# 4. Sign-in page: ask for the email of the user's GitHub account. Access is by invitation to that
#    address, and a GitHub sign-in is matched to an account by the GitHub primary email.
OLD_EMAIL = "email:{label:`Email`,placeholder:`name@company.com`,"
NEW_EMAIL = "email:{label:`GitHub primary email`,placeholder:`Primary email of your GitHub account`,"
patched = []
for bundle in Path("/app/web/assets").glob("*.js"):
    text = bundle.read_text(encoding="utf-8")
    if "Log in or sign up" in text and OLD_EMAIL in text:  # the English auth strings
        bundle.write_text(text.replace(OLD_EMAIL, NEW_EMAIL), encoding="utf-8")
        patched.append(bundle.name)
if len(patched) != 1:
    raise SystemExit(f"web bundle: expected one English auth bundle with the email strings, patched {patched}")

# 5. Comments made through the public API (agents, MCP, scripts) notify people like comments
#    made in the web app: subscribers and @mentioned users get in-app and email notifications.
#    Upstream records the activity without notification and without the origin the email needs.
for kind in ("created", "updated"):
    replace_once(
        "/app/backend/plane/api/views/issue.py",
        f'                type="comment.activity.{kind}",\n',
        f'                type="comment.activity.{kind}",\n'
        "                notification=True,\n"
        "                origin=base_host(request=request, is_app=True),\n",
    )
