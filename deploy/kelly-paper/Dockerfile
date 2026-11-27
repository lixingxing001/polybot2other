FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src POLYBOT2OTHER_ENV_FILE=/dev/null
WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir --disable-pip-version-check . 'py_clob_client_v2==1.0.1' \
    && groupadd --gid 10001 edgepulse \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin edgepulse
USER 10001:10001
CMD ["python", "-m", "polybot2other.kelly_paper", "--config", "/config/kelly.json", "--source", "/source", "--data-dir", "/kelly-data", "--port", "8799"]
