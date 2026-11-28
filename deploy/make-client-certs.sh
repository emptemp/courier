#!/usr/bin/env bash
# Creates a private CA and one client certificate per device, for the nginx
# client-certificate setup in README.md ("Public access through nginx with client certificates").
#
#   deploy/make-client-certs.sh macbook iphone
#   OUT=/some/dir deploy/make-client-certs.sh iphone
#
# Writes into $OUT (default: ~/courier-certs): ca.crt, ca.key, and <device>.p12 per device name.
# Run this on a trusted computer, not on the vserver. Keep ca.key offline: whoever holds it
# can sign new device certificates.
# Set P12_PASS to skip the password prompt (for scripted runs only).
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "usage: $0 <device> [device ...]   e.g. $0 macbook iphone" >&2
  exit 1
fi

OUT="${OUT:-$HOME/courier-certs}"
mkdir -p "$OUT"
cd "$OUT"
umask 077   # keys are readable by you only

# OpenSSL 3 writes .p12 files that macOS/iOS may refuse to import unless -legacy is given.
# LibreSSL (macOS's /usr/bin/openssl) does not have the flag, so it is added only when listed.
help_text="$(openssl pkcs12 -help 2>&1 || true)"
P12_LEGACY=""
case "$help_text" in *-legacy*) P12_LEGACY="-legacy" ;; esac

P12_PASS_ARG=""
if [ -n "${P12_PASS:-}" ]; then P12_PASS_ARG="-passout env:P12_PASS"; fi

if [ ! -f ca.key ]; then
  openssl ecparam -name prime256v1 -genkey -noout -out ca.key
  openssl req -x509 -new -key ca.key -days 3650 -subj "/CN=courier CA" \
    -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -out ca.crt
  echo "created CA: $OUT/ca.crt (public) and $OUT/ca.key (keep offline)"
fi

for dev in "$@"; do
  if [[ ! "$dev" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "device name must be lowercase letters, digits and dashes: $dev" >&2
    exit 1
  fi
  if [ -e "$dev.p12" ]; then
    echo "$dev.p12 already exists, skipping (delete it first to issue a new one)" >&2
    continue
  fi
  openssl ecparam -name prime256v1 -genkey -noout -out "$dev.key"
  openssl req -new -key "$dev.key" -subj "/CN=$dev" -out "$dev.csr"
  printf 'basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=clientAuth\n' > "$dev.ext"
  openssl x509 -req -in "$dev.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
    -days 825 -extfile "$dev.ext" -out "$dev.crt"
  # shellcheck disable=SC2086  # P12_LEGACY and P12_PASS_ARG are deliberately unquoted: they may be empty
  openssl pkcs12 -export $P12_LEGACY $P12_PASS_ARG -inkey "$dev.key" -in "$dev.crt" \
    -certfile ca.crt -name "courier $dev" -out "$dev.p12"
  rm -f "$dev.csr" "$dev.ext" "$dev.key"   # the key now lives inside the .p12 only
  echo "wrote $OUT/$dev.p12"
done

echo "done. Copy ca.crt to the vserver. Keep ca.key offline."
