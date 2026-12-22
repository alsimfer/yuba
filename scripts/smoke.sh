#!/usr/bin/env bash
# Smoke test of an installed `yuba` command or standalone binary: scripts/smoke.sh <path-to-yuba>
set -euo pipefail

yuba=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
expected=$(sed -n 's/^version = "\(.*\)"$/\1/p' "$(dirname "$0")/../pyproject.toml")
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"

version=$("$yuba" --version)
if [ "$version" != "yuba $expected" ]; then
    echo "expected version $expected, got: $version" >&2
    exit 1
fi

mkdir tf
cat >tf/main.tf <<'TF'
resource "aws_vpc" "main" {
  cidr_block = "10.0.0.0/16"
}
resource "aws_subnet" "a" {
  vpc_id = aws_vpc.main.id
}
TF
"$yuba" diagram tf --deterministic --validate --no-recent -o diagram.html
"$yuba" diagram tf --check -o diagram.html
grep -q 'aws_subnet.a' diagram.html
echo "smoke test passed: $version"
