FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN pip install uv && uv sync --frozen --no-dev --no-install-project
COPY . .
ENV PATH="/app/.venv/bin:$PATH"
# Default: run the capture process (Telegram bot + HTTP API).
# docker-compose overrides this when another service needs a different CMD.
CMD ["python", "capture.py"]
