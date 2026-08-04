FROM python:3.12-slim@sha256:090ba77e2958f6af52a5341f788b50b032dd4ca28377d2893dcf1ecbdfdfe203
WORKDIR /app
COPY pyproject.toml .
RUN pip install --no-cache-dir '.[enterprise]'
COPY backend ./backend
COPY migrations ./migrations
ENV PYTHONPATH=/app/backend
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8102"]
