FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

# Python wheels cover the runtime dependencies; avoid requiring Debian package
# mirrors during the image build so the project can start behind restricted networks.
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY skills ./skills
COPY scripts ./scripts
COPY models/evoharness-alert-qwen2.5-7b/Modelfile ./models/evoharness-alert-qwen2.5-7b/Modelfile

# Ensure data directory exists for volume mount target
RUN mkdir -p /app/data

HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/actuator/health')" || exit 1

EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
