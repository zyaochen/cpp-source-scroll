#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/layout.cpp" <<'EOF'
#include <cstdint>
struct Base {
    virtual ~Base() = default;
    uint8_t tag;
    uint64_t value;
    uint8_t tail;
};
Base b;
EOF
clang++ -std=c++20 -Xclang -fdump-record-layouts -fsyntax-only "$d/layout.cpp" 2>&1 | grep -A 14 "0 | struct Base" | head -n 16
