FROM alpine:3.25@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc AS build
RUN apk add --no-cache gcc linux-headers musl-dev
COPY exec.c sample.c snap.c /src/
RUN gcc -static -Os -s -Wall -Wextra -Werror -o /aims-exec /src/exec.c \
 && gcc -static -O2 -s -Wall -Wextra -Werror -o /aims-sample /src/sample.c \
 && gcc -static -Os -s -Wall -Wextra -Werror -o /aims-snap /src/snap.c

FROM busybox:1.38-musl@sha256:d08c8fa1bd2ff48a2e28bab531d5076edf66eed42730a526557206210ebe529c
COPY --from=build /aims-exec /aims-sample /aims/
COPY --from=build /aims-snap /reader/aims-snap
RUN cp /bin/busybox /aims/busybox
