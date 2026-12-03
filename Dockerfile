FROM python:3.12-alpine

ARG APP_UID=1000
ARG APP_GID=1000

RUN addgroup -S -g "${APP_GID}" sj_switchsave \
    && adduser -S -D -H -u "${APP_UID}" -G sj_switchsave sj_switchsave \
    && mkdir -p /data \
    && chown sj_switchsave:sj_switchsave /data

WORKDIR /app
COPY LICENSE requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY sj_switchsave/ /app/sj_switchsave/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER sj_switchsave:sj_switchsave
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "from sj_switchsave.health import check; check()"]

CMD ["python", "-m", "sj_switchsave", "serve", "--host", "0.0.0.0", "--port", "8765"]
