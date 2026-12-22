ARG base
FROM ${base}
ARG mode
ENV container=docker
RUN export DEBIAN_FRONTEND=noninteractive \
    && apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
      systemd dbus procps ca-certificates util-linux openssl \
    && if [ "$mode" = offline ]; then \
      apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        curl zstd libstdc++6 libgcc-s1 zlib1g rclone python3 python3-cryptography \
        dbus-user-session libpam-systemd; fi \
    && mkdir /opt/drill \
    && apt-get clean
STOPSIGNAL SIGRTMIN+3
