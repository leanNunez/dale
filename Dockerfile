# The Dale host image (design §9, DD44): the built page, the locked Python environment and
# nothing else. No source tree is needed at runtime. Every base is pinned by digest.
FROM node:24.22.2-slim@sha256:01d566e8d94d8c619591d78652babfccd3c6992a3dffa9ed5ab39e11cf6c70e9 AS page
WORKDIR /app/apps/web
COPY apps/web/package.json apps/web/package-lock.json apps/web/.npmrc ./
RUN npm ci --ignore-scripts
COPY apps/web ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.12.17@sha256:10787c682e4184e4f290de1171fd4703dc63de99221f10fe1c99002ce7fa9acc AS uv

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS python
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-editable --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
RUN groupadd --gid 10001 dale \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin dale
WORKDIR /app
COPY --from=python /app/.venv /app/.venv
COPY --from=page /app/apps/web/dist /app/page
COPY pyproject.toml ./
COPY migrations ./migrations
COPY db/roles.sql ./db/roles.sql
ENV PATH=/app/.venv/bin:$PATH
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENV DALE_WEB_PAGE_DIR=/app/page
USER 10001:10001
CMD ["python", "-m", "dale.apps.web"]
