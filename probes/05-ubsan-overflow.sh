#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/ub.cpp" <<'EOF'
#include <climits>
#include <cstdio>
__attribute__((noinline)) int add1(int x) { return x + 1; }
int main() {
    std::printf("%d\n", add1(INT_MAX));
}
EOF
clang++ -std=c++20 -O1 -g -fsanitize=undefined "$d/ub.cpp" -o "$d/ub"
echo "--- Expect UBSan signed integer overflow ---"
"$d/ub" 2>&1 | head -n 10 || true
