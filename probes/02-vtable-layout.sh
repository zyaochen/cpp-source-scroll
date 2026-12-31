#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/vtable.cpp" <<'EOF'
struct Shape {
    virtual ~Shape() = default;
    virtual double area() const = 0;
};
struct Circle : Shape {
    double r = 1.0;
    double area() const override { return 3.14159 * r * r; }
};
Circle c;
EOF
clang++ -std=c++20 -Xclang -fdump-vtable-layouts -c "$d/vtable.cpp" -o "$d/vtable.o" 2>&1 | grep -A 16 "Vtable for 'Circle'" | head -n 18
