FROM python:3.10-slim

# Install FFmpeg and fonts for video text overlays
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

RUN mkdir -p /tmp/graceway-videos

EXPOSE 10000

# Allow sufficient time for video rendering
CMD ["gunicorn", "--workers", "1", "--threads", "2", "--timeout", "600", "--bind", "0.0.0.0:10000", "app:app"]
