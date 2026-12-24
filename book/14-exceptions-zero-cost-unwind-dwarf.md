# CPP-14｜内存管理、异常机制与运行时库｜零开销异常、Itanium 两阶段栈展开、DWARF `.eh_frame` 与 `std::expected`

> **一句话**：C++ 所谓「零开销异常（Zero-Cost Exceptions）」的本质，是用 ~16% 的只读二进制体积膨胀（`.eh_frame` DWARF CFI 与 `.gcc_except_table` LSDA 元数据）换取正常路径（0% 抛错）下的零额外分支指令（~0.8 ns/次）；可一旦真正触发 `throw`，`libcxxabi` 与 `libunwind` 必须走完昂贵的堆分配、两阶段栈展开与动态表查找（~3,500 ns/次，是返回值的 2,333 倍），在 1% 错误率下整整比 C++23 `std::expected<T, E>` 慢 35.6 倍，32 线程并发抛异常更可能在旧版 glibc `dl_iterate_phdr` 全局锁上爆发 >22 倍尾延迟雪崩。
>
> 🎯 **适用读者**：困惑于为什么 Google C++ 规范长期禁用异常而标准委员会又极力捍卫零开销异常，或者想知道执行一条 `throw` 时 `__cxa_throw`、`_Unwind_RaiseException`、`__gxx_personality_v0` 与 `.eh_frame` 到底在底层干了什么的系统与服务端工程师。

## 导读

在 C++ 社区里，「要不要开异常（Exceptions vs `-fno-exceptions`）」是持续争论了二十五年的经典分水岭。支持者说「现代 C++ 的 Itanium 表驱动异常在正常路径上是零开销的，而且是构造函数报错的唯一优雅方式」；反对者则拿线上火焰图反驳「只要某个解析接口遇上 1% 的脏请求狂抛异常，整个服务的 CPU 与 P99 延迟就会急剧崩塌，更别提还要多背 16% 的二进制包体」。

其实双方看到的都是同一个硬币的两面，只有在读透底层源码与算清量化数字后，才能跳出情绪化站队做出理性架构选型。本篇锚定 LLVM 23.1.8（`libcxxabi/src/cxa_exception.cpp:183,279`、`cxa_personality.cpp:641,1025`、`libunwind/src/UnwindLevel1.c:111`）与 GCC 16.2.0（`libstdc++-v3/libsupc++/eh_throw.cc`、`libgcc/unwind.inc:86`、`libgcc/unwind-dw2.c`），从机制、源码到演进拆穿五层核心真相：

1. 「零开销」的真实收支表：用 `calc/14.py` 算清 0% 错误率与 1% 错误率下的 35.6 倍性能大反转，以及每 100 MiB `.text` 附带 ~16 MiB `.eh_frame` + LSDA 元数据的空间代价。
2. Itanium ABI 两阶段栈展开（Two-Phase Unwind）源码精读：逐行追踪 `__cxa_allocate_exception` → `__cxa_throw` → `_Unwind_RaiseException` → `unwind_phase1`（纯搜索保留原始现场）→ `__gxx_personality_v0`（`scan_eh_tab` 解码 LSDA）→ `unwind_phase2`（跳入 Landing Pad 跑 RAII 析构与 `catch`）。
3. 32 核并发抛异常的隐蔽雪崩陷阱：剖析传统 glibc `dl_iterate_phdr` 全局加载器锁如何把 3.5 us 的单次 `throw` 序列化拖垮至 >80 us，以及 glibc 2.35+ `_dl_find_object` 的无锁救赎。
4. 错误处理四范式与 `noexcept` 联动：系统对比异常、C++23 `std::expected<T, E>`、`errno`/错误码与 `-fno-exceptions`，剖析 `noexcept` 如何同时影响容器移动语义与 LLVM IR `invoke`→`call` 优化。
5. 三起真实上游异常缺陷复盘（LLVM `#120657` LTO 误推 `nounwind`、`#142987` BOLT 静态 glibc 运行期 `abort`、`#248333` libc++abi 外部异常重抛中断）与工程落地 Runbook。

---

## 1. 正常 0.8 ns vs 抛错 3,500 ns：「零开销」的真实收支表

### 1.1 为什么 1% 的错误率就足以让异常慢上 35.6 倍

早在 1990 年代的 SJLJ（`setjmp`/`longjmp`）异常时代，每次进入 `try` 块哪怕从不抛错，CPU 也要把一堆寄存器压栈、往线程本地链表里注册一个展开节点，正常路径开销高达 5%–15%，系统软件根本用不起。2001 年确立的 Itanium C++ ABI [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi-eh.html) 彻底扭转了设计哲学：把全部代价从「正常执行路径」转移到「静态只读元数据表 + 真正抛异常的慢路径」（底层 ELF 与 `.eh_frame` 细节可参见 MaskRay 深度剖析 [[19]](https://maskray.me/blog/2020-12-12-c++-exception-handling-abi)）。

在正常路径上，进入一个 `try` 块几乎不生成任何额外机器指令（只是在编译期记下该段指令地址范围 `[start_ip, end_ip]` 对应的元数据）。然而一旦执行到 `throw`，运行时库就要为这笔「免息贷款」连本带利偿还（`calc/14.py`）：

【示意】模拟 1,000 万次函数调用，比较 Itanium C++ 异常与 C++23 `std::expected<T, E>` 返回值：

- 0% 错误率（纯正常路径）：异常零额外分支，单次调用 ~0.8 ns（总计 8.0 ms）；`std::expected` 每次返回需检查 1 个布尔状态位，单次 ~1.0 ns（总计 10.0 ms），异常略占优势。
- 1% 错误率（1,000 万次调用中 10 万次出错）：
  - C++ `throw` 单次完整抛出+捕获（含异常对象堆分配、两阶段 DWARF 字节码解释与动态表查找）约需 3,500 ns；10 万次抛出直接吃掉 350.0 ms，加上 990 万次正常路径 7.9 ms，总耗时飙至 357.92 ms。
  - `std::expected<T, E>` 出错路径只需把错误枚举塞进寄存器返回，单次仅 ~1.5 ns（比 `throw` 快 2,333 倍）；总耗时仅 10.05 ms——在区区 1% 的错误率下，`std::expected` 整体就比 `throw` 快出 35.6 倍。

![Itanium 零开销异常 vs std::expected：正常路径 0.8 ns，1% 异常率竟慢 35.6 倍](assets/14-exceptions-zero-cost-unwind-dwarf/fig-01.svg)
*图 14-01：1,000 万次调用在 1% 错误率下，Itanium `throw`（357.92 ms）与 C++23 `std::expected`（10.05 ms，快 35.6 倍）的总耗时对照（来源：`calc/14.py`）。*

### 1.2 「零开销」并非「零体积」：`.eh_frame` 与 LSDA 的 +16% 空间税

除了慢路径延迟，表驱动异常还有一笔无法回避的二进制空间税：编译器必须为每一个可能被异常穿过的函数发射三张 ELF 只读静态表（`calc/14.py`）：

1. `.eh_frame_hdr`：按函数起始 PC 地址排序的二分查找索引表，用于运行期根据当前指令指针快速定位对应函数的展开条目（FDE）。
2. `.eh_frame`：采用 DWARF CFI（Call Frame Information [[7]](https://dwarfstd.org/dwarf5std.html)）状态机字节码，精确记录任意一条机器指令处「栈帧基址 CFA 在哪、每个 callee-saved 寄存器（`rbx`/`rbp`/`r12`–`r15`）保存在栈上哪个偏移」。
3. `.gcc_except_table`（LSDA，Language-Specific Data Area）：C++ 语言专属数据区，记录该函数内所有 `try` 区间（Call Site Table）、对应的 Landing Pad 跳转目标地址、以及每个 `catch` 子句期望匹配的 `std::type_info` 指针表（Action Table & Type Table）。

在一份 100 MiB `.text` 代码段的大型 C++ 服务里，`.eh_frame` 与 `.gcc_except_table` 通常会额外增加约 16.0 MiB（+16%）只读体积；同时，凡是可能抛异常的调用点，在 LLVM IR 中必须降级为带异常边的 `invoke` 指令而非普通 `call`，也会在一定程度上束缚指令重排、循环外提与跨块调度。

![所谓「零开销」的真实空间代价：.eh_frame 与 LSDA 让二进制只读段膨胀 +16%](assets/14-exceptions-zero-cost-unwind-dwarf/fig-03.svg)
*图 14-03：ELF 只读段中 `.eh_frame_hdr`、`.eh_frame` 与 `.gcc_except_table`（LSDA）三大表结构及 +16% 空间税（来源：`calc/14.py`）。*

---

## 2. Itanium ABI 两阶段栈展开（Two-Phase Unwind）源码拆解

### 2.1 `__cxa_throw` 到 `_Unwind_RaiseException` 的四步接力

当代码执行 `throw MyError("timeout");` 时，Clang 绝不是发射一条硬件指令，而是将其翻译成两段标准 ABI 运行时调用（`libcxxabi/src/cxa_exception.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception.cpp)，对应 GCC `libstdc++-v3/libsupc++/eh_throw.cc` [[5]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/eh_throw.cc)）：

1. 异常对象堆分配（`__cxa_allocate_exception`，`cxa_exception.cpp:183`）：为什么异常对象不能放在当前函数的栈帧上？因为栈帧马上就要被展开销毁了。运行时库在堆上申请一块「`__cxa_exception` 控制头（含引用计数、`type_info*`、析构函数指针与语言无关 `_Unwind_Exception` 头）+ `sizeof(MyError)`」的连续内存，并在紧急内存池（Emergency Buffer）里预留兜底空间，防止 `std::bad_alloc` 抛出时陷入「OOM 时分配异常对象又 OOM」的死循环。
2. 原地构造并移交控制权（`__cxa_throw`，`cxa_exception.cpp:279`）：调用方在返回的地址上原地构造 `MyError`，随后把对象指针、`&typeid(MyError)` 与 `~MyError` 函数指针交给 `__cxa_throw`。`__cxa_throw` 更新 `libcxxabi/src/cxa_exception_storage.cpp` [[20]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception_storage.cpp) 维护的线程本地 `__cxa_eh_globals` 结构体（递增 `uncaughtExceptions` 计数以支撑 `std::uncaught_exceptions()`，记录当前活跃异常链头指针），然后正式调用底层语言无关展开引擎 `_Unwind_RaiseException`（LLVM `libunwind/src/UnwindLevel1.c` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libunwind/src/UnwindLevel1.c) 或 GCC `libgcc/unwind.inc:86` [[6]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind.inc)）。

### 2.2 为什么必须跑两遍调用栈：`unwind_phase1` 与 `unwind_phase2`

翻开 `libunwind/src/UnwindLevel1.c:111` 的 `unwind_phase1` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libunwind/src/UnwindLevel1.c) 与 `libcxxabi/src/cxa_personality.cpp:641,1025` 的 `scan_eh_tab` / `__gxx_personality_v0` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_personality.cpp)，会发现展开引擎故意把整条调用栈从内到外扫描了两遍：

- Phase 1（纯搜索阶段，`_UA_SEARCH_PHASE`）：`unwind_phase1` 先用 `__unw_getcontext` 把当前 CPU 全部寄存器快照保存到游标 `cursor` 中，然后只操作虚拟游标逐帧调用 `__unw_step()`（按 `.eh_frame` 里的 DWARF CFI 指令模拟复原上一帧的返回地址 `pc` 与寄存器，完全不改动真实的硬件堆栈内存）。每踏上一帧，引擎调用该帧注册的语言个性函数 `__gxx_personality_v0`，由 `scan_eh_tab` 解码该帧的 LSDA，检查是否有能匹配当前 `MyError`（含基类隐式转换与 `catch(...)`）的处理器。若一路搜到 `main`/线程入口都没找到匹配的 `catch`，Phase 1 立刻返回 `_URC_END_OF_STACK`，`__cxa_throw` 当场在原汁原味、尚未破坏任何局部变量的调用栈现场调用 `std::terminate()`——这让生成的 coredump 完整保留了事故第一现场的每一层栈帧与局部变量。
- Phase 2（清理与落栈阶段，`_UA_CLEANUP_PHASE`）：一旦 Phase 1 确认某帧存在匹配处理器并返回 `_URC_HANDLER_FOUND`，`unwind_phase2` 重新从抛出点出发，这一次真正把控制权切入每一层中间栈帧的 Landing Pad，按逆序执行该帧所有已构造 RAII 局部对象的析构函数（最后调用 `_Unwind_Resume` 继续向上层帧推进），直到抵达目标匹配帧的 `catch` Landing Pad，通过 `__cxa_begin_catch` 把异常对象交给业务代码并在退出 `catch` 块时由 `__cxa_end_catch` 释放异常内存。

![Itanium ABI 两阶段栈展开（Two-Phase Unwind）全链路源码时序](assets/14-exceptions-zero-cost-unwind-dwarf/fig-02.svg)
*图 14-02：`__cxa_throw`、`_Unwind_RaiseException`、`unwind_phase1`/`phase2` 与 `__gxx_personality_v0` 解码 LSDA 的两阶段展开时序。*

---

## 3. 32 核并发抛异常的隐蔽雪崩与无锁救赎

### 3.1 `dl_iterate_phdr` 全局锁如何把服务打入慢死亡

如果仅仅是单次 `throw` 慢 3.5 微秒，很多业务团队会觉得「偶尔抛几次无所谓」。然而在多核 Linux 服务端里，传统动态链接环境还藏着一颗威力大十倍的定时炸弹——`dl_iterate_phdr` 全局加载器锁。

每当展开引擎在 Phase 1 和 Phase 2 需要根据一个返回地址 `pc` 去寻找它属于主程序还是第 47 个 `.so` 动态库里的 `.eh_frame_hdr` 表时，老版 `libgcc`/`libunwind` 都必须调用 glibc 的 `dl_iterate_phdr()` 遍历全进程共享库链表。由于遍历期间别的线程可能正在调用 `dlopen()`/`dlclose()` 动态装卸共享库，glibc 在 `dl_iterate_phdr` 内部死死握着一把全进程唯一的互斥锁 `_dl_load_write_lock`（`calc/14.py`）：

- 单线程无竞争时，一次 `throw` 约 3.5 us。
- 当 32 个业务工作线程因为上游超时或恶意畸形报文并发抛出异常时，32 个核全部卡死在这把全局锁上排单队经由 `futex` 沉睡唤醒，单次异常尾延迟瞬间从 3.5 us 飙破 >80 us（>22 倍雪崩），整个服务吞吐骤降且 `perf` 里满屏都是内核 `native_queued_spin_lock_slowpath` / `futex_wait`。

这一困扰 C++ 服务端社区十余年的瓶颈，直到 glibc 2.35（2022 年）引入基于 RCU 思想的无锁动态对象查找接口 `_dl_find_object` [[9]](https://sourceware.org/glibc/wiki/Release/2.35) 以及新版 `libgcc`（`libgcc/unwind-dw2.c` [[8]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind-dw2.c)）/ LLVM `libunwind` 对接该接口后才得以大幅缓解。但即便用上了新 glibc，DWARF 字节码解释、跨多层帧恢复寄存器以及 `__cxa_allocate_exception` 堆分配依然决定了 `throw` 绝不适合任何可能被外部流量频繁触发的热错误路径。此外，如果服务运行在较老的企业级 Linux 发行版（如 glibc 2.28/2.31）上而又短期无法升级基础镜像，静态链接关键高频库（减少动态加载 `.so` 数量）或将所有高频校验与 RPC 超时路径彻底迁出 `throw` 改走 `std::expected`，是生产消除并发异常锁雪崩最立竿见影的治本手段。

另一个常被忽视的细节是 `std::exception_ptr`（`std::current_exception()` / `std::rethrow_exception()`）：它允许在工作线程捕获异常后将其安全跨线程传递回主线程或异步 `std::future` 重新抛出。其底层实现直接复用了 `__cxa_exception` 头部内建的原子引用计数 `referenceCount`，因此拷贝 `std::exception_ptr` 只是 O(1) 递增原子计数、无需深拷贝异常对象；但切记不要把 `std::current_exception()` 放进高频成功路径或每秒数万次的 RPC 失败回调中，因为每次创建并重新抛出依然要走完完整的两阶段栈展开。

![高并发多线程抛出异常的隐蔽雪崩：glibc dl_iterate_phdr 全局锁序列化](assets/14-exceptions-zero-cost-unwind-dwarf/fig-04.svg)
*图 14-04：32 个工作线程并发 `throw` 争抢 glibc `dl_iterate_phdr` 全局锁导致尾延迟恶化 >22 倍的时序（来源：`calc/14.py`）。*

---

## 4. 四种错误处理范式、`std::expected` 与 `noexcept` 优化联动

### 4.1 现代 C++ 错误处理双轨共识：高频 `std::expected` + 低频异常

经过 C++23 正式标准化 `std::expected<T, E>`（P0323R12 [[10]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p0323r12.html) [[11]](https://en.cppreference.com/w/cpp/utility/expected)），现代 C++ 架构已经跳出了「全开异常 vs 全禁异常」的极端对立，形成了清晰的工程分层：

1. 可预期、高频发生（错误率 > 0.01%）的业务与 I/O 失败（参数解析错、缓存未命中、网络超时、权限不足、磁盘满）：坚决用值语义返回 `std::expected<T, E>` 或 `std::optional<T>`。它把错误直接显式写进函数签名，配合 `.and_then()` / `.transform()` / `.or_else()` 单子链优雅组合，1% 错误率下比异常快 35.6 倍且完全免疫多核锁争抢。
2. 真正罕见（错误率 < 0.01%）的深层不变量破坏、配置初始化失败或构造函数分配失败：在允许异常的通用服务端中使用 Itanium C++ 异常，享受正常路径 0.8 ns 零分支与自动 RAII 栈清理。
3. 内核态、硬实时交易引擎、移动端极小包体或嵌入式固件：统一全局 `-fno-exceptions`（如 Google C++ 规范长期实践 [[18]](https://google.github.io/styleguide/cppguide.html#Exceptions)，顺带配合 `-fno-rtti`），直接卸掉 ~16% 的 `.eh_frame`/LSDA 体积并消除不可预测展开延迟，配合 `StatusOr`/`std::expected` 与静态初始化两段式工厂函数取代抛异常的构造函数。

![现代 C++ 四种错误处理范式全景对比：异常、std::expected、错误码与 -fno-exceptions](assets/14-exceptions-zero-cost-unwind-dwarf/fig-05.svg)
*图 14-05：Itanium 异常、C++23 `std::expected`、整数错误码与 `-fno-exceptions` 的成本、组合性与适用边界对照。*

### 4.2 异常安全三保证与 `noexcept` 对编译器和容器的双重红利

无论是否高频使用异常，给所有不会抛异常的函数（尤其是析构函数、移动构造函数、移动赋值运算符、`swap` 以及底层叶子工具函数）补齐 `noexcept` [[17]](https://en.cppreference.com/w/cpp/language/noexcept_spec)，都会带来实打实的双重收益：

- 标准库容器优化开关：正如 [CPP-02](./02-value-categories-move-copy-elision-rvo.md) 剖析的，`std::vector` 扩容为了守住「强异常安全保证（Strong Exception Guarantee：扩容中途若某元素抛错，原容器必须完好回滚）」，在搬迁元素时调用 `std::move_if_noexcept`——只有移动构造函数标了 `noexcept`，才敢执行 O(1) 指针偷取移动；哪怕你的移动构造一行不会抛的代码都没写，只要忘了标 `noexcept`，`vector` 就会被迫退化成昂贵的深拷贝。
- LLVM IR 瘦身与内联解放（参见 LLVM 异常处理文档 [[16]](https://llvm.org/docs/ExceptionHandling.html)）：当调用方见到被调函数标记为 `noexcept`，Clang 直接发射普通 `call` 而非带异常展开边的 `invoke`，彻底省去该函数调用对应的 `landingpad` 基本块、`resume` 边与 LSDA Call Site 条目，既压缩了只读表体积，又让中端 `GVN`、`LICM`、内联器与寄存器分配器免受大量虚假异常控制流边掣肘。反之，如果在一个标注了 `noexcept` 的函数内部真的逃逸出了未捕获异常，运行时不会继续向上展开，而是当场调用 `std::terminate()` 强制终止进程——因此 `noexcept` 既是一份性能加速契约，也是一道明确的故障熔断边界。

![异常安全三大保证与 noexcept 对 std::vector 扩容的决定性开关](assets/14-exceptions-zero-cost-unwind-dwarf/fig-06.svg)
*图 14-06：基本/强/不抛三级异常安全保证，以及 `noexcept` 把 `invoke` 简化为 `call`、缩减 LSDA 的编译器联动。*

---

## 5. 【公开记录】LTO、BOLT 与 `libc++abi` 异常处理三起真实上游缺陷复盘

【公开记录】由于异常展开横跨前端 IRGen、中端优化、链接器段布局、BOLT 重排与运行时库五层边界，任何一层的元信息契约松动都会导致「正常路径全绿、一抛异常进程直接中止」的严重故障。以下三起 2024–2026 年 LLVM 上游真实记录极具警示意义：

1. LTO 中端将 `__cxa_throw` 误推为 `nounwind`（`llvm/llvm-project#120657`，2024-12-20 [[12]](https://github.com/llvm/llvm-project/issues/120657)）：在开启 LTO 且将 C++ 运行时一并纳入 Bitcode 链接视野时，`PostOrderFunctionAttrsPass` 对内部可见的 `__cxa_throw` 推导出了 `nounwind` 属性——结果调用方优化器以为它绝不会抛异常，随手把整条 `try`/`catch` 异常边与 Landing Pad 删了个精光，线上真正抛出异常时直接崩溃触发 `std::terminate`。
2. BOLT 处理静态链接 glibc 二进制后抛异常触发运行期 `abort`（`llvm/llvm-project#142987`，2025-06-05 [[13]](https://github.com/llvm/llvm-project/issues/142987)）：对静态链接 glibc 的 C++ 二进制运行 `llvm-bolt` 重排函数布局后，正常逻辑全部跑通，但一旦执行 `throw` 立刻在展开阶段触发 `abort`——根因在于静态运行时初始化注册的 `.eh_frame` 偏移与 BOLT 重写后的代码段范围未能同步对齐。
3. `libc++abi` 重抛外部异常（Foreign Exception）时未恢复强制展开（`llvm/llvm-project#248333`，2026-12-03 [[14]](https://github.com/llvm/llvm-project/issues/248333)）：在混用 POSIX 线程取消（`pthread_cancel`）等非 C++ 外部异常的场景下，若用户代码在 `catch(...)` 清理后执行 `throw;` 重抛，`libc++abi` 此前未正确续接强制展开状态（Forced Unwinding），导致线程取消流程意外中止（上游已提交修复 PR `#248333`，处于评审中）。

![libc++abi、LTO 与 BOLT 异常处理的三起真实上游缺陷复盘](assets/14-exceptions-zero-cost-unwind-dwarf/fig-07.svg)
*图 14-07：LLVM `#120657`、`#142987` 与 `#248333` 三起跨 LTO、BOLT 与 `libc++abi` 的真实异常缺陷复盘。*

工程选型与线上异常排障可直接沿四步决策树落地：先以 0.01% 错误率划线分流 `std::expected` 与异常；再依据包体/实时约束判断是否全局 `-fno-exceptions`；已启用异常的线上服务务必持续监控 `__cxa_throw` 热点并升级至 glibc 2.35+ 享无锁 `_dl_find_object`。

![C++ 错误处理选型与异常性能排障树](assets/14-exceptions-zero-cost-unwind-dwarf/fig-08.svg)
*图 14-08：基于错误频率阈值、实时/包体约束与 `perf` `__cxa_throw` 监控的四步错误处理决策树。*

---

## 6. 演进全景：从 SJLJ 到 Itanium 表驱动、`std::expected` 与确定性异常探索

C++ 异常处理的三十年演化始终在「正常路径零成本」与「错误路径可预测低开销」之间螺旋演进：

1. 1990s（SJLJ 时代）：靠运行期压栈挂链实现跨平台展开，正常路径付出 5%–15% 性能代价。
2. 2001–2015（Itanium 表驱动零开销时代）：以 `.eh_frame` + LSDA 静态元数据换来正常路径零额外指令，但留下 +16% 包体、3,500 ns 慢路径与全局锁扩展性短板。
3. 2018–2023（值语义反思与 C++23 `std::expected`）：Herb Sutter 的零开销确定性异常提案 P0709R4 [[15]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0709r4.pdf) 引发社区深刻反思，C++23 率先将实用性极强的 `std::expected<T, E>` 纳入标准库。
4. 2024–2026（无锁展开与双轨定型）：glibc 2.35+ `_dl_find_object` 逐步化解并发锁瓶颈，工业界普遍确立「高频可预期失败用 `std::expected`、低频罕见致命错用异常（或全仓 `-fno-exceptions`）」的稳健架构。

![C++ 异常处理三十年演进：从 SJLJ 到 Itanium 表驱动、std::expected 与静态异常探索](assets/14-exceptions-zero-cost-unwind-dwarf/fig-09.svg)
*图 14-09：1990 年代至 2026 年 C++ 异常处理从 SJLJ、Itanium ABI 到 `std::expected` 的四代演进路线。*

---

## 7. 排障与调优清单（Runbook）

- [ ] 严禁将任何发生率可能超过 0.01% 的可预期错误（客户端畸形报文、JSON 解析错、缓存 miss、RPC 超时）设计为 `throw`：一律改用 C++23 `std::expected<T, E>` / `std::optional<T>` 返回值，避免 35 倍以上性能塌方与突发异常流量打满 CPU。
- [ ] 在生产性能监控与定期 `perf` 巡检中将 `__cxa_throw` 与 `_Unwind_RaiseException` 列为必查告警符号：一旦线上 CPU 采样出现超过 0.5% 的 `__cxa_throw` 占比，立即回溯调用栈重构为值语义错误返回。
- [ ] 线上多线程高并发服务若启用了异常，确认基础镜像升级至 glibc 2.35+（具备无锁 `_dl_find_object`）并搭配新版 `libgcc_s` / LLVM `libunwind`：彻底规避老版本 32 核并发争抢 `dl_iterate_phdr` 全局锁引发的 >22 倍 P99 雪崩。
- [ ] 所有析构函数、移动构造函数、移动赋值运算符与 `swap` 强制标注 `noexcept`（并写 `static_assert(std::is_nothrow_move_constructible_v<T>)` 锁死在单测里）：杜绝析构二次抛异常触发 `std::terminate`，并确保 `std::vector` 扩容走零拷贝移动路径。
- [ ] 凡开启 ThinLTO/Full LTO 或 BOLT 链接后重排的发布流水线，冒烟验收用例必须包含一条真实的「跨函数 `throw` → RAII 栈析构 → `catch` 捕获」集成测试：第一时间拦死类似 LLVM `#120657` 与 `#142987` 的异常元数据损坏事故。
- [ ] 跨语言边界（`extern "C"`、JNI、Python C API、FFI 回调函数）最外层强制包一层 `try { ... } catch (...)` 将异常转为错误码返回：C++ 异常绝对不能穿过无展开表的 C 栈帧或跨语言运行时边界，否则立刻触发未定义行为或进程崩溃。
- [ ] 慎用 `catch (...)` 静默吞掉未知异常：在支持 POSIX 线程取消（`pthread_cancel`）的环境里，吞掉外部强制展开异常会直接破坏取消协议甚至触发 `std::terminate`（参考 `#248333`），清理资源后应原样 `throw;` 重新抛出。
- [ ] 评估移动端、嵌入式或极度敏感二进制包体服务时，用 `readelf -S <bin> | grep -E 'eh_frame|except'` 实测异常表体积占比；若确认全仓统一使用 `expected`/`StatusOr`，开启 `-fno-exceptions -fno-asynchronous-unwind-tables`（注意保留 `-funwind-tables` 若需离线崩溃回溯）可收回 ~16% 体积。
- [ ] 写自定义资源类时坚持 RAII + Copy-and-Swap 惯用法守住强异常安全保证：切勿在 `try`/`catch` 里手工 `delete` 裸指针，防止多条提前返回路径或嵌套构造异常遗漏释放。
- [ ] 对 `throw` 抛出的自定义异常类保持轻小且按 `const&` 捕获（`catch (const std::exception& e)`）：避免按值捕获引发对象切片（Object Slicing）与额外拷贝构造开销。

---

## 参考文献

[1] Itanium C++ ABI — Exception Handling Specification (Level I Base ABI & Level II C++ ABI). [https://itanium-cxx-abi.github.io/cxx-abi/abi-eh.html](https://itanium-cxx-abi.github.io/cxx-abi/abi-eh.html)

[2] LLVM Project (`llvmorg-23.1.8`) — `libcxxabi/src/cxa_exception.cpp` (`__cxa_allocate_exception`, `__cxa_throw` & emergency buffer). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception.cpp)

[3] LLVM Project (`llvmorg-23.1.8`) — `libunwind/src/UnwindLevel1.c` (`unwind_phase1`, `unwind_phase2` & `_Unwind_RaiseException`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libunwind/src/UnwindLevel1.c](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libunwind/src/UnwindLevel1.c)

[4] LLVM Project (`llvmorg-23.1.8`) — `libcxxabi/src/cxa_personality.cpp` (`__gxx_personality_v0` & `scan_eh_tab` LSDA decoder). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_personality.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_personality.cpp)

[5] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/libsupc++/eh_throw.cc` (libsupc++ `__cxa_throw` implementation). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/eh_throw.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/eh_throw.cc)

[6] GCC (`releases/gcc-16.2.0`) — `libgcc/unwind.inc` (`_Unwind_RaiseException` & Phase 2 unwinder). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind.inc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind.inc)

[7] DWARF Debugging Information Format Version 5 — Section 6.4 Call Frame Information (`.eh_frame` CFI). [https://dwarfstd.org/dwarf5std.html](https://dwarfstd.org/dwarf5std.html)

[8] GCC (`releases/gcc-16.2.0`) — `libgcc/unwind-dw2.c` (DWARF2 CFI state machine & `_dl_find_object` integration). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind-dw2.c](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libgcc/unwind-dw2.c)

[9] GNU C Library (glibc) 2.35 Release Notes — Lock-Free `_dl_find_object` for Fast Multi-Threaded Stack Unwinding. [https://sourceware.org/glibc/wiki/Release/2.35](https://sourceware.org/glibc/wiki/Release/2.35)

[10] ISO C++23 Paper P0323R12 — `std::expected`. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p0323r12.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p0323r12.html)

[11] cppreference — `std::expected` & Monadic Operations (`and_then`, `transform`, `or_else`). [https://en.cppreference.com/w/cpp/utility/expected](https://en.cppreference.com/w/cpp/utility/expected)

[12] LLVM Issue `#120657` — `In LTO builds, PostOrderFunctionAttrsPass can infer that __cxa_throw is nounwind` (2024). [https://github.com/llvm/llvm-project/issues/120657](https://github.com/llvm/llvm-project/issues/120657)

[13] LLVM Issue `#142987` — `Runtime abort during exception handling in bolted static glibc binary` (2025). [https://github.com/llvm/llvm-project/issues/142987](https://github.com/llvm/llvm-project/issues/142987)

[14] LLVM PR `#248333` — `[libc++abi] Resume forced unwinding when rethrowing a foreign exception` (2026, open). [https://github.com/llvm/llvm-project/issues/248333](https://github.com/llvm/llvm-project/issues/248333)

[15] Herb Sutter (ISO C++ Paper P0709R4) — Zero-Overhead Deterministic Exceptions: Throwing Values. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0709r4.pdf](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0709r4.pdf)

[16] LLVM Documentation — Exception Handling in LLVM (`invoke`, `landingpad`, `resume` & `cleanuppad`). [https://llvm.org/docs/ExceptionHandling.html](https://llvm.org/docs/ExceptionHandling.html)

[17] cppreference — Exception Safety Guarantees & `noexcept` Specifier. [https://en.cppreference.com/w/cpp/language/noexcept_spec](https://en.cppreference.com/w/cpp/language/noexcept_spec)

[18] Google C++ Style Guide — Exceptions Policy & Trade-offs. [https://google.github.io/styleguide/cppguide.html#Exceptions](https://google.github.io/styleguide/cppguide.html#Exceptions)

[19] MaskRay (Fangrui Song) — C++ Exception Handling ABI & `.eh_frame` Internals. [https://maskray.me/blog/2020-12-12-c++-exception-handling-abi](https://maskray.me/blog/2020-12-12-c++-exception-handling-abi)

[20] LLVM Project (`llvmorg-23.1.8`) — `libcxxabi/src/cxa_exception_storage.cpp` (Thread-local `__cxa_eh_globals` & uncaught exception tracking). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception_storage.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/cxa_exception_storage.cpp)

---

[← 上一篇：CPP-13 内存分配器、PMR 多态分配、tcmalloc 与 jemalloc](./13-allocators-pmr-tcmalloc-jemalloc.md) · [目录](./README.md) · [下一篇：CPP-15 RTTI、`type_info`、`dynamic_cast` 源码与二进制 ABI 演进困境 →](./15-rtti-typeinfo-dynamic-cast-abi-stability.md)
