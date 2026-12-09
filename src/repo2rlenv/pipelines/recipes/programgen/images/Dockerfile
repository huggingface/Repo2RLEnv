# Adapted from LegoX/ProgramGen, Apache-2.0; see ../provenance.md.
# A public, locally buildable toolchain for generated ProgramBench tasks.
# Build from the repository root:
# docker build -t programgen-toolchain:local -f tools/images/Dockerfile .
FROM ubuntu:22.04
ARG DEBIAN_FRONTEND=noninteractive
ARG NODE_VERSION=20.20.2
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates curl wget git coreutils file procps tmux asciinema less \
    build-essential pkg-config cmake meson ninja-build autoconf automake \
    libtool bison flex gettext patchelf unzip zip xz-utils \
    python3 python3-pip python3-venv rustc cargo golang-go \
    libssl-dev zlib1g-dev libffi-dev \
    && rm -rf /var/lib/apt/lists/*
RUN curl --retry 4 -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
    && curl --retry 4 -fsSLO "https://nodejs.org/dist/v${NODE_VERSION}/SHASUMS256.txt" \
    && grep " node-v${NODE_VERSION}-linux-x64.tar.xz$" SHASUMS256.txt | sha256sum -c - \
    && tar -xJf "node-v${NODE_VERSION}-linux-x64.tar.xz" -C /usr/local --strip-components=1 \
    && rm "node-v${NODE_VERSION}-linux-x64.tar.xz" SHASUMS256.txt
RUN python3 -m pip install --no-cache-dir \
    'pytest==9.1.1' 'PyYAML>=6' 'packaging>=23' pillow \
    && ln -sf /usr/bin/python3 /usr/local/bin/python
WORKDIR /workspace
