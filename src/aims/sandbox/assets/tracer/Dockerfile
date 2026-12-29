FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN apt-get update \
 && apt-get install -y --no-install-recommends bpftrace bpftool \
 && rm -rf /var/lib/apt/lists/*
ENV BPFTRACE_PERF_RB_PAGES=16384
COPY trace.bt /aims/trace.bt
CMD ["sleep", "infinity"]
