#!/bin/sh
set -eu
cd "$(dirname "$0")"
mkdir -p build/config
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -fPIC -shared \
  -Wl,-soname,libsane-r10.so.1 -o build/libsane-r10.so.1 r10.c
printf '%s\n' r10 > build/config/dll.conf
