# Builds the command-line program without a Rust toolchain on the host. Used by ./relay:
#   docker build -f apps/cli/Dockerfile --output .relay .
FROM rust:1.98-alpine AS build
RUN apk add --no-cache musl-dev
WORKDIR /src/apps/cli
COPY apps/cli/Cargo.toml apps/cli/Cargo.lock ./
RUN mkdir src && echo 'fn main() {}' > src/main.rs && cargo build --release --locked && rm -rf src
COPY apps/cli/src src
RUN touch src/main.rs && cargo build --release --locked

FROM scratch
COPY --from=build /src/apps/cli/target/release/relay /relay
