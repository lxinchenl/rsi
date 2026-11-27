FROM python:3.12-slim

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::https::Timeout=20 -o Acquire::Retries=1 update \
    && apt-get -o Acquire::https::Timeout=20 -o Acquire::Retries=1 install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --no-create-home rsi
COPY worker.py rsi_workspaces.py /opt/rsi/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 PYTHONUNBUFFERED=1 HOME=/tmp
USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["python", "-u", "/opt/rsi/worker.py"]
