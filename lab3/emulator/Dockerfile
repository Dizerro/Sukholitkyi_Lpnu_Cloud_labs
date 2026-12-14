FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY emulator.py config.example.toml ./

# Не від root
RUN useradd --create-home --uid 10001 emulator
USER emulator

ENTRYPOINT ["python", "emulator.py"]
CMD ["--config", "config.example.toml"]
