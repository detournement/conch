# Build with docker build - < tools/benchmark.Dockerfile (no local build context).
FROM python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
ARG TARGETARCH
RUN apk add --no-cache nodejs npm libstdc++ git curl \
    && npm install --global --ignore-scripts --no-audit --no-fund @earendil-works/pi-coding-agent@1.11.0 \
    && case "$TARGETARCH" in \
      arm64) arch=arm64; sha=2dddc70986f1a634011e77038e20aaafa9eaea995ab0bef88c57f743efef5960 ;; \
      amd64) arch=x64; sha=6f4db3744f008082cd5ca764257ce8521ae4222e7965c06137037d94a8630132 ;; \
      *) exit 1 ;; esac \
    && curl -fsSL "https://github.com/can1357/oh-my-pi/releases/download/v19.8.14/omp-linux-musl-$arch" -o /usr/local/bin/omp \
    && echo "$sha  /usr/local/bin/omp" | sha256sum -c - && chmod 755 /usr/local/bin/omp
# Override both build args to compare a newer public Conch commit on the same tasks.
ARG CONCH_REVISION=06a4adcd5dee14c2576da54ffb44ceccfb0100e7
ARG CONCH_SHA256=d8d000aa0463f9d3c0beff8bdcdc6baa87075548c13a7efe3a2cbe179d8b59b7
LABEL conch.revision=$CONCH_REVISION
RUN echo "$CONCH_REVISION" | grep -Eq '^[a-f0-9]{40}$' && echo "$CONCH_SHA256" | grep -Eq '^[a-f0-9]{64}$' \
    && curl -fsSL "https://codeload.github.com/detournement/conch/tar.gz/$CONCH_REVISION" -o /tmp/conch.tar.gz \
    && echo "$CONCH_SHA256  /tmp/conch.tar.gz" | sha256sum -c - \
    && pip install --no-cache-dir /tmp/conch.tar.gz && rm /tmp/conch.tar.gz
ENV HOME=/tmp/home PI_CODING_AGENT_DIR=/tmp/home/agent PI_OFFLINE=1 PI_TELEMETRY=0
USER 65534:65534
WORKDIR /tmp
