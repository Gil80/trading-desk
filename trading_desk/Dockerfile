FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TRADINGAGENTS_NO_UPDATE_CHECK=1

# TradingAgents v0.7.1, pinned by commit: the last release of the analyst/debate/trader/risk pipeline.
# v1.0+ is a different product (a general research terminal), so never bump past 0.7.x.
RUN pip install --no-cache-dir \
    https://github.com/TauricResearch/TradingAgents/archive/c4544913a14ed3df5f1ed7b9e8483270ce20682a.tar.gz

COPY app.py /app/app.py
WORKDIR /app
CMD ["python", "/app/app.py"]
