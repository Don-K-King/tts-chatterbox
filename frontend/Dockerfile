# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# Placeholder for the artefact-store context: the build host passes
# chatterbox-frontend-npm (every registry tarball of package-lock.json, pinned
# with its integrity by tools/artifact-store/lock-chatterbox-frontend.sh).
# Without it this empty stage stands in and the install stops with that hint.
FROM scratch AS chatterbox-frontend-npm

# Stage 1: Build the React application
FROM node:24-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5 AS builder

# Set working directory
WORKDIR /app

# Copy package.json and lock files
COPY package*.json ./

# Install dependencies from the committed package-lock.json, never from the
# registry: the store tarballs go into a scratch cache (the mounted context is
# read-only, npm writes its cache index), and npm ci --offline finds each
# package there by the lock's integrity or fails.
RUN --mount=type=bind,from=chatterbox-frontend-npm,target=/npm-store \
    test -n "$(find /npm-store -name '*.tgz' -print -quit)" || { \
        echo "ERROR: build context chatterbox-frontend-npm is empty - build through the build host (tools/artifact-store/fetch.py contexts chatterbox-frontend)"; \
        exit 1; }; \
    find /npm-store -name '*.tgz' -print0 | xargs -0 npm cache add --offline --cache /tmp/npm-cache && \
    npm ci --offline --cache /tmp/npm-cache --no-audit --no-fund && \
    rm -rf /tmp/npm-cache

# Copy the rest of the application source code
COPY . .

# Build the application for production
RUN npm run build


# Stage 2: Serve the application with Nginx
FROM nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10

# Copy the build output from the builder stage
COPY --from=builder /app/dist /usr/share/nginx/html

# Copy nginx config template (envsubst ersetzt CHATTERBOX_TTS_PORT beim Start)
COPY nginx.conf.template /etc/nginx/templates/default.conf.template

# Default Chatterbox TTS Port
ENV CHATTERBOX_TTS_PORT=4123

# envsubst soll nur CHATTERBOX_TTS_PORT ersetzen, nginx-Variablen nicht
ENV NGINX_ENVSUBST_FILTER=CHATTERBOX_TTS_PORT

# Expose port 80
EXPOSE 80

# Start Nginx
CMD ["nginx", "-g", "daemon off;"]
