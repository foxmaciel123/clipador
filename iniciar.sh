#!/bin/sh
# Sobe o painel dentro do container. O docker-compose baixa o codigo e chama este script.
set -e
cd /app
if [ ! -x /venv/bin/python ]; then
  python -m venv /venv
fi
/venv/bin/pip install --no-cache-dir -q --disable-pip-version-check -r requirements.txt
# o YouTube muda com frequencia: o baixador e atualizado a cada inicio
/venv/bin/pip install --no-cache-dir -q --disable-pip-version-check -U "yt-dlp[default]" || true
export PATH="/venv/bin:$PATH"
exec /venv/bin/uvicorn painel:app --host 0.0.0.0 --port 8080
