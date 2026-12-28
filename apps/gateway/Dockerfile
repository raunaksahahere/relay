# Built from the repository root, because Lua scripts and presets are shared with apps/api.
FROM rust:1.98-slim-bookworm AS build
WORKDIR /src/apps/gateway
COPY apps/gateway/Cargo.toml apps/gateway/Cargo.lock ./
# Dependencies first, so changing the source does not rebuild them.
RUN mkdir src && echo 'fn main() {}' > src/main.rs && touch src/lib.rs \
  && cargo build --release --locked && rm -rf src
COPY apps/api/app/lua /src/apps/api/app/lua
COPY apps/api/app/presets.json /src/apps/api/app/presets.json
COPY apps/gateway/src src
RUN touch src/main.rs src/lib.rs && cargo build --release --locked

FROM gcr.io/distroless/cc-debian12:nonroot
COPY --from=build /src/apps/gateway/target/release/relay-gateway /relay-gateway
EXPOSE 8080 8081
HEALTHCHECK --interval=5s --timeout=4s --start-period=10s --retries=6 CMD ["/relay-gateway", "health"]
ENTRYPOINT ["/relay-gateway"]
