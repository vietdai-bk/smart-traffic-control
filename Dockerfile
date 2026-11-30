# Một container cho host PaaS (Render…): build frontend rồi để backend FastAPI phục vụ luôn file tĩnh.
# Chạy local nhiều container thì dùng docker-compose.yml (backend + nginx) như cũ.
FROM node:20-alpine AS web
WORKDIR /web
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 TZ=Asia/Ho_Chi_Minh \
    STCS_FRONTEND_DIST=/app/static \
    STCS_DATABASE_URL=sqlite:////data/stcs.db \
    STCS_JWT_SECRET_FILE=/data/.jwt_secret \
    STCS_INITIAL_CREDENTIALS_FILE=/data/initial_credentials.txt
WORKDIR /app
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /data
COPY backend/app ./app
COPY backend/run.py .
COPY --from=web /web/dist ./static
EXPOSE 8010
# Render (và đa số PaaS) truyền cổng qua $PORT
CMD ["sh", "-c", "STCS_PORT=${PORT:-8010} exec python run.py"]
