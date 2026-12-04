# LeVer – Solana development container (GitHub Codespaces)
#
# Everything below lives ONLY inside the cloud container image.
# Nothing is installed on the developer's local machine.
#
# Toolchain versions are defined ONCE, by the ARGs below. They are exported as
# environment variables, and scripts/verify_solana_env.sh and
# LeVer/core/solana_config.py read them from there, so changing a version
# here (then "Rebuild Container") is the only edit needed.
#
# Anchor 1.0.x + Solana 3.1.10 is the pairing the Anchor 1.0 release notes
# recommend. Rust is the host toolchain (anchor CLI, IDL build, host tests);
# on-chain programs are compiled by the Solana platform tools.
# Node 20 and Python 3.11 are added by Dev Container Features
# (see devcontainer.json), not here.
#
# Kani is not installed here yet; it is only needed for the lean/full modes.
#
# Ubuntu 24.04 (glibc 2.39) is required: `avm install` downloads Anchor's
# prebuilt CLI binary, which is linked against glibc 2.39 and does not run on
# Ubuntu 22.04 (glibc 2.35).

FROM mcr.microsoft.com/devcontainers/base:ubuntu-24.04

ARG RUST_VERSION=1.91.0
ARG SOLANA_VERSION=3.1.10
ARG ANCHOR_VERSION=1.0.3
# Anchor's install docs point AVM at this repository.
ARG ANCHOR_REPO=https://github.com/otter-sec/anchor

# Build dependencies required by Solana / Anchor / rust crates.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential \
        pkg-config \
        libssl-dev \
        libudev-dev \
        protobuf-compiler \
        llvm \
        clang \
        curl \
        ca-certificates \
        git \
    && rm -rf /var/lib/apt/lists/*

USER vscode
WORKDIR /home/vscode

# Toolchain locations are all under the container user's home.
ENV RUSTUP_HOME=/home/vscode/.rustup \
    CARGO_HOME=/home/vscode/.cargo
ENV PATH=/home/vscode/.cargo/bin:/home/vscode/.avm/bin:/home/vscode/.local/share/solana/install/active_release/bin:${PATH}

# Single source of truth for the rest of the repo (verify script, solana_config.py).
ENV RUST_VERSION=${RUST_VERSION} \
    SOLANA_VERSION=${SOLANA_VERSION} \
    ANCHOR_VERSION=${ANCHOR_VERSION}

# 1) Rust (pinned, minimal profile)
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
    | sh -s -- -y --default-toolchain ${RUST_VERSION} --profile minimal \
    && rustc --version && cargo --version

# 2) Solana CLI (pinned release from Anza)
RUN sh -c "$(curl -sSfL https://release.anza.xyz/v${SOLANA_VERSION}/install)" \
    && solana --version

# 3) Anchor via AVM, AVM built from the same release tag.
RUN cargo install --git ${ANCHOR_REPO} --tag v${ANCHOR_VERSION} avm --locked --force \
    && avm install ${ANCHOR_VERSION} \
    && avm use ${ANCHOR_VERSION} \
    && anchor --version

ENV RUST_BACKTRACE=1
