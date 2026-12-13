FROM python:3.13-slim
RUN useradd --create-home --uid 10001 bizbot \
 && python -m venv /opt/venv && chown -R bizbot:bizbot /opt/venv
# the app's own environment is owned by the app user, so approved self-installs work
# without root, and can never touch the system Python
ENV PATH=/opt/venv/bin:$PATH BIZBOT_DATA=/data
WORKDIR /app
COPY requirements.txt .
USER bizbot
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=bizbot:bizbot bizbot/ bizbot/
COPY --chown=bizbot:bizbot web/ web/
COPY --chown=bizbot:bizbot scripts/ scripts/
EXPOSE 8000
CMD ["uvicorn", "bizbot.app:app", "--host", "0.0.0.0", "--port", "8000"]
