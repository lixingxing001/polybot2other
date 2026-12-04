# Reuse the same public CLOB reader and matching library as the source campaign.
ARG KELLY_RUNTIME=edgepulse:kelly-paper-v1
FROM ${KELLY_RUNTIME}
COPY src/polybot2other/split_settings.py src/polybot2other/paper_kelly_observer.py /app/src/polybot2other/
COPY src/polybot2other/kelly_price_control.py src/polybot2other/kelly_observer_quotes.py src/polybot2other/kelly_model.py /app/src/polybot2other/
CMD ["python", "-m", "polybot2other.paper_kelly_observer"]
