ARG PYTHON_BASE=python:3.12-slim-bookworm
FROM ${PYTHON_BASE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY src/polybot2other/tail_market.py src/polybot2other/copy_market.py src/polybot2other/copy_ledger.py src/polybot2other/copy_paper.py src/polybot2other/copy_paper_settings.py ./src/polybot2other/
USER 10001:10001
CMD ["python","-m","polybot2other.copy_paper","--data-dir","/copy-data"]
