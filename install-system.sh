#!/bin/sh
set -eu
cd "$(dirname "$0")"

if [ "$(id -u)" != 0 ]; then
    printf '%s\n' "Ejecuta primero ./build.sh y después sudo ./install-system.sh." >&2
    exit 1
fi
test -f build/libsane-r10.so.1
test -d /usr/lib/sane
install -d -m 0755 /usr/local/libexec/canon-r10 /etc/sane.d/dll.d
install -m 0755 r10-sane-worker /usr/local/libexec/canon-r10/
install -m 0644 r10scan.py r10probe.py r10decode.py /usr/local/libexec/canon-r10/
install -m 0755 build/libsane-r10.so.1 /usr/lib/sane/libsane-r10.so.1
install -m 0644 build/config/dll.conf /etc/sane.d/dll.d/canon-r10
