ARG PYTHON_BASE=python:3.12-slim-bookworm
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY src/polybot2other/tail_market.py src/polybot2other/tail_ledger.py src/polybot2other/tail_paper.py src/polybot2other/tail_month_market.py src/polybot2other/tail_month_ledger.py src/polybot2other/tail_month_paper.py ./src/polybot2other/
USER 10001:10001
CMD ["python", "-m", "polybot2other.tail_month_paper", "--data-dir", "/monthly-data"]
