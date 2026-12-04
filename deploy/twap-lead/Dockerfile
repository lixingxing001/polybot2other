ARG PYTHON_BASE=python:3.12-slim-bookworm
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY src/polybot2other/tail_market.py src/polybot2other/copy_ledger.py src/polybot2other/copy_market.py src/polybot2other/split_direction.py src/polybot2other/split_feed.py src/polybot2other/split_ledger.py src/polybot2other/split_settings.py src/polybot2other/split_paper.py src/polybot2other/twap_feed.py src/polybot2other/twap_ledger.py src/polybot2other/twap_paper.py src/polybot2other/twap_lead.py ./src/polybot2other/
USER 10001:10001
CMD ["python", "-m", "polybot2other.twap_paper", "--lead", "--data-dir", "/twap-data", "--status-file", "/public/status.json"]
