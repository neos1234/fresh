FROM python:3.13-slim

ARG BUILD_VERSION=0.1.17
ARG BUILD_ARCH=amd64
ARG OZON_MCP_COMMIT=5355103457475a75cb9682290221d4a697132f33

LABEL io.hass.version="${BUILD_VERSION}" \
      io.hass.type="app" \
      io.hass.arch="${BUILD_ARCH}"

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/ms-browsers \
    DEBIAN_FRONTEND=noninteractive \
    OZON_PROFILE_DIR=/data/profile \
    OZON_PROFILE_BACKUP=/data/profile.backup \
    OZON_ENABLE_WRITES=1 \
    OZON_ENABLE_ORDERS=0

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/
COPY patch_ozon_login.py /app/patch_ozon_login.py

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates git xvfb fluxbox \
    && rm -rf /var/lib/apt/lists/* \
    && git clone https://github.com/Alexander-Zhukov/ozon-mcp.git /opt/ozon-mcp \
    && git -C /opt/ozon-mcp checkout "${OZON_MCP_COMMIT}" \
    && python /app/patch_ozon_login.py \
    && cd /opt/ozon-mcp \
    && uv sync --frozen --no-dev --no-install-project \
    && uv run playwright install --with-deps chromium \
    && uv sync --frozen --no-dev

COPY bridge.py /app/bridge.py
COPY product_synonyms.json /app/product_synonyms.json
COPY run.sh /app/run.sh
RUN chmod +x /app/run.sh

EXPOSE 8099 8098
CMD ["/app/run.sh"]
