FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 BOT_DATA_DIR=/data
WORKDIR /app
COPY bot.py storage.py ./
CMD ["python", "-u", "bot.py"]
