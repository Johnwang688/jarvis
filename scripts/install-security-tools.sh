#!/usr/bin/env bash
# Install the scanners the security-scan job uses, at pinned versions, into ~/.local/bin.
#
#   gitleaks     full-history secret scan        (binary, sha256 checked)
#   osv-scanner  lockfile vulnerability scan     (binary, sha256 checked)
#   semgrep      static analysis, explicit packs (PyPI, pinned, via uv tool or pipx)
#
# Safe to re-run: a tool already at the pinned version is left alone. A missing tool never
# fails the job; the scan records it as "skipped". To bump a version, change the pins below
# together with the sha256 from the project's published checksum file.
set -euo pipefail

GITLEAKS_VERSION="8.30.1"
GITLEAKS_SHA256="551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
GITLEAKS_URL="https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"

OSV_VERSION="2.7.1"
OSV_SHA256="fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8"
OSV_URL="https://github.com/google/osv-scanner/releases/download/v${OSV_VERSION}/osv-scanner_linux_amd64"

SEMGREP_VERSION="1.189.0"

BIN="${HOME}/.local/bin"
mkdir -p "$BIN"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

fetch() { # url dest
  curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --max-time 300 -o "$2" "$1"
}

check_sha() { # file expected
  local actual
  actual="$(sha256sum "$1" | cut -d' ' -f1)"
  if [ "$actual" != "$2" ]; then
    echo "checksum mismatch for $(basename "$1"): expected $2, got $actual" >&2
    exit 1
  fi
}

have_version() { # command version-substring
  command -v "$1" >/dev/null 2>&1 && "$1" --version 2>&1 | grep -qF "$2"
}

if have_version "$BIN/gitleaks" "$GITLEAKS_VERSION" || { [ -x "$BIN/gitleaks" ] && "$BIN/gitleaks" version 2>&1 | grep -qF "$GITLEAKS_VERSION"; }; then
  echo "gitleaks ${GITLEAKS_VERSION}: already installed"
else
  fetch "$GITLEAKS_URL" "$WORK/gitleaks.tar.gz"
  check_sha "$WORK/gitleaks.tar.gz" "$GITLEAKS_SHA256"
  mkdir "$WORK/gitleaks"
  tar -xzf "$WORK/gitleaks.tar.gz" -C "$WORK/gitleaks" gitleaks
  install -m 0755 "$WORK/gitleaks/gitleaks" "$BIN/gitleaks"
  echo "gitleaks ${GITLEAKS_VERSION}: installed"
fi

if have_version "$BIN/osv-scanner" "$OSV_VERSION"; then
  echo "osv-scanner ${OSV_VERSION}: already installed"
else
  fetch "$OSV_URL" "$WORK/osv-scanner"
  check_sha "$WORK/osv-scanner" "$OSV_SHA256"
  install -m 0755 "$WORK/osv-scanner" "$BIN/osv-scanner"
  echo "osv-scanner ${OSV_VERSION}: installed"
fi

if have_version "$BIN/semgrep" "$SEMGREP_VERSION"; then
  echo "semgrep ${SEMGREP_VERSION}: already installed"
elif command -v uv >/dev/null 2>&1; then
  uv tool install --force "semgrep==${SEMGREP_VERSION}"
  echo "semgrep ${SEMGREP_VERSION}: installed with uv"
elif command -v pipx >/dev/null 2>&1; then
  pipx install --force "semgrep==${SEMGREP_VERSION}"
  echo "semgrep ${SEMGREP_VERSION}: installed with pipx"
else
  echo "semgrep: neither uv nor pipx found; the scan will record semgrep as skipped" >&2
fi

echo "done. Tools live in ${BIN}; semgrep runs with --metrics=off from the job."
