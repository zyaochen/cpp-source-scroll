# CPP-16｜并发内存模型、原子原语与协程异步｜C++ 内存模型、Happens-Before、`std::atomic` 与无锁并发

> **一句话**：C++11 内存模型绝不是为了难倒面试者而造的文字游戏，而是把「编译器指令重排 + CPU Store Buffer 乱序 + 多核 MESI 缓存一致性」这三层物理现实收束进一套跨架构数学契约——在 x86-64（TSO）上 `store(release)` 只需 0.6 ns 普通 `mov`，而默认 `store(seq_cst)` 因 `xchg`/`mfence` 骤慢 10.8 倍（6.5 ns）；若把两个无关原子计数器塞进同一 64 B 缓存行，伪共享 MESI 乒乓直接带来 6.2 倍性能悬崖；更致命的是，x86-64 TSO 硬件掩盖了海量错用 `relaxed` 的同步 bug，一旦服务迁到 ARM64 弱内存序服务器就会立刻暴露出「读到半初始化对象」的幽灵崩溃。
>
> 🎯 **适用读者**：写过 `std::atomic` 却一直靠直觉乱选 `relaxed`/`acquire`/`seq_cst`、在服务从 x86 迁往 ARM64（Graviton / 鲲鹏）时踩过诡异并发脏读，或想彻底搞懂 Happens-Before、Store Buffer、伪共享、CAS 伪失败、ABA 问题与 C++26 Hazard Pointers / RCU 的并发系统工程师。

## 导读

在 2011 年之前，ISO C++ 标准文本里竟然连「线程」这个词都不存在。开发者一边靠 `pthread` 跑多线程，一边天真地以为给变量加个 `volatile` 就能防止并发读脏——直到 Hans Boehm 在 2005 年发表里程碑论文《Threads Cannot Be Implemented as a Library》[[1]](https://www.hpl.hp.com/techreports/2004/HPL-2004-209.pdf) 一针见血地指出：如果没有语言级的内存模型契约，编译器在优化单线程路径时进行的投机读写、寄存器提升与相邻位域合并，会直接摧毁任何纯库级多线程程序的正确性。

C++11 由此诞生了影响整个现代系统编程界（被 Rust、Swift、LLVM IR 直接完整采纳）的并发内存模型 [[2]](https://en.cppreference.com/w/cpp/atomic/memory_order)。本篇锚定 ISO C++11–26 内存模型、LLVM 23.1.8（`libcxx/include/__atomic/`、Clang ARM64/x86-64 CodeGen）与 Intel x86-64 / ARMv8.1 LSE 硬件架构手册，沿着「硬件现实 → 数学契约 → 无锁暗礁 → 演进」五层深入拆解：

1. x86-64 TSO 与 ARM64 弱序的物理真相：剖析 Store Buffer 如何导致乱序可见，用 `calc/16.py` 实算 1 亿次无竞争原子操作在 x86-64（`release` 0.6 ns vs `seq_cst` 6.5 ns，10.8 倍差）与 ARM64 LSE（`ldr`/`ldar`/`stlr`）上的真实硬件代价。
2. Happens-Before 与六大 `memory_order` 全景映射：建立 `Synchronizes-With` → `Happens-Before` 的严格因果链，逐档拆解 `relaxed`、`acquire`/`release`、`acq_rel` 与 `seq_cst` 的汇编指令映射与适用场景。
3. 伪共享（False Sharing）6.2 倍性能悬崖：量化两个相邻 `atomic<uint64_t>` 在同一 64 B 缓存行上的 MESI RFO 乒乓（2,800 ms vs `alignas(64)` 450 ms）。
4. 无锁编程三大暗礁与 C++26 安全内存回收：拆穿 `compare_exchange_weak` 伪失败、ABA 问题、超宽 16 B+ 结构体静默退化全局锁池（LLVM `#73361`），以及 C++26 `<hazard_pointer>` 与 `<rcu>` 如何解决 Lock-Free UAF。
5. 真实上游并发演进与缺陷复盘（LLVM `#73361`、`#231475` libc++ 非对称线程栅栏、`#255074` AMDGPU 细粒度 FP64 原子静默丢失）与工程选型决策树。

---

## 1. 硬件真相：Store Buffer、x86-64 TSO 与 ARM64 弱内存序

### 1.1 为什么「x86 跑十年没炸，迁到 ARM64 就偶发读到半初始化对象」

现代多核 CPU 绝不是按源码顺序一行行直连主存的简单状态机。为了掩盖主存上百纳秒延迟，每个 CPU 核心与 L1 缓存之间都塞着一条私有的 Store Buffer（写缓冲区）与 Invalidate Queue（失效队列，物理硬件细节详见 Paul McKenney 权威著作 perfbook [[20]](https://mirrors.edge.kernel.org/pub/linux/kernel/people/paulmck/perfbook/perfbook.html) 与 Anthony Williams 经典指南 [[19]](https://www.manning.com/books/c-plus-plus-concurrency-in-action-second-edition)），再叠加编译器中端的指令重排，导致线程 T1 写下的两条内存赋值在线程 T2 眼里完全可能颠倒顺序：

```cpp
// 经典消息发布模式（若把 ready.store 错写成 relaxed，ARM64 下必出幽灵 bug）
int payload = 0;
std::atomic<int> ready{0};

// 线程 T1（生产者）
payload = 42;
ready.store(1, std::memory_order_release); // 必须 release

// 线程 T2（消费者）
while (ready.load(std::memory_order_acquire) == 0) {} // 必须 acquire
assert(payload == 42); // 由 Synchronizes-With -> Happens-Before 数学保证必为 42
```

如果粗心把 `release`/`acquire` 换成了 `relaxed`：

- 在 x86-64（TSO，Total Store Order [[3]](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)）上，硬件架构强保证「Store 不会越过先前的 Store（Store-Store 有序）、Load 不会越过先前的 Load（Load-Load 有序）」，只允许「后来的 Load 越过先前的 Store（Store-Load 乱序）」。因此只要编译器碰巧没重排，那段错用 `relaxed` 的代码在 x86 服务器上跑十年都可能风平浪静。
- 一旦服务迁移到 ARM64（如 AWS Graviton、Apple Silicon、鲲鹏）等弱内存序（Weakly Ordered [[4]](https://developer.arm.com/documentation/ddi0487/latest/)）服务器，硬件允许 Store Buffer 将 `ready = 1` 抢先刷入共享缓存、把 `payload = 42` 滞后，于是线程 T2 看到 `ready == 1` 后立刻去读 `payload`，当场读出旧值 `0` 或半初始化对象字段触发诡异崩溃。

只有严格配对 `store(memory_order_release)` 与 `load(memory_order_acquire)`（在 LLVM libc++ `libcxx/include/__atomic/atomic_sync.h` [[14]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__atomic/atomic_sync.h) 经由 Clang 降低为 LLVM IR `atomicrmw`/`store release`/`load acquire`，在 ARM64 上最终映射为带单向硬件屏障的 `stlr` 与 `ldar`），才能在 ISO C++ 内存模型里建立一条正式的 Synchronizes-With（同步于）边，进而推导出 `payload = 42` 严格 Happens-Before（先行发生于）`assert(payload == 42)`，同时封死编译器与多核 CPU 两层重排。更重要的是，Happens-Before 具有传递性：如果 T1 release 同步于 T2 acquire，T2 又 release 同步于 T3 acquire，那么 T1 在 release 之前的全部普通内存写入也自动对 T3 可见——这一传递公理正是构建多层无锁队列与链式任务交接的数学底座。

![为什么「x86 跑十年没炸，一迁 ARM64 就偶发读到半初始化对象」：Store Buffer 与乱序重排](assets/16-memory-model-atomics-happens-before/fig-02.svg)
*图 16-02：Store Buffer 在弱内存序下的重排风险，以及 `store(release)`（`stlr`）与 `load(acquire)`（`ldar`）建立跨线程 Happens-Before 的时序。*

### 1.2 1 亿次无竞争原子操作实算：`seq_cst` 10.8 倍的隐藏代价

很多工程规范为了省心干脆写「全用默认 `std::memory_order_seq_cst`」。这在绝大多数非热路径上完全正确且安全，但如果你正在打磨高频 SPSC 队列、自定义引用计数或并发哈希表，就必须看清 `seq_cst` 在 x86-64 上的真实指令代价（`calc/16.py`）：

【示意】1 亿次无竞争原子操作在不同指令集与内存序下的实算耗时：

- x86-64 `store(memory_order_release)`：因 TSO 硬件自带写写有序，Clang 直接发射一条普通 `mov` 指令，仅 ~0.6 ns/次（1 亿次 60.0 ms）。
- x86-64 `store(memory_order_seq_cst)`：为了满足全局唯一全序（禁止后续 Load 越过本次 Store），Clang 必须发射带隐式总线锁的 `xchg`（或 `mov + mfence`）清空本核 Store Buffer，单次耗时骤升至 ~6.5 ns（1 亿次 650.0 ms——整整比 `release` 慢 10.8 倍）。
- ARM64（ARMv8.1 LSE）：`load(relaxed)` 为普通 `ldr`（~0.5 ns）、`load(acquire)` 为 `ldar`（~1.2 ns）、`store(seq_cst)` 为 `stlr` + 全序约束（~4.8 ns）。

![x86-64 (TSO) vs ARM64 (弱内存序) 1 亿次无竞争原子操作耗时对比](assets/16-memory-model-atomics-happens-before/fig-01.svg)
*图 16-01：x86-64 TSO（`release` 0.6 ns vs `seq_cst` 6.5 ns，10.8 倍差）与 ARM64 LSE 1 亿次无竞争原子操作耗时对比（来源：`calc/16.py`）。*

---

## 2. 六大 `memory_order` 映射全表与伪共享 6.2 倍悬崖

### 2.1 四档主力内存序工程速查（以及为何不要碰 `consume`）

ISO C++ 定义了六种 `memory_order`，但其中 `memory_order_consume`（试图利用硬件数据依赖免去 `acquire` 屏障）因编译器在优化中极难精确追踪数据依赖而不被误折断，所有主流编译器（Clang/GCC/MSVC）实际上全部将其静默升级为 `memory_order_acquire`，且标准委员会已建议弃用（P0371R1 [[11]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0371r1.html)）。因此工程实战真正需要吃透的只有四档：

1. `memory_order_relaxed`：只保证单个原子变量自身的读写不可撕裂（无数据竞争 UB）与同一变量的修改序一致，不提供任何跨变量同步保证。典型用例：统计指标计数器、`std::shared_ptr` 强引用计数递增（见 [CPP-03](./03-raii-smart-pointers-control-blocks.md)）。
2. `memory_order_acquire`（用于 load）与 `memory_order_release`（用于 store）：并发工程的绝对主力。所有写完数据后「发布句柄/解锁」的动作都用 `release`，所有「抢锁/接手数据」后再读载荷的动作都用 `acquire`。
3. `memory_order_acq_rel`：专用于读-改-写原子操作（`fetch_sub`、`compare_exchange`），同时兼具获取与释放双向语义。典型用例：`shared_ptr` 递减引用计数归零前的同步（或者 `fetch_sub(release)` + 归零分支补 `atomic_thread_fence(acquire)`，即 libc++ 实测采用的高阶技巧）。
4. `memory_order_seq_cst`（默认值）：在 `acq_rel` 之上再附加一条全局单一总序——所有线程观察到的全部 `seq_cst` 操作顺序完全一致，专门用于多变量交叉互锁协议（如 Dekker/Peterson 算法、Work-Stealing Deque 顶部/底部双索引竞态）。

最后顺带立一条硬约束：永远不要用 `volatile` 替代 `std::atomic`。在 C++ 中，`volatile` 仅针对内存映射 I/O（MMIO）硬件寄存器与信号处理函数，它既不保证操作原子性，也不插入任何跨核内存屏障，且多线程对非原子 `volatile` 读写依然是明确的数据竞争 UB。

![C++ 六大 memory_order 语义强度与 x86-64 / ARM64 指令映射全表](assets/16-memory-model-atomics-happens-before/fig-03.svg)
*图 16-03：`relaxed`、`acquire`/`release`、`acq_rel` 与 `seq_cst` 在 x86-64 TSO 与 ARM64 LSE 下的汇编指令映射表。*

### 2.2 伪共享（False Sharing）：两个无关变量引发的 6.2 倍缓存行乒乓

即便你的内存序选得天衣无缝，只要忽视了 CPU 缓存一致性协议（MESI）的最小同步单位——64 字节缓存行（Cache Line），多线程扩展性仍可能瞬间归零：

```cpp
// 灾难布局：counter_a (offset 0) 与 counter_b (offset 8) 挤在同一条 64 B 缓存行
struct BadCounters {
    std::atomic<uint64_t> counter_a{0};
    std::atomic<uint64_t> counter_b{0};
};

// 正确布局：按 C++17 硬件破坏性干扰尺寸（64 B）各自独占缓存行
struct alignas(64) GoodCounters {
    alignas(64) std::atomic<uint64_t> counter_a{0};
    alignas(64) std::atomic<uint64_t> counter_b{0};
};
```

按 `calc/16.py` 实算两核各自执行 1 亿次 `fetch_add(1, std::memory_order_relaxed)`：当 `counter_a` 与 `counter_b` 紧邻处于同一条 64 B 缓存行时，核 0 每次写入都必须通过片上互连总线发出 RFO（Read For Ownership）将核 1 的 L1 缓存行置为 Invalid，紧接着核 1 又抢回去置废核 0——两核之间持续爆发剧烈的缓存行乒乓（Cache Line Ping-Pong），单次退化至 ~28.0 ns（总计 2,800 ms）；而用 `alignas(64)`（或 `std::hardware_destructive_interference_size` [[12]](https://en.cppreference.com/w/cpp/thread/hardware_destructive_interference_size)）拆开到两条独立缓存行后，两核各自长期持有 `Exclusive/Modified` 本地 L1 命中，单次压至 ~4.5 ns（总计 450 ms，立提 6.2 倍）。

![伪共享（False Sharing）6.2 倍性能悬崖：两个无关原子变量挤在同一 64 B 缓存行](assets/16-memory-model-atomics-happens-before/fig-04.svg)
*图 16-04：同一 64 B 缓存行 MESI RFO 乒乓（2,800 ms）与 `alignas(64)` 隔离（450 ms，快 6.2 倍）对照（来源：`calc/16.py`）。*

---

## 3. 无锁编程三大暗礁、Lock-Free 假象与 C++26 Hazard/RCU

### 3.1 CAS 伪失败、ABA 问题与超宽结构体退化全局锁池

手写无锁（Lock-Free）数据结构是 C++ 并发里最容易「单元测试全绿、线上压测半小时必崩」的深水区，三大经典暗礁几乎人人必踩：

1. `compare_exchange_weak` vs `compare_exchange_strong`：在 ARM64 早期 LL/SC（Load-Linked `ldxr` / Store-Conditional `stxr`）架构上，哪怕内存值根本没被别的线程修改，一次时钟中断或同缓存行抖动也会导致 `stxr` 偶发返回失败（Spurious Failure）。因此放在 `while (!head.compare_exchange_weak(...))` 重试循环里时优先用 `weak`（省去内层冗余重试）；而单次条件判定 `if (flag.compare_exchange_strong(...))` 必须用 `strong`。
2. ABA 问题与安全内存回收（SMR，Safe Memory Reclamation）：设想一个无锁栈 `head -> A -> B`，线程 T1 刚读出 `head == A` 和 `A->next == B` 就被操作系统暂停；期间线程 T2 连续弹出 `A`、`B`，把 `B` `delete` 掉，又把地址恰好复用的 `A` 重新压回栈顶；此时 T1 苏醒执行 `CAS(head, A, B)`——由于栈顶指针依然等于 `A`，CAS 居然误判成功，把已经释放的悬垂地址 `B` 写成了新栈顶，瞬间引发严重 UAF。
3. 超宽结构体「假无锁」陷阱：`std::atomic<MyStruct>` 允许包裹任意平凡可拷贝类型，但 x86-64 原生只支持到 8 B（以及开启 `-mcx16` 时的 16 B `cmpxchg16b`；ARM64 LSE2 支持 16 B `casp`）。一旦 `sizeof(MyStruct) > 16`（或未开 `-mcx16`），编译器不会报错，而是静默将其退化为对外部 `libatomic` 运行时里一张全局哈希互斥锁表的加锁调用。不仅性能比普通 `std::mutex` 还差，而且常引发链接期缺符号错误（如下节 LLVM `#73361`）。凡是依赖真硬件无锁的声明，务必紧跟一行 `static_assert(std::atomic<T>::is_always_lock_free);`。
4. 无锁并不等于无等待（Wait-Free），更不自动等于高吞吐：在 64 核同时对单一热点原子变量疯狂执行 CAS 自旋的极端高争抢场景下，63 个核的 CAS 全部失败重来，片上互连总线的缓存行失效风暴反而会让吞吐呈急剧下降；此时采用按核分片（Per-Core Sharding）、扁平合并（Flat Combining）或退回到带内核阻塞的 `futex` 同步原语（[CPP-17](./17-mutex-futex-condition-variable-latch.md)），往往比盲目无锁快出一个数量级。

![无锁编程三大经典暗礁：CAS 伪失败（weak vs strong）、ABA 问题与内存安全回收](assets/16-memory-model-atomics-happens-before/fig-05.svg)
*图 16-05：无锁栈在并发弹出与地址复用下触发 ABA 悬垂指针的完整时序，以及 Tagged Pointer + C++26 Hazard/RCU 解法。*

![非对齐/超宽原子（如 16 B 结构体）静默退化为全局互斥锁池的隐藏坑](assets/16-memory-model-atomics-happens-before/fig-06.svg)
*图 16-06：1–8 B、16 B（`-mcx16` / `casp`）与 >16 B `std::atomic<T>` 的硬件无锁支持与静默全局锁退化对比。*

### 3.2 C++26 `<hazard_pointer>` 与 `<rcu>` 终结十年手写时代

为了彻底根治无锁数据结构的 ABA 与安全内存回收难题，ISO C++26 正式将工业界验证了二十年的两套延迟回收机制纳入标准库：

- Hazard Pointers（险象指针，P2530R3 [[5]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2530r3.html)）：读者在解引用共享节点指针前，先把该地址写进自己线程私有的险象指针槽位公告「我正在读此节点，暂勿释放」；写者移除旧节点后不立即 `delete`，而是交给 `retire()` 延迟队列，待确认无任何线程的险象槽指向它时再安全析构回收，单线程卡死也不阻塞全局内存回收。
- RCU（Read-Copy-Update，P2545R4 [[6]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2545r4.html)）：源自 Linux 内核的读多写少神器，读者进入 `std::rcu_obj_base` 读临界区几乎零原子写开销（配合非对称栅栏连硬件屏障都可省去），写者复制一份新配置原子切换指针，通过 `rcu_synchronize()` / `rcu_retire()` 等待所有旧读者越过宽限期（Grace Period）后再批量回收旧版本。在大型服务的路由表、黑白名单、特征词典与模型权重热切换场景里，RCU 能够同时做到「百万 QPS 读路径零锁零原子争抢」与「毫秒级配置热更新零内存泄漏」，把并发读扩展性推向硬件物理极限。

需要特别提醒的是，无论是 Hazard Pointers 还是 RCU，它们解决的都是「并发读无锁访问 + 安全延迟析构」问题，并不负责协调多个写者之间的冲突：写侧仍然需要一把普通的 `std::mutex` 串行化更新，或者通过单一后台配置刷新线程完成复制与指针切换。这种「读侧无锁 + 写侧加锁」的混合架构，往往比试图把读和写全都做成全无锁 CAS 简洁十倍、稳健百倍，也是工业界绝大多数高性能 C++ 服务真正落地的并发最佳实践。此外，在审视内存序代码时切记一个重要区分：`std::atomic_thread_fence(memory_order)` 独立内存栅栏比附着在原子操作上的内存序语义更强，但在大多数场景下，直接将 `release`/`acquire` 写在对应的 `store`/`load` 原子调用上既能给 ARM64 生成更紧致的单条 `stlr`/`ldar`（免去全局 `dmb ish` 全屏障），又能让 ThreadSanitizer 更精准地识别同步边，避免不必要的误报或性能回退。

---

## 4. 【公开记录】`libatomic`、非对称栅栏与异构 GPU 原子的三起上游记录

【公开记录】围绕 C++ 原子原语与底层硬件的对接，LLVM 社区近年留下了三起覆盖工具链链接、内核加速与异构计算边界的典型真实记录：

1. Clang 默认不自动链接 `libatomic` 导致 16 B 原子符号未定义（`llvm/llvm-project#73361`，2023-11-24 [[7]](https://github.com/llvm/llvm-project/issues/73361)）：开发者在跨架构或未显式传入 `-mcx16` 的 x86-64 目标上使用 16 B `std::atomic<Pair>`，编译完全通过，链接时却突然爆出 `undefined reference to __atomic_load_16`——因为 Clang 驱动默认不自动追加 `-latomic`，迫使工程团队要么显式补齐 `-mcx16`（启用硬件 `cmpxchg16b`），要么显式链接 `-latomic`。
2. libc++ 引入内部非对称线程栅栏加速读多写少原语（`llvm/llvm-project#231475`，2026-10-13 [[8]](https://github.com/llvm/llvm-project/issues/231475)）：libc++ 上游在 2026 年 10 月提交了基于操作系统 `sys_membarrier` [[15]](https://man7.org/linux/man-pages/man2/membarrier.2.html) 的内部非对称线程栅栏辅助设施 PR（评审中）——将读多写少临界区中原本每次读都要付出的硬件内存屏障，整体转移为低频写侧的一次内核级 IPI 全局同步，让读侧退化为纯粹的编译器屏障（0 硬件开销），这正是现代 RCU 与高性能并发库的核心底层武器。
3. 预编译 AMDGPU 原子库误带粗粒度元数据静默丢弃 FP64 原子（`llvm/llvm-project#255074`，2026-12-22 [[9]](https://github.com/llvm/llvm-project/issues/255074)）：2026 年 12 月下旬披露，预编译的 AMDGPU `libclc`/`libspirv` 原子内置函数硬编码了 `!amdgpu.no.fine.grained.memory` 元数据，导致运行在 `gfx90a` 托管/细粒度共享内存上的双精度浮点原子操作被硬件静默丢弃——揭示出在 CPU+GPU 异构并发时代，内存模型契约正从多核 CPU 延伸向全域异构系统范围（System-Scope Atomics）。

![原子操作、ARM64 与 GPU/libc++ 内存模型的三起真实上游缺陷与演进复盘](assets/16-memory-model-atomics-happens-before/fig-07.svg)
*图 16-07：LLVM `#73361`、`#231475` 与 `#255074` 三起原子原语与异构内存模型真实上游记录复盘。*

工程日常选择内存序与排查并发数据竞争，严格遵循四步决策树即可远离 99% 的隐蔽坑：独立指标统计用 `relaxed + alignas(64)`；生产者-消费者单向发布严格配对 `release`/`acquire`；涉及多变量全局总序或跨 ARM64 迁移先保默认 `seq_cst` 并全量跑 TSan [[13]](https://clang.llvm.org/docs/ThreadSanitizer.html) 与 ARM64 实机压测；普通临界区先用 `std::mutex` 或分片锁，切勿在未验证瓶颈前盲目手写无锁结构。

![C++ 原子内存序选型与并发异常排查树](assets/16-memory-model-atomics-happens-before/fig-08.svg)
*图 16-08：覆盖 `relaxed`、`release/acquire`、`seq_cst` 与 `std::mutex` 权衡的四步内存序决策树。*

---

## 5. 演进全景：从无模型的 `volatile` 到 C++11 形式化与 C++26 Hazard/RCU

二十年来 C++ 并发内存模型走过了从混乱走向数学严谨的四代征程：

1. 1998–2010（无标准内存模型的蛮荒期）：依赖平台内联汇编与错误滥用 `volatile`，在多核乱序面前漏洞百出。
2. 2011（C++11 Happens-Before 奠基）：建立六档 `memory_order` 与 `std::atomic`，成为跨语言并发模型的共同基石（参见 Herb Sutter 经典讲座 `atomic<> Weapons` [[10]](https://herbsutter.com/2013/02/11/atomic-weapons-the-c-memory-model-and-modern-hardware/)）。
3. 2017–2020（`atomic_ref` 与 `atomic::wait`）：C++20 补齐对外部普通对象的原子视图、原子浮点运算以及内核 `futex` 阻塞等待接口（详见 [CPP-17](./17-mutex-futex-condition-variable-latch.md)），同时 C++26 正式清理早已弃用的 `shared_ptr` 自由原子访问旧 API（P2869R4 / LLVM `#194544` [[16]](https://github.com/llvm/llvm-project/issues/194544)）。
4. 2024–2026（C++26 Hazard Pointers、RCU 与异构细粒度原子）：标准库补齐安全无锁回收最后一块拼图，非对称栅栏与 CPU/GPU 统一内存模型成为下一代并发核心战场。

![C++ 并发内存模型二十年演进：从蛮荒 volatile 到 C++11 形式化与 C++26 Hazard/RCU](assets/16-memory-model-atomics-happens-before/fig-09.svg)
*图 16-09：1998 至 2026 年 C++ 并发内存模型从 `volatile` 蛮荒期到 C++26 Hazard/RCU 的四代演进。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 永远禁止用 `volatile` 实现多线程同步或标志位轮询：一律替换为 `std::atomic<T>`，并在代码评审中把任何用于线程通信的 `volatile` 视作阻断级缺陷。
- [ ] 默认使用 `std::memory_order_seq_cst` 保证第一性正确性；仅在 `perf` 证明原子存储成为明确热点时，才将「单向数据发布/消费」降级为成对的 `release` / `acquire`（x86-64 可斩获 ~10.8 倍加速），且每一处非默认内存序必须配一行注释写明与之配对的对端原子操作。
- [ ] 所有在多核间高频修改的独立原子变量（如分片计数器、无锁队列 `head` 与 `tail` 索引）强制用 `alignas(64)`（或 `std::hardware_destructive_interference_size`）隔离在不同缓存行，并用 `perf c2c` 巡检生产热点的 HITM 伪共享指标。
- [ ] 对所有期望硬件无锁的 `std::atomic<T>`（特别是 16 B Tagged Pointer）紧跟 `static_assert(std::atomic<T>::is_always_lock_free);`，在 x86-64 构建脚本显式确认 `-mcx16`（或 `-march=x86-64-v2` 及以上），防止静默退化到全局锁池或触发 `#73361` 链接失败。
- [ ] 凡是存在自定义无锁结构或 `relaxed`/`acquire`/`release` 优化的服务，CI 必须同时跑通 ThreadSanitizer（`-fsanitize=thread`）与 ARM64 实机高并发压力测试：借助弱内存序真机把 x86 TSO 掩盖数年的同步漏洞一次性炸出来。
- [ ] CAS 自旋重试循环（`while (...)`）优先使用 `compare_exchange_weak` 避免 ARM64 双重重试，单次一次性判等操作必须使用 `compare_exchange_strong` 防伪失败；自旋空等期间插入硬件退避指令（x86 `_mm_pause()` / ARM64 `yield`）降低流水线功耗与总线争抢。
- [ ] 严禁在无成熟内存回收机制（Tagged Pointer + Hazard Pointers / RCU / Epoch-Based Reclamation）的前提下直接对并发无锁链表/栈节点调用 `delete`：优先复用 Folly、Abseil、Boost.Lockfree 或 C++26 `<hazard_pointer>`/`<rcu>` 标准设施。
- [ ] 注意 `std::atomic` 的复合运算陷阱：`a = a + 1;` 是两次独立的原子读与原子写（非原子递增），必须写 `a.fetch_add(1, order)` 或 `++a`；同理，同时读两个独立原子变量并不具备整体原子快照语义。
- [ ] 在 ARM64 服务器（Graviton2/3/4、鲲鹏等）构建 C++ 服务时，显式启用 `-march=armv8.2-a`（含 ARMv8.1 LSE 大系统扩展），让 `fetch_add`/`CAS` 生成单条无循环 `ldaddal`/`casal` 硬件指令，多核高争抢下吞吐往往较老式 LL/SC 提升 2–5 倍。
- [ ] 对极其关键的无锁状态机或自旋原语，借助模型检测工具（如 CDSChecker [[17]](http://plrg.ics.uci.edu/c11tester/) 或 GenMC [[18]](https://plv.mpi-sws.org/genmc/)）穷举所有合法 C++11 弱内存序交错路径，在上线前用形式化验证消除百万分之一概率的幽灵竞态。

---

## 参考文献

[1] Hans-J. Boehm — Threads Cannot Be Implemented as a Library (PLDI 2005 / HPL-2004-209). [https://www.hpl.hp.com/techreports/2004/HPL-2004-209.pdf](https://www.hpl.hp.com/techreports/2004/HPL-2004-209.pdf)

[2] cppreference — `std::memory_order` & C++ Memory Model (`Synchronizes-With`, `Happens-Before`). [https://en.cppreference.com/w/cpp/atomic/memory_order](https://en.cppreference.com/w/cpp/atomic/memory_order)

[3] Intel 64 and IA-32 Architectures Software Developer's Manual — Vol. 3A Section 9.2 Memory Ordering (TSO). [https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html)

[4] Arm Architecture Reference Manual for A-profile Architecture — Weakly Ordered Memory Model & ARMv8.1 LSE Atomics (`ldar`, `stlr`, `ldaddal`, `casal`). [https://developer.arm.com/documentation/ddi0487/latest/](https://developer.arm.com/documentation/ddi0487/latest/)

[5] ISO C++26 Paper P2530R3 — Hazard Pointers for C++26. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2530r3.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2530r3.html)

[6] ISO C++26 Paper P2545R4 — Read-Copy Update (RCU) for C++26. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2545r4.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2023/p2545r4.html)

[7] LLVM Issue `#73361` — `clang does not automatically link atomic builtins (libatomic)` (2023). [https://github.com/llvm/llvm-project/issues/73361](https://github.com/llvm/llvm-project/issues/73361)

[8] LLVM PR `#231475` — `[libc++] Add an internal asymmetric thread fence helper` (2026, open). [https://github.com/llvm/llvm-project/issues/231475](https://github.com/llvm/llvm-project/issues/231475)

[9] LLVM Issue `#255074` — `[libclc][AMDGPU] Precompiled AMDGPU libclc/libspirv atomic builtins bake !amdgpu.no.fine.grained.memory, silently dropping FP64 atomics on gfx90a` (2026). [https://github.com/llvm/llvm-project/issues/255074](https://github.com/llvm/llvm-project/issues/255074)

[10] Herb Sutter — `atomic<>` Weapons: The C++ Memory Model and Modern Hardware (C++ and Beyond). [https://herbsutter.com/2013/02/11/atomic-weapons-the-c-memory-model-and-modern-hardware/](https://herbsutter.com/2013/02/11/atomic-weapons-the-c-memory-model-and-modern-hardware/)

[11] ISO C++ Paper P0371R1 — Temporarily Discourage `memory_order_consume`. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0371r1.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0371r1.html)

[12] cppreference — `std::hardware_destructive_interference_size` (C++17 Cache Line Alignment). [https://en.cppreference.com/w/cpp/thread/hardware_destructive_interference_size](https://en.cppreference.com/w/cpp/thread/hardware_destructive_interference_size)

[13] Clang Documentation — ThreadSanitizer (TSan) Data Race Detector. [https://clang.llvm.org/docs/ThreadSanitizer.html](https://clang.llvm.org/docs/ThreadSanitizer.html)

[14] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__atomic/atomic_sync.h` (C++20 atomic sync & memory order lowering). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__atomic/atomic_sync.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__atomic/atomic_sync.h)

[15] Linux Programmer's Manual — `membarrier(2)` System Call (Asymmetric Memory Barriers). [https://man7.org/linux/man-pages/man2/membarrier.2.html](https://man7.org/linux/man-pages/man2/membarrier.2.html)

[16] LLVM PR `#194544` — `[libc++][atomics] P2869R4: Remove Deprecated shared_ptr Atomic Access APIs from C++26` (2026). [https://github.com/llvm/llvm-project/issues/194544](https://github.com/llvm/llvm-project/issues/194544)

[17] Brian Norris & Brian Demsky — CDSChecker / C11Tester: Checking Concurrent Data Structures Written with C/C++11 Atomics. [http://plrg.ics.uci.edu/c11tester/](http://plrg.ics.uci.edu/c11tester/)

[18] Michalis Kokologiannakis et al. — GenMC: A Model Checker for Weak Memory Models (MPI-SWS). [https://plv.mpi-sws.org/genmc/](https://plv.mpi-sws.org/genmc/)

[19] Anthony Williams — C++ Concurrency in Action (2nd Edition, Chapters 5 & 7). [https://www.manning.com/books/c-plus-plus-concurrency-in-action-second-edition](https://www.manning.com/books/c-plus-plus-concurrency-in-action-second-edition)

[20] Paul E. McKenney — Is Parallel Programming Hard, And, If So, What Can You Do About It? (perfbook). [https://mirrors.edge.kernel.org/pub/linux/kernel/people/paulmck/perfbook/perfbook.html](https://mirrors.edge.kernel.org/pub/linux/kernel/people/paulmck/perfbook/perfbook.html)

---

[← 上一篇：CPP-15 RTTI、`type_info`、`dynamic_cast` 源码与二进制 ABI 演进困境](./15-rtti-typeinfo-dynamic-cast-abi-stability.md) · [目录](./README.md) · [下一篇：CPP-17 `std::mutex`、`futex`、条件变量、`std::latch` 与 C++20 `atomic::wait` →](./17-mutex-futex-condition-variable-latch.md)
