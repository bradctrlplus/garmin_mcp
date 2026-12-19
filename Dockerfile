# Use Python 3.12 slim image for smaller size
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install a pinned uv from PyPI (https://github.com/astral-sh/uv) so builds
# don't change when a new uv image is tagged "latest".
RUN pip install --no-cache-dir uv==0.11.32

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

# Copy dependency files and README first for better layer caching
COPY pyproject.toml uv.lock README.md ./

# Copy the application source code
COPY src/ ./src/

# Install exactly the versions in uv.lock (fails if the lock is out of date).
# The cloudrun extra adds the Firestore client for GARMIN_MCP_STORE=firestore.
RUN uv sync --frozen --no-dev --no-editable --extra cloudrun

# Copy test files (optional, for testing in container)
COPY tests/ ./tests/
COPY pytest.ini ./

# Create directory for Garmin tokens
RUN mkdir -p /root/.garminconnect && \
    chmod 700 /root/.garminconnect

# Expose the HTTP port. The image defaults to stdio (Claude Desktop, Inspector);
# set GARMIN_MCP_TRANSPORT=streamable-http to serve over this port (e.g. in k8s).
# EXPOSE 8000

# Set the entrypoint to run the MCP server
ENTRYPOINT ["garmin-mcp"]

# Health check (optional - adjust based on your needs)
# HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
#   CMD python -c "import sys; sys.exit(0)"
