FROM python:3.12-slim

WORKDIR /app

COPY vanormous/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY vanormous ./vanormous

ENV PORT=8080
EXPOSE 8080

CMD ["sh", "-c", "gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 120 vanormous.server:app"]
