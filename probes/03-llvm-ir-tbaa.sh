#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/tbaa.cpp" <<'EOF'
extern "C" int tbaa_demo(int* a, float* b) {
    *a = 1;
    *b = 2.0f;
    return *a; // strict aliasing lets LLVM fold return to constant 1
}
EOF
clang++ -std=c++20 -O2 -S -emit-llvm "$d/tbaa.cpp" -o "$d/tbaa.ll"
grep -A 12 "define.*@tbaa_demo" "$d/tbaa.ll"
