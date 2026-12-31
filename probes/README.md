# C++ 源码长卷 · 单命令探针集（`probes/`）

本目录提供 6 条单命令探针，使用本机 `clang++` 直接观察《C++ 源码长卷》中的 Itanium ABI 对象与虚表布局、LLVM SSA IR 优化、AddressSanitizer、UBSan 与 `std::string` 短字符串优化（SSO）。

> 说明：`probes/` 用于机制层面的可复现观察，不是正文示意算例的基准复算脚本；不同 Clang/libc++/libstdc++ 版本输出细节可能略有差异（书中基线为 LLVM 23.1.8 + GCC 16.2.0）。

## 探针清单

| 脚本 | 观察机制 | 所需工具链 | 对应篇目 |
|---|---|---|---|
| `bash probes/01-record-layout.sh` | `-Xclang -fdump-record-layouts` 观察 `vptr`、对齐填充与字段偏移 | `clang++` | CPP-01 |
| `bash probes/02-vtable-layout.sh` | `-Xclang -fdump-vtable-layouts` 观察 Itanium ABI 虚表槽位与 RTTI 指针 | `clang++` | CPP-01, CPP-15 |
| `bash probes/03-llvm-ir-tbaa.sh` | `clang++ -O2 -S -emit-llvm` 观察 TBAA 严格别名如何消除重复加载 | `clang++` | CPP-10, CPP-11 |
| `bash probes/04-asan-uaf.sh` | `-fsanitize=address` 捕获堆释放后使用（Use-After-Free） | `clang++` | CPP-20 |
| `bash probes/05-ubsan-overflow.sh` | `-fsanitize=undefined` 捕获有符号整数溢出 UB | `clang++` | CPP-11, CPP-20 |
| `bash probes/06-string-sso.sh` | 对比 6 字节与 48 字节 `std::string` 的 `data()` 地址（栈内 SSO vs 堆） | `clang++` | CPP-04 |
