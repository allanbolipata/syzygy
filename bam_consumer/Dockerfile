# Syzygy ACELA BAM-registry consumer image (Shape A, BAM_REGISTRY_TICKETS.md C4).
#
# A standalone service, distinct from the smile-listener image: it
# consumes ACELA's bam-registry live feed on the EXTERNAL docker network
# `acela-bus` (user/password auth — not SMILE's cert setup) and POSTs
# each message to the app's /v1/ingest/nats endpoint. It imports only
# nats-py + httpx (no Django, no smile_client), so the image is small
# and the module imports cleanly in the test suite (see
# tests/test_bam_consumer.py).
FROM python:3.14-slim

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY consumer.py /app/consumer.py

CMD ["python", "/app/consumer.py"]