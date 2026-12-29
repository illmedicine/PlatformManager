# Platform Manager: standard-library Python, no packages to install.
FROM python:3.13-slim

# tzdata gives the daily sync its time zone database on slim images
RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 ppm \
 && mkdir -p /data && chown ppm /data

WORKDIR /app
COPY --chown=ppm . /app

# A hosted copy listens on all addresses, so sign-in (Microsoft Entra) must be on: the server refuses to start otherwise.
# Configuration comes from the environment (PPM_CONFIG_JSON) or a mounted config/powerplatform.json; the client secret from PPM_CLIENT_SECRET.
ENV PPM_HOST=0.0.0.0 \
    PORT=8080 \
    PPM_DATA_DIR=/data \
    PYTHONUNBUFFERED=1

USER ppm
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/healthz',timeout=4)" || exit 1
CMD ["python", "tools/server.py"]
