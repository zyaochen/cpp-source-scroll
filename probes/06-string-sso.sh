#!/usr/bin/env bash
set -Eeuo pipefail
command -v clang++ >/dev/null 2>&1 || { echo "SKIP: clang++ not found"; exit 0; }
clang++ --version | head -n 1
d="$(mktemp -d)"
trap 'rm -rf "$d"' EXIT
cat > "$d/sso.cpp" <<'EOF'
#include <cstdio>
#include <string>
static bool in_obj(const std::string& s) {
    auto base = reinterpret_cast<const char*>(&s);
    auto ptr  = s.data();
    return ptr >= base && ptr < base + sizeof(std::string);
}
int main() {
    std::string short_s = "hello!";
    std::string long_s(48, 'x');
    std::printf("sizeof(std::string) = %zu B\n", sizeof(std::string));
    std::printf("short(6 B)  SSO inline? %s\n", in_obj(short_s) ? "YES (stack/inline)" : "NO (heap)");
    std::printf("long(48 B)  SSO inline? %s\n", in_obj(long_s)  ? "YES (stack/inline)" : "NO (heap)");
}
EOF
clang++ -std=c++20 -O2 "$d/sso.cpp" -o "$d/sso"
"$d/sso"
