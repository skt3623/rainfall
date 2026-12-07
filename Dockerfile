FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN useradd --create-home --shell /bin/bash botuser

COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

COPY rainfall.py .
COPY cogs/ ./cogs/

RUN mkdir -p /app/guild_configs /app/user_configs && chown -R botuser:botuser /app
USER botuser

CMD ["python", "rainfall.py"]
