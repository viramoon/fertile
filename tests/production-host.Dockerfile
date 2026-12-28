ARG base
FROM ${base}
ARG mode
ENV container=docker
RUN export DEBIAN_FRONTEND=noninteractive \
    && apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
      systemd dbus procps ca-certificates util-linux openssl \
    && if [ "$mode" = offline ] || [ "$mode" = observe ]; then \
      apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        curl zstd iproute2 libstdc++6 libgcc-s1 zlib1g rclone python3 python3-cryptography \
        dbus-user-session libpam-systemd gcc libc6-dev xvfb xauth x11-utils unzip \
        libxi6 libxrender1 libxtst6 libxext6 libfontconfig1 fonts-liberation libnss3 \
        libxrandr2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libgbm1 libgl1 \
        $(if grep -q '^ID=ubuntu' /etc/os-release; then echo libgtk-3-0t64 libasound2t64; else echo libgtk-3-0 libasound2; fi); fi \
    && mkdir /opt/drill \
    && if [ "$mode" = offline ]; then \
      cd /opt/drill && apt-get -o Acquire::Retries=5 download caddy \
        && dpkg-deb -x caddy_*.deb package; fi \
    && apt-get clean
STOPSIGNAL SIGRTMIN+3
