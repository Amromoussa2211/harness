# Container for the QA harness UI.
#
# The app needs three things at runtime: Python, Node (for the Playwright target
# project) and a real Chrome, because the intake and the execution stage drive a
# browser. That is why the image is a few hundred megabytes and why a 512 MB
# instance will not hold it.
#
#   docker build -t qa-harness-ui .
#   docker run --rm -p 8765:8765 -e OPENROUTER_API_KEY=... qa-harness-ui
#
# PORT is honoured so a platform can choose it (Hugging Face Spaces wants 7860).

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    NODE_MAJOR=20 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        curl ca-certificates gnupg git \
    && curl -fsSL https://deb.nodesource.com/setup_${NODE_MAJOR}.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir pyyaml

COPY ui/workspace/package.json ui/workspace/
RUN cd ui/workspace && npm install --omit=dev

# Chrome plus the system libraries Playwright needs, installed once into the image.
RUN cd ui/workspace && npx playwright install --with-deps chromium

COPY . .

# The harness writes runs/, projects/ and shared-state/ next to itself; on a host
# with an ephemeral disk those are lost on restart unless a volume is mounted here.
VOLUME ["/app/runs", "/app/shared-state"]

ENV PORT=8765
EXPOSE 8765

CMD ["sh", "-c", "python3 ui/server.py --host 0.0.0.0 --port ${PORT}"]
