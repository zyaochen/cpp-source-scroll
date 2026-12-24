# CPP-00｜索引｜C++ 源码长卷：地图、篇目与阅读路径

> **一句话**：从对象模型虚表与 Itanium ABI、值类别与强制拷贝省略、智能指针控制块与 SSO 字符串容器一路讲到模板两阶段查找与 ADL、Concepts 约束包含、constexpr/consteval 编译期求值与 C++20 Modules，再穿透 Clang 前端 AST/Sema、LLVM IR SSA 向量化、未定义行为与 TBAA 严格别名、ld.lld/ThinLTO/PGO/BOLT 链接优化，深入 PMR/tcmalloc/jemalloc 分配器、零成本 DWARF 异常展开、RTTI 与 ABI 冻结、C++ 内存模型与原子操作、futex 同步与 C++20 `atomic::wait`、无栈协程 `CoroSplit`/HALO 与 C++26 `std::execution`、Ranges/span/mdspan/SIMD，最终落脚到 ASan/HWASan/TSan/MSan/libFuzzer、libc++ Hardening/CFI/PAC/Contracts 与 perf/LBR/eBPF/DWARF5/Coredump 生产排障闭环，把 LLVM 23.1.8 与 GCC 16.2.0 的 22 个核心机制域全部对齐到一手源码与真实公开事故。
>
> 🎯 **这本书解决什么问题**：写过大型 C++ 后端服务、存储引擎、网关、编译器、数据库或基础库，在线上踩过虚继承与结构体填充膨胀、漏写 `noexcept` 触发 `vector` 拷贝退化、`make_shared` 弱引用钉死大块内存、`std::string` SSO 与拷贝扩容陷阱、两阶段模板查找或 ADL 劫持、头文件构建雪崩、未定义行为引发编译器删分支、高并发 `throw` 锁死 `dl_iterate_phdr`、跨 `.so` `dynamic_cast` 失效、伪共享与内存序迁 ARM64 崩溃、超卖自旋锁尾延迟爆炸、捕获 Lambda 协程 UAF 或生产无符号 Coredump 的工程师；想知道一行现代 C++ 在 Clang/LLVM/libc++ `23.1.8` 与 GCC/libstdc++ `16.2.0` 里究竟如何编译执行、为什么这样设计、踩过哪些真实生产坑。
>
> 使用方式：先看本篇主旨与三种阅读路线，按需直达 6 大阶段 22 篇目，或从文末「按具体问题速查表」定位正在排查的线上问题。文中公开资料核对于 2026 年 12 月。

## 主旨与边界

现代 C++ 在过去三十年间完成了从「带类的 C」到「覆盖编译期元编程、极致硬件控制、百万并发异步与亚百分点生产安全加固」的显著提升。双主流开源工具链也同步进化到了全新高度：LLVM/Clang/libc++/lld/BOLT/compiler-rt `23.1.8` 与 GCC/libstdc++ `16.2.0` 不仅支撑起了 C++20/23 全量特性（Concepts、Modules、Coroutines、Ranges、`mdspan`、`expected`）与 C++26 前沿支柱（`std::execution` P2300、Contracts P2900、Erroneous Behavior P2795、`std::simd` P1928），更把 ThinLTO + PGO + BOLT、Per-CPU `tcmalloc`/精细 Size Class `jemalloc`、libc++ Hardening Fast（~0.3% 税）、Clang CFI 与 Split-DWARF/eBPF 全栈排障变成了开箱即用的生产基础设施。全书按「机制 → 源码 → 演进」三步串起一条完整的 C++ 源码长卷：

- 机制：每个语言与库抽象在内存布局、寄存器 ABI、SSA IR、缓存行、内核 futex 与系统调用里的精确语义、不变量和失效边界，配最小反例与纯 Python 可复算的字节/时延/吞吐算例。
- 源码：直接锚定 LLVM `llvmorg-23.1.8`（commit `8bd1f7f0e7`）与 GCC `releases/gcc-16.2.0`（commit `78d4ac73dd`）的真实文件路径、核心数据结构、Pass 入口与实测常量，帮读者绕开大量停留在 C++98/11 时代的陈旧经验（如 `std::string` 早已全面告别 COW、`vector::operator[]` 在 Hardening Fast 下仅 ~0.3% CPU 税、`std::atomic<uint32_t>::wait` 将同步占位从 96 B 压瘦至 4 B、C++20 协程帧仅 192 B 等）。
- 演进：沿着 C++98/03 → C++11/14/17 → C++20/23 → C++26 的语言与工具链替换史，结合 66 起全部可公开核验的 LLVM/GCC/tcmalloc/jemalloc 上游真实缺陷与工程演进记录标出真实边界。

![现代 C++（C++98 → C++26）与双编译器工具链（LLVM 23.1.8 + GCC 16.2.0）四代跃迁全景](assets/00-index/fig-01.svg)
*图 00-01：现代 C++ 标准与 LLVM/GCC 工具链从 C++98 经典奠基到 C++26 安全与可观测闭环的四代架构演进。*

全书规模：22 篇正文 + 1 篇总览索引、199 张手绘 SVG（每篇 9 张 + 本篇总览 1 张）、66 起公开缺陷与上游记录、22 份纯标准库可复算 Python 算例脚本、446 条一手引用。

与兄弟书的分工（按需跳转，不重复展开）：

- [Go 源码长卷](https://zyaochen.github.io/go-source-scroll/)：Go 1.26.1 GMP 调度器、Green Tea GC 与运行时源码长卷。
- [Rust 源码长卷](https://zyaochen.github.io/rust-source-scroll/)：Rust 1.91.1 所有权、借用检查、async/Pin 与并发内存序源码长卷。
- [Python 源码长卷](https://zyaochen.github.io/python-source-scroll/)：CPython 3.15.3 对象模型、PEP 659/703 无 GIL 与 mimalloc 源码长卷。
- [Erlang 源码长卷](https://zyaochen.github.io/erlang-source-scroll/)：BEAM/ERTS 与 OTP 29.2 软实时 Actor 虚拟机源码长卷。
- [Java 源码长卷](https://zyaochen.github.io/java-source-scroll/)：OpenJDK 27 紧凑对象头、分层 JIT、虚拟线程与分代 ZGC 源码长卷。
- [LuaJIT 源码长卷](https://zyaochen.github.io/luajit-source-scroll/)：LuaJIT 2.1 NaN 装箱、Trace JIT、FFI 与 OpenResty 网关源码长卷。
- [JavaScript 源码长卷](https://zyaochen.github.io/js-source-scroll/)：V8 14.6 四级 JIT、1 TiB 沙箱与 Node.js v26.15.1 运行时源码长卷。
- [SRE-Runtime](https://zyaochen.github.io/sre-runtime/) 与 [SRE-System](https://zyaochen.github.io/sre-system/)：操作系统、CPU 缓存、虚拟内存与多语言线上运行时治理。

## 阅读路线（三种入口）

1. 想打通现代 C++ 内存布局、值语义、泛型元编程与编译链接全管线：按顺序读 [CPP-01](./01-object-model-vtable-itanium-abi.md) → [CPP-02](./02-value-categories-move-copy-elision-rvo.md) → [CPP-03](./03-raii-smart-pointers-control-blocks.md) → [CPP-04](./04-string-sso-vector-deque-containers.md) → [CPP-05](./05-templates-name-lookup-overload-adl.md) → [CPP-06](./06-concepts-constraints-sfinae-subsumption.md) → [CPP-07](./07-constexpr-consteval-compile-time-eval.md) → [CPP-08](./08-modules-bmi-pch-build-scalability.md) → [CPP-09](./09-clang-frontend-ast-sema-codegen.md) → [CPP-10](./10-llvm-ir-ssa-passes-vectorization.md) → [CPP-11](./11-undefined-behavior-tbbaa-strict-aliasing.md) → [CPP-12](./12-elf-linking-lto-thinlto-pgo-bolt.md)。
2. 专攻高并发服务端性能极限（分配器、异常处理、ABI 治理、无锁原子、futex、百万连接协程与零拷贝视图/SIMD）：直达 [CPP-13](./13-allocators-pmr-tcmalloc-jemalloc.md) → [CPP-14](./14-exceptions-zero-cost-unwind-dwarf.md) → [CPP-15](./15-rtti-typeinfo-dynamic-cast-abi-stability.md) → [CPP-16](./16-memory-model-atomics-happens-before.md) → [CPP-17](./17-mutex-futex-condition-variable-latch.md) → [CPP-18](./18-coroutines-frame-halos-sender-receiver.md) → [CPP-19](./19-ranges-views-span-simd-zero-abstraction.md)。
3. 负责大规模 C++ 集群的内存安全加固、CI Sanitizer/Fuzzing 门禁与一线生产排障值班：读 [CPP-20](./20-sanitizers-asan-tsan-msan-ubsan.md) → [CPP-21](./21-hardening-profiles-bounds-cfi-memory-safety.md) → [CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md)。

## 6 大阶段 22 篇目

| 阶段 | 篇目 |
|---|---|
| 对象模型、Itanium ABI 与类型系统 | [CPP-01 对象模型、虚表布局、菱形虚继承与 Itanium ABI](./01-object-model-vtable-itanium-abi.md)；[CPP-02 值类别、右值引用、移动语义、强制拷贝省略与 NRVO](./02-value-categories-move-copy-elision-rvo.md)；[CPP-03 RAII、`unique_ptr`、`shared_ptr` 控制块与原子引用计数](./03-raii-smart-pointers-control-blocks.md)；[CPP-04 `std::string` SSO、动态数组扩容、`deque` 分块与容器内存布局](./04-string-sso-vector-deque-containers.md) |
| 模板、元编程、概念与编译期计算 | [CPP-05 模板实例化、两阶段名称查找、重载决议与 ADL](./05-templates-name-lookup-overload-adl.md)；[CPP-06 C++20 Concepts、约束包含关系（Subsumption）与 SFINAE 演进](./06-concepts-constraints-sfinae-subsumption.md)；[CPP-07 `constexpr`、`consteval`、`constinit` 与 Clang 常量字节码求值器](./07-constexpr-consteval-compile-time-eval.md)；[CPP-08 C++20 Modules、BMI 二进制模块接口、PCH 与大型工程构建扩展](./08-modules-bmi-pch-build-scalability.md) |
| 前端解析、LLVM IR、优化管线与链接 | [CPP-09 Clang 前端全流水线：词法、预处理、试探解析、AST、Sema 与 ClangIR](./09-clang-frontend-ast-sema-codegen.md)；[CPP-10 LLVM IR、SSA、SROA、内联决策与自动向量化管线](./10-llvm-ir-ssa-passes-vectorization.md)；[CPP-11 未定义行为（UB）、`undef`/`poison`、TBAA 严格别名与对象生命周期](./11-undefined-behavior-tbbaa-strict-aliasing.md)；[CPP-12 ELF 链接器 `ld.lld`、ICF、Full/ThinLTO、PGO 与 BOLT 布局优化](./12-elf-linking-lto-thinlto-pgo-bolt.md) |
| 内存管理、异常机制与运行时库 | [CPP-13 现代内存分配器：C++17 PMR、`tcmalloc` Per-CPU Slab、`jemalloc` 与碎片治理](./13-allocators-pmr-tcmalloc-jemalloc.md)；[CPP-14 零成本异常真相：`.eh_frame`、DWARF 展开表、LSDA 与 C++23 `std::expected`](./14-exceptions-zero-cost-unwind-dwarf.md)；[CPP-15 RTTI、`type_info`、`__dynamic_cast` 源码与 C++ 二进制 ABI 稳定性](./15-rtti-typeinfo-dynamic-cast-abi-stability.md) |
| 并发内存模型、原子原语与协程异步 | [CPP-16 C++ 内存模型、原子操作、`memory_order`、伪共享与无锁并发](./16-memory-model-atomics-happens-before.md)；[CPP-17 `std::mutex`、`futex`、条件变量、`std::latch` 与 C++20 `atomic::wait`](./17-mutex-futex-condition-variable-latch.md)；[CPP-18 C++20 无栈协程、协程帧、`CoroSplit`/HALO 与 C++26 `std::execution`](./18-coroutines-frame-halos-sender-receiver.md)；[CPP-19 C++20/23 Ranges、Views、`std::span`、`std::mdspan` 与零成本抽象边界](./19-ranges-views-span-simd-zero-abstraction.md) |
| 安全加固、Sanitizer 源码与生产排障 | [CPP-20 Sanitizer 源码内核：ASan、HWASan、TSan、MSan、UBSan 与 libFuzzer](./20-sanitizers-asan-tsan-msan-ubsan.md)；[CPP-21 生产安全加固：libc++ Hardening、CFI、PAC/BTI 与 C++26 Contracts](./21-hardening-profiles-bounds-cfi-memory-safety.md)；[CPP-22 生产可观测与排障：perf、LBR、eBPF、DWARF5、`llvm-symbolizer` 与 Coredump](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |

## 按具体问题速查表

| 线上现象 / 问题 | 第一落点 | 关联篇目 |
|---|---|---|
| 结构体字段排布浪费内存、虚继承与 vtable 布局摸不清 | [CPP-01](./01-object-model-vtable-itanium-abi.md) | [CPP-04](./04-string-sso-vector-deque-containers.md)、[CPP-15](./15-rtti-typeinfo-dynamic-cast-abi-stability.md) |
| `vector` 扩容退化为深拷贝，或 `return std::move(x)` 破坏 NRVO | [CPP-02](./02-value-categories-move-copy-elision-rvo.md) | [CPP-04](./04-string-sso-vector-deque-containers.md) |
| `make_shared` 大对象析构后内存不归还，或高频 `shared_ptr` 原子计数成热点 | [CPP-03](./03-raii-smart-pointers-control-blocks.md) | [CPP-13](./13-allocators-pmr-tcmalloc-jemalloc.md)、[CPP-16](./16-memory-model-atomics-happens-before.md) |
| 模板报错上千行、重载命中意外函数或大型工程编译太慢 | [CPP-05](./05-templates-name-lookup-overload-adl.md) | [CPP-06](./06-concepts-constraints-sfinae-subsumption.md)、[CPP-08](./08-modules-bmi-pch-build-scalability.md) |
| 升级 Clang/GCC 后 `-O2` 行为变化、空指针检查被优化删掉或类型双关踩雷 | [CPP-11](./11-undefined-behavior-tbbaa-strict-aliasing.md) | [CPP-10](./10-llvm-ir-ssa-passes-vectorization.md)、[CPP-20](./20-sanitizers-asan-tsan-msan-ubsan.md) |
| 链接器 OOM、发版二进制臃肿或想靠编译链直接获得 15%–27% CPU 吞吐 | [CPP-12](./12-elf-linking-lto-thinlto-pgo-bolt.md) | [CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |
| 容器 RSS 长期爬坡碎片虚高，或高频小对象堆分配成 CPU 热点 | [CPP-13](./13-allocators-pmr-tcmalloc-jemalloc.md) | [CPP-04](./04-string-sso-vector-deque-containers.md)、[CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |
| 32 核高并发抛异常延迟雪崩，或跨 `.so` `dynamic_cast` 返回 `nullptr` | [CPP-14](./14-exceptions-zero-cost-unwind-dwarf.md) | [CPP-15](./15-rtti-typeinfo-dynamic-cast-abi-stability.md) |
| x86 跑得好好的无锁代码迁 ARM64 随机崩溃，或多核伪共享吞吐倒退 | [CPP-16](./16-memory-model-atomics-happens-before.md) | [CPP-17](./17-mutex-futex-condition-variable-latch.md)、[CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |
| 服务 CPU 0% 卡死、自旋锁引发尾延迟爆炸或单把全局锁吞吐封顶 | [CPP-17](./17-mutex-futex-condition-variable-latch.md) | [CPP-20](./20-sanitizers-asan-tsan-msan-ubsan.md)、[CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |
| C++20 协程捕获 Lambda UAF 崩溃、链式 `co_await` 爆栈或帧堆分配频繁 | [CPP-18](./18-coroutines-frame-halos-sender-receiver.md) | [CPP-13](./13-allocators-pmr-tcmalloc-jemalloc.md)、[CPP-20](./20-sanitizers-asan-tsan-msan-ubsan.md) |
| `filter_view` 传 `const&` 编译失败、矩阵遍历慢十倍或 Ranges 没向量化 | [CPP-19](./19-ranges-views-span-simd-zero-abstraction.md) | [CPP-10](./10-llvm-ir-ssa-passes-vectorization.md) |
| 搭建 CI Sanitizer/Fuzzing 门禁、零回归开启生产 Hardening/CFI 或五分钟定界生产故障 | [CPP-20](./20-sanitizers-asan-tsan-msan-ubsan.md) | [CPP-21](./21-hardening-profiles-bounds-cfi-memory-safety.md)、[CPP-22](./22-perf-ebpf-dwarf-coredump-diagnostics.md) |
