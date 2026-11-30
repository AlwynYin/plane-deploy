# Plane Community Edition for Railway: the upstream all-in-one image with three small changes.
ARG PLANE_VERSION=v1.5.1
FROM makeplane/plane-aio-community:${PLANE_VERSION}

COPY patch_image.py live-start.sh /app/railway/
RUN python /app/railway/patch_image.py && chmod +x /app/railway/live-start.sh
