#!/bin/sh
# The live server's Redis client (ioredis) only looks up IPv4 addresses by default, and
# Railway's private network in this environment is IPv6-only. LIVE_REDIS_URL carries the
# same URL with "?family=0"; the Python services cannot take that query parameter.
if [ -n "$LIVE_REDIS_URL" ]; then
    export REDIS_URL="$LIVE_REDIS_URL"
fi
exec node /app/live/apps/live
