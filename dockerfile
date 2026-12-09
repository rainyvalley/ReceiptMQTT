# Base image
# Alpine, not Debian. Debian's armhf port is compiled for ARMv7 (Thumb-2,
# VFPv3-d16), so a trixie-slim image dies with SIGILL on an ARMv6 CPU.
# Alpine's armhf port targets ARMv6 (hard-float), which ARMv7 also runs, so
# the same Dockerfile serves amd64, arm64, arm/v6 and arm/v7 from one distro
# and one package set.
FROM alpine:3.25

ENV APP_DIR=/app

# Runtime packages.
# Python deps come from apk, not pip: they are prebuilt for the image's
# Python, so no compiler or build headers end up in the image.
#
# There is no print server and no printer driver: printing is PDF ->
# ghostscript pbmraw -> app/escpos.py -> direct write to PRINTER_DEVICE, so
# ghostscript is the only rendering dependency. bash runs entrypoint.sh and
# python3 -m gunicorn runs the panel; setpriv drops root for the app. User
# and group management is busybox adduser, so shadow is not needed.
# hadolint ignore=DL3018
RUN apk add --no-cache \
    bash \
    ghostscript \
    python3 \
    py3-flask \
    py3-gunicorn \
    py3-paho-mqtt \
    py3-reportlab \
    setpriv \
    && rm -rf /var/cache/apk/*

# Unprivileged account the app (MQTT handler and web panel) runs as. The
# entrypoint passes the printer device's own group id (from the host) to
# setpriv; the "receipt" group is primary, matching the setpriv call.
RUN addgroup -S receipt \
    && adduser -S -D -H -s /sbin/nologin -u 10001 -G receipt receipt

# Copy the entrypoint and app code in one layer (BuildKit COPY --chmod: CI
# builds with setup-buildx-action)
COPY --chmod=755 entrypoint.sh $APP_DIR/entrypoint.sh
COPY app/ $APP_DIR/
# COPY leaves the directory itself at its source mode; the unprivileged app
# user must be able to enter and read it.
RUN chmod 755 $APP_DIR
# Panel-edited settings are written here; docker-compose mounts a volume on
# it so they survive container re-creation. The entrypoint re-chowns it in
# case the volume was created root-owned.
RUN mkdir -p /app/data && chown receipt:receipt /app/data && chmod 700 /app/data
WORKDIR $APP_DIR

# Use entrypoint script for runtime configuration and startup
ENTRYPOINT ["/app/entrypoint.sh"]
