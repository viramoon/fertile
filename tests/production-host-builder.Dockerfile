# Build on Ubuntu. Extract only the target headers, startup objects and libraries
# from the oldest supported distribution. Never install its glibc into the host.
FROM debian:12@sha256:b67460dbc208490b4a9bc304fbf64bdbba683ac535343686e2fe5639eeffd9e6 AS abi
RUN apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        libc6-dev libssl-dev zlib1g-dev libstdc++-12-dev
RUN <<'EOF'
set -eu
target=/opt/fertile-abi
mkdir -p "$target/sysroot"
dpkg-query -W libc6 libc6-dev libssl-dev zlib1g-dev > "$target/packages.txt"
# Dereference absolute links such as libz.so and ld-linux-x86-64.so.2 in
# the source stage. Otherwise they could refer to Ubuntu during the link.
dpkg-query -L libc6 libc6-dev linux-libc-dev libssl3 libssl-dev zlib1g zlib1g-dev \
    libgcc-s1 libgcc-12-dev libstdc++6 libstdc++-12-dev > /tmp/paths
while read -r file; do
    case "$file" in
        /usr/include/*|/lib64/*|/lib/x86_64-linux-gnu/*|/usr/lib/x86_64-linux-gnu/*|/usr/lib/gcc/x86_64-linux-gnu/12/*)
            if [ -f "$file" ]; then echo "$file"; fi ;;
    esac
done < /tmp/paths | xargs cp -L --parents -t "$target/sysroot"
EOF

FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09
RUN apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update \
    && apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        build-essential pkg-config
# Keep the driver major in sync with the target libstdc++ headers.
RUN apt-get -o Acquire::Retries=5 install -y --no-install-recommends gcc-12 g++-12
COPY --from=abi /opt/fertile-abi/ /opt/fertile-abi/
# The caller opts in for native service, legacy and portable PostgreSQL builds
# only. Leave the Ubuntu toolchain and the Finance wheel environment unchanged.
RUN <<'EOF'
set -eu
mkdir /opt/fertile-abi/bin
cd /opt/fertile-abi/bin
cat > cc <<'WRAPPER'
#!/bin/sh
set -eu
root=/opt/fertile-abi/sysroot
arch=x86_64-linux-gnu
case "${0##*/}" in
    pkg-config)
        export PKG_CONFIG_SYSROOT_DIR="$root"
        export PKG_CONFIG_LIBDIR="$root/usr/lib/$arch/pkgconfig"
        export PKG_CONFIG_SYSTEM_INCLUDE_PATH="$root/usr/include"
        export PKG_CONFIG_SYSTEM_LIBRARY_PATH="$root/usr/lib/$arch"
        unset PKG_CONFIG_PATH
        exec /usr/bin/pkg-config "$@" ;;
    cc|gcc) compiler=gcc-12 ;;
    c++|g++)
        compiler=g++-12
        # GCC searches its own C++ headers outside --sysroot by default.
        set -- -nostdinc++ -isystem "$root/usr/include/c++/12" \
            -isystem "$root/usr/include/$arch/c++/12" \
            -isystem "$root/usr/include/c++/12/backward" "$@" ;;
esac
# --sysroot alone leaves Ubuntu startup objects ahead of the target.
# -B selects the target crt objects and libraries even when rustc uses lld.
exec "/usr/bin/$compiler" --sysroot="$root" -ffile-prefix-map="$root"= \
    -B"$root/usr/lib/gcc/$arch/12/" -B"$root/usr/lib/$arch/" -L"$root/lib/$arch" "$@"
WRAPPER
chmod 755 cc
for tool in gcc c++ g++ pkg-config; do ln -s cc "$tool"; done
EOF

# Probe both the header and link search paths before doing a full build.
RUN <<'EOF'
set -eu
export PATH="/opt/fertile-abi/bin:$PATH"
cd "$(mktemp -d)"
cat > probe.cc <<'CPP'
#include <iostream>
#include <openssl/ssl.h>
#include <zlib.h>
#if __GLIBC__ != 2 || __GLIBC_MINOR__ != 36 || _GLIBCXX_RELEASE != 12
#error unexpected ABI
#endif
int main() { std::cout << zlibVersion(); return TLS_method() == nullptr; }
CPP
c++ -Wl,-t probe.cc -o probe $(pkg-config --cflags --libs openssl zlib) > linked
for file in crti.o libc.so libssl.so libcrypto.so libz.so libstdc++.so; do
    grep '^/opt/fertile-abi/sysroot/' linked | grep -Fq "/$file"
done
./probe
if grep -aFq '/opt/fertile-abi' probe; then exit 1; fi
# A symbol introduced in glibc 2.38 must link only on the unwrapped host.
echo 'extern long __isoc23_strtol(const char *,char **,int);
int main(void) { return __isoc23_strtol("1", 0, 10); }' > newer.c
/usr/bin/gcc-12 newer.c -o host
if cc newer.c -o target 2> error; then exit 1; fi
grep -q '__isoc23_strtol' error
rm probe.cc probe linked newer.c host error
EOF
