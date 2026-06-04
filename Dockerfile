FROM python:3.12-slim

WORKDIR /app

# Deps first for layer caching.
COPY bot/requirements.txt /app/bot/requirements.txt
RUN pip install --no-cache-dir -r /app/bot/requirements.txt

COPY bot /app/bot

# Unbuffered so logs stream to `docker compose logs`.
ENV PYTHONUNBUFFERED=1

CMD ["python", "-m", "bot.main"]
