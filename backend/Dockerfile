FROM python:3.13-slim
WORKDIR /app/backend
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CAIRN_WIDGET_DIST=/app/widget/dist \
    UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PATH=/app/backend/.venv/bin:$PATH
RUN pip install --no-cache-dir uv
# Dependencies first, from the lockfile, so a code change does not reinstall them.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY backend/cairn cairn
RUN uv sync --frozen --no-dev --no-cache
COPY widget/dist /app/widget/dist
RUN useradd --system --create-home cairn && chown cairn /app/backend
USER cairn
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=3s --start-period=40s --retries=12 \
  CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/readyz', timeout=2)"
# The demo company is created only when CAIRN_SEED_DEMO=true.
CMD ["sh", "-c", "cairn db migrate && cairn seed --if-enabled && exec cairn serve"]
