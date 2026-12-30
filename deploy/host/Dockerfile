# syntax=docker/dockerfile:1.7
# Every Dapier service on a host: `python -m src.dapier.postgres.<service>`. One image, and
# compose.yml gives each service its own user, database role and secrets. x86-64 only.
#   docker build -f deploy/host/Dockerfile -t dapier-host:<commit> .
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2

# AWS's credential helper for IAM Roles Anywhere. The checksum is the one AWS publishes.
ADD --checksum=sha256:f11193c03ec71aec6f0f7523b734ba8d439f7c85dc09fa77011ea5e67ae33061 --chmod=0755 \
    https://rolesanywhere.amazonaws.com/releases/1.8.7/X86_64/Linux/Amzn2023/aws_signing_helper \
    /usr/local/bin/aws_signing_helper

WORKDIR /app
COPY deploy/host/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

# The render worker's file rules. Same commit as the source the render box was compared with.
ADD https://github.com/AI-Shipping-Labs/banner-generator.git#bbb0f8a4cf78bb429ebeb15d388a32633090b083:banner_generator \
    /app/banner_generator
COPY src/__init__.py src/__init__.py
COPY src/dapier src/dapier
COPY src/web src/web
COPY plugins plugins
COPY workflows workflows

# A new named volume takes its owner from here. See the user IDs in compose.yml.
RUN python -m compileall -q src plugins banner_generator \
    && install -d -o 10004 -g 10101 -m 0750 /run/dapier-rpc \
    && install -d -o 10006 -g 10102 -m 0750 /run/render

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 10001:10001
CMD ["python", "-c", "raise SystemExit('Name a service, see deploy/host/compose.yml')"]
