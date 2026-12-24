FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY airanis_harness ./airanis_harness
COPY airanis_mcp ./airanis_mcp
COPY examples ./examples
COPY LICENSE NOTICE ./

# Mount your harness.toml at /app/harness.toml and your own extensions anywhere listed in [extensions] path.
ENV AIRANIS_HOST=0.0.0.0
EXPOSE 8760
# The version of a published image (its tag), said by /health; empty when built from source.
ARG AIRANIS_VERSION=""
ENV AIRANIS_VERSION=$AIRANIS_VERSION
CMD ["python", "-m", "airanis_harness"]
