FROM python:3.10-slim

WORKDIR /app

# Build context is this directory (patient-search is self-contained at build
# time). scripts/tcia_v2_bundle.py — the tcia-query-skill installer this
# image runs at container start — is bind-mounted in from a sibling
# tcia-query-skill checkout at runtime instead (see docker-compose.yml),
# since this image shouldn't need that checkout just to build.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY app.py config.py harvest.py ./
COPY templates/ templates/
COPY static/ static/
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

EXPOSE 5050

ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:5050", "--workers", "2", "app:app"]
