#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/uaf.cpp" <<'EOF'
#include <cstdio>
int main() {
    int* p = new int(42);
    delete p;
    volatile int v = *p; // intentional UAF for ASan probe
    std::printf("%d\n", v);
}
EOF
clang++ -std=c++20 -O1 -g -fsanitize=address "$d/uaf.cpp" -o "$d/uaf"
echo "--- Expect AddressSanitizer heap-use-after-free ---"
"$d/uaf" 2>&1 | head -n 15 || true
