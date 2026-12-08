FROM python:3.10-slim

WORKDIR /app

# Build context is this directory (patient-search is self-contained at build
# time). scripts/tcia_v2_bundle.py — the tcia-query-skill installer this
# image runs at container start — is bind-mounted in from a sibling
# tcia-query-skill checkout at runtime instead (see docker-compose.yml),
# since this image shouldn't need that checkout just to build.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY app.py config.py harvest.py refresh.py scheduler.py gunicorn.conf.py ./
COPY templates/ templates/
COPY static/ static/
COPY docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

# Where docker-compose.yml mounts the tcia-query-skill installer.
ENV BUNDLE_INSTALLER=/app/tcia_v2_bundle.py

EXPOSE 5050

ENTRYPOINT ["./docker-entrypoint.sh"]
# gunicorn.conf.py (auto-loaded) also starts the daily refresh scheduler.
CMD ["gunicorn", "--bind", "0.0.0.0:5050", "--workers", "2", "app:app"]
