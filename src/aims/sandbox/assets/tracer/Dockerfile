FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
RUN apt-get update \
 && apt-get install -y --no-install-recommends bpftrace bpftool \
 && rm -rf /var/lib/apt/lists/*
ENV BPFTRACE_PERF_RB_PAGES=16384
COPY trace.bt /aims/trace.bt
CMD ["sleep", "infinity"]
