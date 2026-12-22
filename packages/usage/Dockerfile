FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY schema.py repo2rlenv/usage/schema.py
COPY app.py store.py view.py packages/usage/
USER 1000
EXPOSE 7860
CMD ["python", "-m", "uvicorn", "packages.usage.app:create", "--factory", "--host", "0.0.0.0", "--port", "7860", "--workers", "1", "--no-access-log", "--no-proxy-headers", "--log-level", "critical", "--limit-concurrency", "32"]
