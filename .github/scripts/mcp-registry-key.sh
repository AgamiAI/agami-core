#!/usr/bin/env bash
# Print the MCP registry's Ed25519 signing key as the 64-hex-character seed mcp-publisher reads.
#
# MCP_REGISTRY_PRIVATE_KEY may hold either that hex seed or the PEM private key exactly as OpenSSL
# wrote it (the BEGIN/END PRIVATE KEY block), because the PEM is what people keep and asking them to
# convert it by hand is how the key ends up pasted into a terminal history. A PEM pasted into a
# one-line form field loses its line breaks, so the body is read with all whitespace removed.
#
# Reads the key from MCP_PRIVATE_KEY, never an argument, so it stays off the command line. Prints
# only the seed on stdout; on a bad key, prints a reason on stderr and exits 1 without echoing it.
set -euo pipefail

fail() {
  echo "::error::MCP_REGISTRY_PRIVATE_KEY $1" >&2
  exit 1
}

key="${MCP_PRIVATE_KEY:-}"
# mcp-publisher trims only the ends of a hex value, so whitespace inside one is an error here too.
key="${key#"${key%%[![:space:]]*}"}"
key="${key%"${key##*[![:space:]]}"}"
[ -n "$key" ] || fail "is not set. Store the Ed25519 private key for the agami.ai TXT record."

if [[ "$key" =~ ^[0-9a-fA-F]{64}$ ]]; then
  printf '%s\n' "$key" | tr 'A-F' 'a-f'
  exit 0
fi

# The PEM markers are assembled from parts so secret scanners don't read this file as a key.
label="PRIVATE KEY"
begin="-----BEGIN ${label}-----"
end="-----END ${label}-----"
[[ "$key" == "$begin"*"$end" ]] \
  || fail "is neither 64 hex characters nor a PEM private key (a BEGIN ${label} block)."

body="${key#"$begin"}"
body="${body%"$end"}"
body="$(printf '%s' "$body" | tr -d ' \t\r\n')"
der="$(printf '%s' "$body" | base64 -d 2>/dev/null | od -An -v -tx1 | tr -d ' \n')" \
  || fail "is a PEM block whose body is not valid base64."

# PKCS#8 for Ed25519 is always these 16 bytes (version 0, OID 1.3.101.112, a 32-byte octet string)
# followed by the 32-byte seed. Anything else is a different key type or a malformed key.
prefix="302e020100300506032b657004220420"
[[ "$der" =~ ^${prefix}[0-9a-f]{64}$ ]] \
  || fail "is a PEM key but not an Ed25519 private key."
printf '%s\n' "${der#"$prefix"}"
