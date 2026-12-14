FROM python:3.12-slim
RUN useradd --create-home --uid 1000 app && mkdir -p /data && chown app:app /data
WORKDIR /app
COPY server.py routes.py http_pool.py dfw_flow.py owners.py satellites.py nearby_airports.json world_airports.json .
COPY static ./static
# Multi-location web service (compose.web.yaml runs `python gateway.py`; the default CMD is still single-home)
COPY gateway.py .
COPY gateway_static ./gateway_static
USER app
EXPOSE 8080
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"
CMD ["python", "server.py"]
