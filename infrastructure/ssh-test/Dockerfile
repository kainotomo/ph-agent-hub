# =============================================================================
# Development/test only — disposable SSH target for remote-workspace tests.
# Never build or ship this in production.
# =============================================================================
ARG BASE_IMAGE=debian:bookworm-slim
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        diffutils \
        git \
        iproute2 \
        netcat-openbsd \
        openssh-server \
        procps \
        python3 \
    && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 22
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
