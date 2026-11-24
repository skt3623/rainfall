FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Create a non-root user
RUN useradd --create-home --shell /bin/bash botuser

# Install dependencies first to leverage Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the bot entry point and cogs
COPY rainfall.py .
COPY cogs/ ./cogs/

# Allow botuser to write local SQLite/JSON state files
RUN mkdir -p /app/data && chown -R botuser:botuser /app
USER botuser

CMD ["python", "rainfall.py"]