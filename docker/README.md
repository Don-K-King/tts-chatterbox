# Docker Deployment Guide

This directory contains Docker configurations for the Chatterbox TTS API with **optional frontend support**.

## Quick Start

### API Only (Recommended for most users)

```bash
# CPU-only
docker compose -f docker/docker-compose.cpu.yml up -d

# Blackwell (50XX) NVIDIA GPUs
docker compose -f docker/docker-compose.blackwell.yml up -d
```

Both images take their models, wheels, source archive, default voices, voice
alias file and voice manifest from named build contexts;
`tools/artifact-store/fetch.py contexts <target>` lists the store ones for
`chatterbox-cpu` and `chatterbox-gpu`. Without them the build stops at the
first empty context and names it. The base images and the system packages of
the `apt-get` step still come from the network (top-level README, "Build").

**API Access:** `http://localhost:4123`

### API + Frontend (Full Stack)

Add `--profile frontend` to any of the above commands:

```bash
# CPU with frontend
docker compose -f docker/docker-compose.cpu.yml --profile frontend up -d

# Blackwell GPU with frontend
docker compose -f docker/docker-compose.blackwell.yml --profile frontend up -d
```

**Frontend Access:** `http://localhost:4321` (API requests are proxied automatically)

## Configuration

### Environment Variables

Copy the appropriate environment file:

```bash
# For Docker deployment
cp .env.example.docker .env

# For local development
cp .env.example .env
```

### Key Settings

| Variable        | Default | Description                              |
| --------------- | ------- | ---------------------------------------- |
| `PORT`          | `4123`  | API server port (API-only mode)          |
| `FRONTEND_PORT` | `4321`  | Frontend proxy port (frontend mode only) |
| `DEVICE`        | `auto`  | Device (auto/cuda/cpu/mps)               |
| `EXAGGERATION`  | `0.5`   | Voice emotion intensity                  |

### External Network (Blackwell)

`docker-compose.blackwell.yml` attaches the API service to an external Docker
network, named by `TTS_NETWORK` (default `tts`), under the alias
`chatterbox-tts`. Create it before running compose:
`docker network create tts`.

## Docker Compose Files

| File                           | Dockerfile            | Use Case                  |
| ------------------------------ | --------------------- | ------------------------- |
| `docker-compose.cpu.yml`       | `Dockerfile.cpu`      | CPU-only                  |
| `docker-compose.blackwell.yml` | `Dockerfile.blackwell`| Blackwell (50XX) NVIDIA GPUs |

## Usage Examples

```bash
# Start API only
docker compose -f docker/docker-compose.cpu.yml up -d

# Start with frontend
docker compose -f docker/docker-compose.cpu.yml --profile frontend up -d

# Check logs
docker logs chatterbox-tts-api -f

# Stop services
docker compose -f docker/docker-compose.cpu.yml down

# Stop with volumes (removes model cache)
docker compose -f docker/docker-compose.cpu.yml down -v
```

## Architecture

### API-Only Mode

```
[Docker Host:4123] → [chatterbox-tts-api:4123]
```

### Frontend Mode

```
[Docker Host:4321] → [chatterbox-tts-frontend:80] → [chatterbox-tts-api:4123] (for API calls)
                                                   → [static files served directly]
```

## Profiles Available

- `frontend` - Includes React frontend + Nginx proxy
- `ui` - Alias for frontend
- `fullstack` - Alias for frontend

## Troubleshooting

### Frontend not starting?

Make sure you're using the profile flag:

```bash
# ❌ Wrong - no frontend
docker compose -f docker/docker-compose.cpu.yml up -d

# ✅ Correct - includes frontend
docker compose -f docker/docker-compose.cpu.yml --profile frontend up -d
```

### Port conflicts?

Adjust ports in your `.env` file:

```bash
PORT=4125           # API port (API-only mode)
FRONTEND_PORT=4322  # Frontend port (frontend mode)
```

### GPU not detected?

Use the GPU compose file:

```bash
docker compose -f docker/docker-compose.blackwell.yml --profile frontend up -d
```
