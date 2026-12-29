FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 postgresql-16 postgresql-client-16 postgresql-contrib libssl3t64 ca-certificates tar && rm -rf /var/lib/apt/lists/*
USER postgres
