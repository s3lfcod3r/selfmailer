# Basis-Images per Digest festgenagelt (Durchsicht 2026-10-24): ein Tag wie
# "3.13-slim" zeigt jede Woche auf ein anderes Image - gebaut wurde dann, was
# gerade da war. Mit Digest baut jeder Lauf dasselbe; Updates schlaegt
# Dependabot (docker) als PR vor und sie laufen durch CI + Image-Scan.
# --- Stage 1: Frontend bauen ---
FROM node:24-alpine@sha256:06d7adf3e0ef61a13f1d28682726366f97a15aa1888c934d3ecec86c33918b53 AS frontend
WORKDIR /fe
COPY frontend/package*.json ./
# Nur npm ci: der frueher angehaengte "|| npm install"-Fallback hat bei einem
# kaputten Lockfile leise andere Versionen gezogen (Befund 19). Jetzt soll der
# Build fehlschlagen, damit das Lockfile gilt, das auditiert wurde.
RUN npm ci
COPY frontend/ ./
RUN npm run build

# --- Stage 2: Backend + gebautes Frontend ---
# Digest aktualisiert 2026-12-21 (Image-Scan: glibc/openssl-Patch-Updates in
# Debian 13 stecken erst in neueren Slim-Releases). Dependabot pfaegt das weiter.
FROM python:3.13-slim@sha256:493c6c74ffc9a9c235ac232846b1fef2820e08dcdf3ac3218b31a9ca074ff66d AS runtime
# OS-Pakete auf den aktuellen Debian-13-Patch-Stand bringen (Image-Scan-Befund
# 2026-12-21): glibc, openssl u.a. HIGH-Fixes. Listen danach loeschen, damit
# das Image klein bleibt und der Scan keine Paketquelle mehr sieht.
RUN apt-get update \
    && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONUNBUFFERED=1 SELFMAILER_DB_PATH=/data/selfmailer.db
COPY backend/requirements.lock ./
# pip danach wieder entfernen (seit 1.97.2): der laufende Container braucht
# keinen Paketmanager, und pip bringt eigene, mitgelieferte Bibliotheken mit
# (u. a. urllib3), die der Image-Scan als Luecken meldet, obwohl die App sie
# nie laedt.
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
    && python -m pip uninstall -y pip
COPY backend/ ./
COPY --from=frontend /fe/dist ./frontend/dist

# Non-Root-Betrieb: Unraid-freundliche IDs (nobody:users = 99:100). NUR /data
# gehoert dem Laufzeit-User (SQLite-DB, Backups). Der App-Code unter /app
# bleibt root-eigen und damit fuer den laufenden Prozess schreibgeschuetzt
# (seit 1.97.0; vorher chown -R auch auf /app) - eine Luecke im Code kann so
# den Code selbst nicht dauerhaft veraendern. Python legt dann keine
# __pycache__-Dateien unter /app an, das ist harmlos.
# Gruppe 100 ("users") existiert im Debian-Basisimage.
RUN useradd -u 99 -g 100 -M -s /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown -R 99:100 /data
ENV PYTHONDONTWRITEBYTECODE=1
USER appuser

VOLUME ["/data"]
# 8090 = HTTP (immer). 8443 = optionales HTTPS, nur aktiv mit
# SELFMAILER_TLS_CERT/SELFMAILER_TLS_KEY (siehe app/serve.py, docs/HTTPS.md).
EXPOSE 8090 8443

# Healthcheck ueber den /api/health-Endpoint (kein curl im slim-Image noetig).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8090/api/health', timeout=4).status==200 else 1)"]

# app.serve startet uvicorn mit Proxy-Header-Unterstuetzung und optional einem
# zweiten HTTPS-Listener. Ohne TLS-Variablen verhaelt es sich wie bisher
# (HTTP auf 8090), nur ohne "server: uvicorn"-Header.
CMD ["python", "-m", "app.serve"]
