FROM python:3.13-slim
RUN useradd --create-home --uid 10001 bizbot
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bizbot/ bizbot/
COPY web/ web/
COPY scripts/ scripts/
USER bizbot
ENV BIZBOT_DATA=/data
EXPOSE 8000
CMD ["uvicorn", "bizbot.app:app", "--host", "0.0.0.0", "--port", "8000"]
