FROM node:20-bookworm-slim AS nodebin
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client ca-certificates ffmpeg libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=nodebin /usr/local/bin/node /usr/local/bin/node
COPY --from=nodebin /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py seed.py start.py tiktok_bot.py tasks_bot.py ./
COPY wa-bridge/ ./wa-bridge/
RUN cd wa-bridge && npm install --omit=dev --no-audit --no-fund
CMD ["python", "-u", "start.py"]
