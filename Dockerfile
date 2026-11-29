FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY storage.py broadcaster.py web_ui.py bot.py ./

EXPOSE 8000

# Persist session files and groups.json in /data (mount a volume at /data in cloud)
ENV DATA_DIR=/data
RUN mkdir -p /data

CMD ["python", "bot.py"]
