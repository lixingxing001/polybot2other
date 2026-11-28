ARG PYTHON_BASE=python:3.12-slim-bookworm
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY src/polybot2other/james_feed.py src/polybot2other/tail_market.py src/polybot2other/copy_ledger.py src/polybot2other/copy_market.py src/polybot2other/independent_event_feed.py src/polybot2other/independent_event_ledger.py src/polybot2other/independent_event_paper.py src/polybot2other/event_execution.py src/polybot2other/event_price_benchmark.py ./src/polybot2other/
USER 10001:10001
CMD ["python", "-m", "polybot2other.independent_event_paper", "--data-dir", "/event-data", "--status-file", "/public/status.json"]
