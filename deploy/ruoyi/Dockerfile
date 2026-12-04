FROM python:3.13-slim AS upstream
COPY deploy/ruoyi/prepare.py /tmp/prepare.py
RUN python /tmp/prepare.py /opt/ruoyi
FROM python:3.13-slim
WORKDIR /opt/ruoyi
COPY --from=upstream /opt/ruoyi /opt/ruoyi
RUN apt-get update && apt-get install -y --no-install-recommends gcc libpq-dev && pip install --no-cache-dir -r requirements-pg.txt 'pwdlib[argon2]' aiosmtplib email-validator httpx && apt-get purge -y gcc && rm -rf /var/lib/apt/lists/*
COPY src /app/src
ENV PYTHONPATH=/app/src:/opt/ruoyi PYTHONUNBUFFERED=1
RUN useradd -m -u 10001 marketscout && mkdir /var/lib/marketscout-identity && chown marketscout /var/lib/marketscout-identity
WORKDIR /var/lib/marketscout-identity
USER marketscout
EXPOSE 9099
CMD ["uvicorn", "security.ruoyi.server:create_app", "--factory", "--host", "0.0.0.0", "--port", "9099", "--no-access-log"]
