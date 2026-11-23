# HomePilot dashboard.
#
# The app is a static export (next.config.mjs sets output: "export"), so the
# runtime image is Nginx serving files -- no Node process, no server-side
# rendering, nothing to keep patched beyond the web server itself.
#
#   docker build --build-arg NEXT_PUBLIC_API_BASE=http://gateway:8000 -t homepilot-web .
#
# No BuildKit heredocs are used anywhere in this file, so it builds with the
# classic builder and needs no `docker/dockerfile` frontend image pulled from
# the registry -- which matters on a restricted or offline network.
#
# NEXT_PUBLIC_API_BASE is a BUILD argument, not a runtime one: Next inlines
# NEXT_PUBLIC_* into the client bundle at build time. Pointing the dashboard at
# a different gateway therefore means rebuilding this image, which is why
# compose passes it under `build.args` as well as `environment`.
#
# Only the API base belongs in that bundle. Anything secret -- the DeepSeek
# key, CoreIOT credentials -- stays on the gateway, which is why the dashboard
# talks to the gateway rather than to those services directly.

# ------------------------------------------------------------------ build --
FROM node:22-alpine AS build

WORKDIR /app

# Dependencies first: npm ci is the slow layer and the lockfile changes less
# often than the source.
COPY package.json package-lock.json ./
RUN npm ci

COPY . .

ARG NEXT_PUBLIC_API_BASE=http://localhost:8000
ENV NEXT_PUBLIC_API_BASE=$NEXT_PUBLIC_API_BASE
ENV NEXT_TELEMETRY_DISABLED=1

RUN npm run build

# ---------------------------------------------------------------- runtime --
FROM nginx:1.27-alpine AS runtime

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/out /usr/share/nginx/html

EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -qO- http://localhost:3000/ >/dev/null 2>&1 || exit 1
