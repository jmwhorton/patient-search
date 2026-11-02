FROM python:3.10-slim

WORKDIR /app

# Build context is the repo root (see docker-compose.yml) so this can reach
# scripts/tcia_v2_bundle.py, the skill's own release-bundle installer.
COPY patient-search/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt gunicorn

COPY scripts/tcia_v2_bundle.py .
COPY patient-search/app.py patient-search/config.py patient-search/harvest.py ./
COPY patient-search/templates/ templates/
COPY patient-search/static/ static/
COPY patient-search/docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh

EXPOSE 5050

ENTRYPOINT ["./docker-entrypoint.sh"]
CMD ["gunicorn", "--bind", "0.0.0.0:5050", "--workers", "2", "app:app"]
