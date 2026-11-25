# ============================================================================
# AgentPay Autonomous Agent Commerce Control Plane
# Production Serving Container Image (§14, ADR-0012, Requirements 14.1, 14.7)
# ============================================================================

FROM python:3.12-slim AS builder

WORKDIR /build

# Install uv package manager
COPY --from=ghcr.io/astral-sh/uv:0.12.22 /uv /bin/uv

# Copy project definition and locked dependencies
COPY pyproject.toml uv.lock ./

# Install production dependencies only (no dev dependencies)
RUN uv export --frozen --no-dev --format requirements-txt -o requirements.txt \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt

# Final unprivileged runtime image
FROM python:3.12-slim

# Create dedicated unprivileged non-root user with numeric UID
RUN groupadd -g 10001 agentpay \
    && useradd -u 10001 -g agentpay -s /bin/false -M -d /app agentpay

WORKDIR /app

# Copy installed Python packages from builder
COPY --from=builder /install /usr/local

# Copy application source code, package metadata, Alembic configuration, migrations, and SBOM inputs
COPY pyproject.toml uv.lock README.md alembic.ini ./
COPY apps/api/src/ ./apps/api/src/
COPY apps/worker/src/ ./apps/worker/src/
COPY packages/sdk/src/ ./packages/sdk/src/
COPY infrastructure/database/migrations/ ./infrastructure/database/migrations/
COPY scripts/ ./scripts/
COPY schemas/ ./schemas/

# Install application package in non-editable mode
RUN pip install --no-cache-dir --no-deps .

# Ensure files are owned by root and readable by non-root user
RUN chown -R root:root /app && chmod -R 755 /app

# Switch to non-root user
USER 10001:10001

EXPOSE 8000

# Default production entry point running Uvicorn with mandatory --no-proxy-headers
CMD ["uvicorn", "agentpay.api.serving:asgi_app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--lifespan", "on", "--workers", "1", "--timeout-graceful-shutdown", "25", "--timeout-keep-alive", "5", "--no-server-header"]
