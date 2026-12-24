# CPP-13｜内存管理、异常机制与运行时库｜内存分配器、PMR 多态分配、`tcmalloc`、`jemalloc` 与碎片治理

> **一句话**：在现代多核 C++ 服务端程序里，默认 glibc `ptmalloc2` 往往是隐藏最深的吞吐与内存双杀手——16 线程争抢下每次 32 B 分配释放耗时 ~45 ns，而换用 `tcmalloc`（Linux `rseq` Per-CPU 缓存，将 2,000 线程 / 64 核闲置缓存内存从 7.81 GiB 猛压 62.5 倍至 128 MiB）或 `jemalloc`（12.5% 几何分档将 1,032 B 内部碎片从 49.6% 降至 10.4%）可立刻把快路径拉进 ~12 ns；对单请求内海量短生命周期小对象，C++17 `std::pmr::monotonic_buffer_resource` 更以 1.8 ns 单次指针加法实现 25 倍于 glibc 的分配速度与零外部碎片，但若违背「池必须先于容器声明」的析构次序（如 libc++ `#227072`），就会瞬间引发 Use-After-Free。
>
> 🎯 **适用读者**：遇到高并发 C++ 服务 CPU 热点卡在 `malloc`/`free`、线上进程 RSS 几天内翻倍却查不出内存泄漏，或想彻底读懂 `operator new`/`delete` 对齐与 Sized Deallocation ABI、`std::pmr` 源码（`libcxx/src/memory_resource.cpp`、`libstdc++-v3/src/c++17/memory_resource.cc`）、Google `tcmalloc` 与 `jemalloc` 底层设计的系统工程师。

## 导读

写业务代码时，`new`/`std::make_unique` 与 `std::vector::push_back` 看起来就像空气一样理所当然。可只要服务部署到 64 核以上服务器、扛起每秒几十万次 RPC 流量，通用堆分配器立刻会从幕后冲到故障第一现场：要么 `perf` 火焰图里 `ptmalloc2` 的 Arena 互斥锁吞掉 20% 以上 CPU，要么明明监控统计业务活对象只有 4 GiB，容器 RSS 却一路涨到 14 GiB 触发 OOMKill——这既不是传统的「忘了 `delete`」，也不是内核页缓存，而是多线程堆分配器下的内部碎片、外部碎片与闲置缓存驻留共同酿成的结构性浪费。

本篇锚定 LLVM libc++ 23.1.8（`libcxx/src/memory_resource.cpp`）、GCC libstdc++ 16.2.0（`libstdc++-v3/src/c++17/memory_resource.cc`）、Google `tcmalloc`（Linux `rseq` Per-CPU Slab 与 Temeraire 大页分配器）、`jemalloc` 与 `mimalloc`，按「机制 → 源码 → 演进」系统拆解现代 C++ 内存分配五层硬核架构：

1. 三级分配速度代差与 C++14/17 `operator new/delete` ABI 进化：剖析 100 万次 32 B 分配从 glibc（45.0 ms）到 `tcmalloc`/`jemalloc`（12.0 ms，3.8 倍）再到 PMR 线性池（1.8 ms，25.0 倍）的底层成因，以及 Sized Deallocation 与 `std::align_val_t` 如何省去页表反查。
2. C++17 PMR（Polymorphic Memory Resources）源码精读：逐行拆解 `libcxx/src/memory_resource.cpp:35-128` 的 `memory_resource` 虚接口、`monotonic_buffer_resource` 栈缓冲线性分配与 `unsynchronized_pool_resource` 分档复用，讲清容器与内存池声明次序硬约束。
3. 四大生产通用分配器内核剖析：拆解 `glibc ptmalloc2`、`tcmalloc`（`rseq` Per-CPU Slab 较 Per-Thread 省 62.5 倍缓存内存）、`jemalloc`（12.5% Size Class 与 `dirty_decay_ms` 衰减归还）与 `mimalloc`（页分片无锁释放队列）的核心差异。
4. 真实上游缺陷与线上碎片治理：复盘 `tcmalloc#2038/#2040`、`jemalloc#1832/#1740` 与 `llvm#227072` 三起公开记录，并给出从全局替换、`jeprof`/heap profile 采样到局部 PMR Arena 的完整排障树与 Runbook。

---

## 1. 从 45 ns 到 1.8 ns：C++ 堆分配的三级性能代差与 ABI 契约

### 1.1 为什么 100 万次 32 B 分配会有 25 倍耗时鸿沟

很多工程师低估了一次 `malloc`/`free` 在多核高并发下的真实成本。每当线程调用 `operator new(32)`，它并不是直接找 Linux 内核要 32 字节（一次 `mmap`/`brk` 系统调用动辄上千纳秒，且粒度最小 4 KiB），而是进入用户态堆分配器寻找一块空闲槽位。

【示意】按 `calc/13.py` 在 16 线程并发处理请求级短生命周期 32 B 小对象的典型开销模型，对比 100 万次分配释放总耗时：

- `glibc ptmalloc2`（默认分配器，存在 Arena 锁争抢与边界标记合并开销）：平均 ~45.0 ns/对，100 万次合计约 45.0 ms。
- Google `tcmalloc`（Per-CPU Slab）或 `jemalloc`（`tcache` 线程缓存无锁快路径）：平均 ~12.0 ns/对，100 万次合计约 12.0 ms（较 glibc 快 3.8 倍）。
- `std::pmr::monotonic_buffer_resource`（请求级线性 Bump Pointer Arena，配栈上初始缓冲区）：单次分配只需把当前游标指针加上对齐后的 32 字节，耗时约 1.8 ns；请求结束时直接丢弃整块缓冲区，单对象 `deallocate` 是彻底的空操作（0 ns），100 万次合计仅 1.8 ms（较 glibc 快 25.0 倍）。

![100 万次 32 B 短生命周期小分配耗时对比：glibc malloc、tcmalloc 与 PMR 线性池](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-01.svg)
*图 13-01：16 线程高并发下 100 万次 32 B 请求级分配释放，在 glibc、`tcmalloc`/`jemalloc` 与 PMR 线性池间的耗时对比（来源：`calc/13.py`）。*

### 1.2 C++14 Sized Deallocation 与 C++17 Over-Aligned Allocation

现代 C++ 在语言与 ABI 层面为底层分配器补上了两项极其关键的高性能接口：

1. C++14 Sized Deallocation（N3778 [[6]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2013/n3778.htm)，编译标志 `-fsized-deallocation`）：传统 `operator delete(void* ptr)` 只传回一个孤零零的裸指针，分配器为了知道应该把这块内存塞回哪一个 Size Class 空闲链表，不得不拿 `ptr >> 12` 去查一张覆盖整个 48 位虚拟地址空间的多级基数树（PageMap），在内存压力大时极易触发一次额外的 L3 Cache Miss。C++14 起，当编译器在 `delete p` 或 `std::allocator::deallocate` 处静态已知对象字节大小时，直接调用 `operator delete(void* ptr, std::size_t size)`，`tcmalloc`/`jemalloc` 凭 `size` 一步查数组即可定位档位，彻底绕过 PageMap 页表反查。
2. C++17 Over-Aligned Allocation（P0035R4 [[7]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0035r4.html)）：C++11 引入了 `alignas(64)`（比如为防伪共享对齐到 64 B 缓存行，或为 AVX-512 对齐到 64 B 向量边界），但早期 `operator new` 只保证返回 `alignof(std::max_align_t)`（通常 16 B）对齐的地址，导致 `new alignas(64) Foo` 暗藏未对齐崩溃。C++17 正式增设 `operator new(std::size_t count, std::align_val_t al)` 与配对的 `operator delete(void* ptr, std::size_t sz, std::align_val_t al)`，从语言层原生地打通了宽向量与缓存行对齐分配。

![C++17 对齐分配与 C++14 Sized Deallocation：从 operator new 到底层页释放](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-06.svg)
*图 13-06：C++17 对齐分配、C++14 Sized Deallocation 跳过 PageMap 反查与底层 `madvise` 物理页归还时序。*

---

## 2. C++17 PMR 多态内存资源源码拆解

### 2.1 为什么老式 `std::allocator<T>` 难以落地业务代码

在 C++17 之前，如果你想给某个局部 `std::vector<std::string>` 换上一个自定义栈内存池，必须把自定义分配器类型塞进模板参数里：`std::vector<std::string, MyArenaAlloc<std::string>>`。结果灾难来了：它和标准的 `std::vector<std::string>` 是两个完全不同的 C++ 类型。所有接收 `const std::vector<std::string>&` 的工具函数、RPC 序列化接口与单元测试全都无法直接传参，迫使工程团队要么全仓模板化污染编译时间，要么无奈放弃自定义内存池。

C++17 `<memory_resource>` [[5]](https://en.cppreference.com/w/cpp/header/memory_resource) 用极其优雅的类型擦除化解了这一僵局。翻开 LLVM libc++ `libcxx/include/memory_resource` [[19]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/memory_resource)、`libcxx/src/memory_resource.cpp` [[1]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory_resource.cpp)（行 35–128）与 GCC libstdc++ `libstdc++-v3/src/c++17/memory_resource.cc` [[2]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/src/c%2B%2B17/memory_resource.cc)：

- 所有内存资源继承自同一个非模板抽象基类 `std::pmr::memory_resource`，暴露三个 NVI（非虚接口）受保护虚方法：`do_allocate(bytes, align)`、`do_deallocate(p, bytes, align)` 与 `do_is_equal`。
- 所有 PMR 容器（`std::pmr::vector<T>`、`std::pmr::unordered_map<K, V>`、`std::pmr::string`）都固定使用同一个分配器类型 `std::pmr::polymorphic_allocator<T>`——内部仅保存一个 8 B 指针 `memory_resource* __res_`。无论底层接的是栈上线性池、分档对象池还是全局 `new_delete_resource()`（`memory_resource.cpp:83`），容器对外的静态类型签名 100% 统一。
- `std::pmr::polymorphic_allocator` 还内建了递归分配器传播（Uses-Allocator Construction）：给 `std::pmr::vector<std::pmr::string>` 传入一个请求级 `monotonic_buffer_resource`，连同向量里每一个长字符串的字符缓冲区也会自动从同一块请求内存池分配，绝不会偷偷漏回全局 `malloc`。同时要注意一个容易忽略的细节：`std::pmr::polymorphic_allocator` 的移动/拷贝传播特性（POCMA/POCCA）全部为 `false`，当两个绑定了不同上游内存资源的 `pmr::vector` 发生 `swap` 或移动赋值时，必须回退为逐元素拷贝以保证内存归属不被破坏——因此若跨作用域传递容器，应确保双方绑定同一资源实例，或者用 `std::pmr::get_default_resource()` 做统一托底。

在性能取舍上，PMR 引入了虚函数派发（每次容器扩容或链表插节点多一次间接虚调用，约 1–2 ns），但对于 `std::pmr::vector` 这种仅在几何倍增扩容时才触发分配的连续容器，10,000 次 `push_back` 里总共只发生十几次虚调用，微乎其微；而它换回来的却是零全局锁、25 倍分配提速、极高的 L1/L2 数据缓存局部性（同一请求的全部节点紧密挤在同一块连续栈/Arena 内存里）以及整块释放消除外部碎片。

```cpp
void handle_rpc(const RawPacket& pkt) {
    alignas(64) std::byte stack_buf[4096];
    // 铁律：内存资源必须先于所有使用它的 PMR 容器声明，确保容器先析构、池后释放
    std::pmr::monotonic_buffer_resource arena(
        stack_buf, sizeof(stack_buf), std::pmr::new_delete_resource());
    std::pmr::vector<std::pmr::string> tokens(&arena);
    parse_tokens(pkt, tokens); // 99% 小请求命中 4 KiB 栈缓冲，0 次全局 malloc！
}
```

### 2.2 三种内置 PMR 资源的组合拳

标准库直接提供了三把开箱即用的组合积木，可像滤网一样层层串联：

1. `monotonic_buffer_resource`（单调线性池）：只增不减的 Bump Pointer，最适合有清晰边界的短生命周期任务（一次 HTTP/RPC 请求、一帧游戏逻辑、一次 SQL 查询计划构建）；优先消耗栈上预留缓冲区，溢出时按倍增几何因子向上游申请整块 Chunk，析构时一次性整块退还上游。
2. `unsynchronized_pool_resource`（`memory_resource.cpp:128`）与 `synchronized_pool_resource`（分档对象池）：内部按大小档位维护多条 Slab 空闲链表，专门治理 `std::pmr::list`、`std::pmr::map` 等频繁插入删除节点的长生命周期容器，可将其上游再接到一个 `monotonic_buffer_resource` 实现「高频复用 + 批回收」。
3. `null_memory_resource()`（`memory_resource.cpp:60`，`do_allocate` 直接抛 `std::bad_alloc`）：作为上游兜底用于硬实时或内存预算严格封顶的场景，一旦超出预分配缓冲区立刻精准失败，绝不偷偷向操作系统透支堆内存。

![C++17 PMR 多态内存资源分层架构：栈缓冲 → monotonic_buffer → 上游兜底](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-02.svg)
*图 13-02：`pmr::vector`/`map` 经 `monotonic_buffer_resource` 与 `unsynchronized_pool_resource` 分层命中栈缓冲或上游堆的时序。*

---

## 3. 四大生产通用分配器内核对比与碎片量化

### 3.1 `tcmalloc` 的 `rseq` Per-CPU Slab：62.5 倍缓存瘦身

Google `tcmalloc` [[3]](https://github.com/google/tcmalloc) 在过去十几年完成了从「Per-Thread Cache」到「Per-CPU Cache」的代际跃升。老一代线程缓存架构有一个在现代微服务里极其致命的弱点：假设一台 64 核物理机上的 C++ 服务开了 2,000 个工作线程（I/O 阻塞池、RPC 协程/线程混合），每个线程缓存上限哪怕只有 4 MiB，闲置在休眠线程里的堆缓存就会白白吞掉 `2,000 × 4 MiB = 8,000 MiB = 7.81 GiB` 内存（`calc/13.py`）。

Google 与 Linux 内核社区合作引入 rseq（Restartable Sequences，可重启序列，Linux 4.18+ [[15]](https://man7.org/linux/man-pages/man2/rseq.2.html)）后，新一代 `tcmalloc`（配置细节见官方调优指南 [[20]](https://google.github.io/tcmalloc/tuning.html)）把最前端的无锁小对象缓存从「绑定线程」改为「绑定物理逻辑 CPU 核」：一段极短的汇编临界区直接读写当前 CPU 编号对应的连续 Slab 数组，无须任何昂贵的 `lock cmpxchg` 原子指令；万一执行中途恰好被操作系统抢占切核，内核检测到指令指针落在 `rseq` 区间便自动把 PC 拨回起点安全重试。结果令人震撼：64 核 × 每核 2 MiB Per-CPU Slab，哪怕进程里挂着 2,000 个甚至 10,000 个线程，前端缓存总内存严格锁死在 128 MiB——整整瘦身 62.5 倍。

反观 Linux 默认的 glibc `ptmalloc2`（`malloc/malloc.c` [[9]](https://sourceware.org/git/?p=glibc.git;a=blob;f=malloc/malloc.c)），尽管近年也补充了每线程 64 槽的 `tcache` 与最多 `8 × CPU 核数` 的多 Arena 池，但它底层仍沿用源自 Doug Lea `dlmalloc` 的边界标记（Boundary Tag）与 `fastbin`/`unsorted bin`/`small bin` 链表体系：一旦遇到「大请求突发分配 → 随后只留极少数长寿小对象位于 `brk` 堆顶」，主 Arena 的堆顶高水位根本无法收缩归还内核，且当线程数远超 Arena 上限或跨线程频繁释放时，Arena 互斥锁争抢立刻浮现。

![tcmalloc Per-Thread 缓存 vs Linux rseq Per-CPU 缓存：62.5 倍内存瘦身](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-03.svg)
*图 13-03：2,000 线程 / 64 核服务器上旧式 Per-Thread 缓存（7.81 GiB）与 `tcmalloc` `rseq` Per-CPU Slab（128 MiB，省 62.5 倍）对照（来源：`calc/13.py`）。*

### 3.2 `jemalloc` 几何 Size Class 与内部/外部碎片治理

Meta（Facebook）与 FreeBSD 等系统长期大规模依赖的 `jemalloc`（Jason Evans 经典设计论文 [[18]](https://people.freebsd.org/~jasone/jemalloc/bsdcan2006/jemalloc.pdf) 与开源实现 [[4]](https://github.com/jemalloc/jemalloc)），最强核心手段在于极致的长期运行碎片控制与原生堆内存画像能力（`jeprof`）：

- 精细 Size Class 几何分档压制内部碎片：如果分配器只按 2 的幂（16、32、...、1024、2048 B）切档，业务申请一个 1,032 B（1 KiB 载荷 + 8 B 头部）的对象会被向上取整到 2,048 B，白白浪费 1,016 B（内部碎片率高达 49.6%）。`jemalloc` 在每个 2 的幂区间内细切 4 个等差子档位（例如 1024、1152、1280、1536、1792、2048 B），申请 1,032 B 仅向上取整到 1,152 B，仅浪费 120 B（内部碎片率压至 10.4%，最坏情况严格收敛在 ~12.5% 以内，`calc/13.py`）。
- 双阶衰减页归还（`dirty_decay_ms` / `muzzy_decay_ms`）：释放后的空闲页不会立刻调用昂贵的 `madvise(MADV_DONTNEED)` 引发内核 TLB Shootdown 风暴，而是先留在 `dirty` 池等待热复用；超过 `dirty_decay_ms`（默认 10 s）后批量通过 `madvise` 归还物理页帧给操作系统，显著压低长期运行 RSS。在高并发低延迟容器里，适当把 `dirty_decay_ms` 调至 1,000–3,000 ms 并配合 `lg_tcache_max` 限制单线程缓存上限，可以在几乎不增加软缺页（Minor Page Fault）开销的前提下把容器峰值 RSS 压回安全水位；而对批处理或内存充裕的离线计算任务，则可适度放宽衰减时间甚至关闭激进归还以换取极致 CPU 吞吐。
- 对比 Microsoft `mimalloc` [[16]](https://github.com/microsoft/mimalloc)：`mimalloc` 采用页级 Sharded Free-List 与专门针对跨线程释放（线程 A 分配、线程 B 释放）设计的无锁原子链表，在典型生产者—消费者队列模型下拥有极佳的缓存局部性与抗 RSS 漂移能力。它的另一大工程优势是极度精简且无外部依赖，既可作为全局 `LD_PRELOAD` 替换堆，也可以通过 `mi_heap_t` 创建相互隔离的局部堆并在任务完成时调用 `mi_heap_destroy` 一次性批量归还整批对象——与 C++17 `std::pmr::monotonic_buffer_resource` 的作用域隔离思想高度契合。

更进一步，在选型 `tcmalloc` 与 `jemalloc` 时，线上可观测性往往和快路径延迟同等重要：`jemalloc` 内建基于采样率的 `prof` 机制，无需重启进程即可通过 `mallctl("prof.dump", ...)` 随时导出线上堆栈差分火焰图，一眼抓出增长最快的调用链；`tcmalloc` 则提供细粒度 `MallocExtension::GetStats` 报表与 HugePage 驻留分解（拆清到底有多少 2 MiB 大页被极少数长寿小对象钉死），两者都是现代大型 C++ 服务排查内存疑难杂症不可或缺的常用工具。如果团队在容器里观察到周期性 RSS 锯齿状跳变并伴随 P99 延迟抖动，通常不是分配器慢，而是 `madvise` 批量释放触发了多核 TLB Shootdown 中断风暴或随后的软缺页集中爆发；此时按业务流量曲线微调后台渐进释放速率与大页填充阈值，远比盲目调大容器内存限额来得治本。在落地层面，建议在服务压测环境用真实线上回放流量跑满 24 小时对比 `resident / allocated` 碎片比与 P999 尾延迟，并结合 PMR 局部线性池将最高频的请求解析对象彻底移出全局堆，通常即可同时收获 15%–30% 的内存降幅与显著的尾延迟收敛。切忌在容器升级基础镜像或切换分配器版本时跳过长周期回放验证，因为 `tcmalloc` 的后台大页合并参数与 `jemalloc` 的 `dirty_decay_ms` / `muzzy_decay_ms` 衰减窗口直接左右着 RSS 峰值与内核缺页频率，只有基于真实业务对象尺寸直方图精细调校，才能让分配器在低延迟与低内存之间稳定落在最优拐点上。

![四大 C++ 生产分配器内核对比：glibc ptmalloc2、tcmalloc、jemalloc 与 mimalloc](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-04.svg)
*图 13-04：`glibc ptmalloc2`、`tcmalloc`、`jemalloc` 与 `mimalloc` 在并发快路径、碎片治理与生产边界上的四维对照。*

![内部碎片量化：2 的幂伙伴分配（49.6% 废料）vs jemalloc 精细 Size Class（10.4%）](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-05.svg)
*图 13-05：申请 1,032 B 对象时，2 的幂取整（49.6% 废料）与 `jemalloc` 几何分档（10.4% 废料）的内部碎片对比（来源：`calc/13.py`）。*

---

## 4. 【公开记录】生产分配器与 PMR 的三起真实上游记录复盘

【公开记录】即便是最成熟的内存分配基础设施，在极端并发、碎片演化与生命周期边界上也留下了宝贵的一手教训：

1. `tcmalloc` Per-CPU Slab 扩容与元数据开销治理（`google/tcmalloc#2038` [[10]](https://github.com/google/tcmalloc/issues/2038) 与 `#2040` [[11]](https://github.com/google/tcmalloc/issues/2040)，2026-12-20）：上游在 2026 年 12 月连续提交两项针对 `CpuCache` 的改进 PR（评审中）——指出 `ShouldResizeSlab()` 此前未要求存在非零溢出次数就触发 Per-CPU Slab 扩容，且扩容所需的 resize 元数据在初始化期就被急切分配；提案改为「非零溢出才扩容 + 惰性按需分配元数据」，以消除空闲核心上的无效内存占位。
2. `jemalloc` `dirty_decay_ms` 调优与长期外部碎片上升（`jemalloc/jemalloc#1832` [[12]](https://github.com/jemalloc/jemalloc/issues/1832) 与 `#1740` [[13]](https://github.com/jemalloc/jemalloc/issues/1740)）：多起生产社区报告显示，即便没有内存泄漏，长跑高并发服务在多 Arena 与不恰当 `dirty_decay_ms` 配置下仍会出现 RSS 持续高于活对象体积的「状态型外部碎片」——本质原因是短命小对象与极少数长寿小对象混住在同一块大 Span/HugePage 中，只要有一个 32 B 长寿配置对象还没释放，整块 2 MiB 大页就永远无法经 `madvise` 归还内核。社区也因此在 2026 年推进了专门的 Fragmentation Profiler RFC（`jemalloc#2988` [[17]](https://github.com/jemalloc/jemalloc/issues/2988)）。
3. libc++ `monotonic_buffer_resource` 基准测试触发 Use-After-Free（`llvm/llvm-project#227072`，2026-09-28 [[14]](https://github.com/llvm/llvm-project/issues/227072)）：连标准库维护者自身都在 PMR 基准测试里踩中了最经典的析构顺序陷阱——一旦某个 PMR 容器声明在 `monotonic_buffer_resource` 之前，按 C++ 局部变量逆序析构规则，内存池会先于容器被销毁，随后容器析构调用 `do_deallocate` 时直接踩进悬垂内存引发 UAF。

![tcmalloc、jemalloc 与 libc++ PMR 的三起真实上游缺陷与演进复盘](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-07.svg)
*图 13-07：`tcmalloc#2038/#2040`、`jemalloc#1832/#1740` 与 `llvm#227072` 三起内存分配与 PMR 真实记录复盘。*

当线上遭遇分配器 CPU 热点或 RSS 虚高时，沿四步排障树从低改造成本切入：先换掉 `glibc` → 再对高频短命请求引入 PMR 线性池隔离长短寿对象 → 再用 `jeprof` / `tcmalloc` heap profile 抓出钉死大页的碎片罪魁并调优 decay 参数。

![C++ 堆分配瓶颈与 RSS 虚高排查决策树](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-08.svg)
*图 13-08：基于 `perf`、`tcmalloc`/`jemalloc` 替换、PMR 隔离与 `jeprof` 碎片画像的四步排查决策树。*

---

## 5. 演进全景：从单锁 `dlmalloc` 到 `rseq` Per-CPU 与大页感知

三十年间 C++ 内存分配体系持续追赶硬件核数与页表形态的跃迁：

1. 1990s–2005（`dlmalloc` / `ptmalloc2`）：奠定通用边界标记堆基线，但多核锁争抢与外部碎片成为服务器扩容绊脚石。
2. 2005–2016（Per-Thread Cache 黄金期）：初代 `tcmalloc` 与 `jemalloc` 用线程本地缓存将分配快路径压进 15 ns，但数千线程微服务暴露出 GiB 级闲置线程缓存浪涌。
3. 2017–2022（C++17 PMR 与 `rseq` Per-CPU）：标准库用 `memory_resource` 解决分配器污染类型的二十年顽疾；`tcmalloc` 携手 Linux `rseq` 实现 62.5 倍前端缓存瘦身。
4. 2023–2026（HugePage-Aware 与碎片可观测性）：面对 2 MiB 大页普及下的「一粒沙钉死一整页」新挑战，`tcmalloc` Temeraire 大页感知分配器 [[8]](https://google.github.io/tcmalloc/temeraire.html) 与 `jemalloc` 碎片画像器 [[17]](https://github.com/jemalloc/jemalloc/issues/2988) 将外部碎片治理推向自动化与可视化。

![C++ 内存分配演进：从单锁 dlmalloc 到 rseq Per-CPU、PMR 与 C++26 生态](assets/13-allocators-pmr-tcmalloc-jemalloc/fig-09.svg)
*图 13-09：1990 年代至 2026 年 C++ 堆分配器与 PMR 体系的四代演进路线。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 高并发多核 C++ 服务端默认将链接期分配器从 glibc `ptmalloc2` 替换为 `tcmalloc`（Linux 4.18+ 开 Per-CPU）或 `jemalloc`：零业务侵入即可把快路径分配延迟削减 ~3.8 倍并根治多核 Arena 锁争抢。
- [ ] 全仓开启 `-fsized-deallocation` 并确保自定义 `operator delete` 成对实现带 `std::size_t` 与 `std::align_val_t` 重载：免除释放热路径上的 PageMap 基数树查表开销并保障 AVX2/缓存行对齐对象不崩溃。
- [ ] 对单次 RPC/HTTP 解析、AST/查询计划构建等有界短生命周期场景，优先用 `std::pmr::monotonic_buffer_resource` 搭配 4–16 KiB 栈上初始缓冲：既斩获 25 倍分配提速，又将短命对象与全局长寿堆彻底物理隔离，从根源消灭外部碎片。
- [ ] 使用 PMR 时死守生命期声明顺序硬约束：`memory_resource` 永远声明在所有引用它的 PMR 容器之前，严禁把指向栈上局部 `monotonic_buffer_resource` 的 PMR 容器返回给调用方或存入全局变量（防 `#227072` UAF）。
- [ ] 发现进程 RSS 显著高于业务活对象估算时，先用 `jemalloc` `MALLOC_CONF="prof:true,lg_prof_sample:19"`（`jeprof`）或 `tcmalloc` `/pprof/heap` 采样区分「真实泄漏」与「外部碎片 / 未归还脏页」。
- [ ] 容器内存限额紧绷的服务适当收紧 `jemalloc` 的 `dirty_decay_ms:2000,muzzy_decay_ms:2000` 或 `tcmalloc` 后台释放速率（`TCMALLOC_BACKGROUND_RELEASE_RATE_BYTES_PER_SECOND`）：用极小 CPU 换取 RSS 快速回落，避免突发峰值后驻留内存触发容器 OOMKill。
- [ ] 严禁在同一进程内跨动态库（`.so`）混用两套全局堆（如主程序静态链接 `tcmalloc`，某插件 `.so` 绑定 `glibc` `free`）：凡是跨边界传递所有权的对象，必须由同一分配器成对申请与释放，或显式携带自定义 deleter。
- [ ] 高频跨线程生产者—消费者队列尽量采用对象池批量交接或 `mimalloc`/`jemalloc` 评估跨线程释放开销：警惕「线程 A 一直 `new`、线程 B 一直 `delete`」导致旧式缓存分配器出现非对称内存漂移。
- [ ] 用 `alignas(std::hardware_destructive_interference_size)`（64 B）隔离多线程高频原子计数器与热点结构，并配合 C++17 对齐 `operator new` 杜绝伪共享导致的缓存行乒乓。
- [ ] 在监控大盘常驻采集分配器内部指标（`jemalloc` `stats.allocated` / `stats.active` / `stats.resident` 或 `tcmalloc` `generic.current_allocated_bytes` / `tcmalloc.pageheap_unmapped_bytes`），以 `resident / allocated` 比值作为碎片健康度黄金告警线（超过 1.5 倍即介入治理）。

---

## 参考文献

[1] LLVM Project (`llvmorg-23.1.8`) — `libcxx/src/memory_resource.cpp` (`new_delete_resource`, `null_memory_resource` & `unsynchronized_pool_resource`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory_resource.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory_resource.cpp)

[2] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/src/c++17/memory_resource.cc` (libstdc++ PMR implementation). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/src/c%2B%2B17/memory_resource.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/src/c%2B%2B17/memory_resource.cc)

[3] Google TCMalloc — Architecture, Per-CPU Caches (`rseq`) & Tuning Guide. [https://github.com/google/tcmalloc](https://github.com/google/tcmalloc)

[4] jemalloc — Scalable Concurrent `malloc` Implementation, Size Classes & Decay Tuning. [https://github.com/jemalloc/jemalloc](https://github.com/jemalloc/jemalloc)

[5] cppreference — `<memory_resource>` (`std::pmr::memory_resource`, `monotonic_buffer_resource`, `polymorphic_allocator`). [https://en.cppreference.com/w/cpp/header/memory_resource](https://en.cppreference.com/w/cpp/header/memory_resource)

[6] ISO C++14 Paper N3778 — C++ Sized Deallocation. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2013/n3778.htm](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2013/n3778.htm)

[7] ISO C++17 Paper P0035R4 — Dynamic Memory Allocation for Over-Aligned Data (`std::align_val_t`). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0035r4.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0035r4.html)

[8] Google TCMalloc Documentation — Temeraire: Hugepage-Aware Page Allocator. [https://google.github.io/tcmalloc/temeraire.html](https://google.github.io/tcmalloc/temeraire.html)

[9] glibc Source — `malloc/malloc.c` (`ptmalloc2` arenas, bins & `tcache`). [https://sourceware.org/git/?p=glibc.git;a=blob;f=malloc/malloc.c](https://sourceware.org/git/?p=glibc.git;a=blob;f=malloc/malloc.c)

[10] Google TCMalloc PR `#2038` — `Require nonzero overflows before growing per-CPU slabs in ShouldResizeSlab()` (2026, open). [https://github.com/google/tcmalloc/issues/2038](https://github.com/google/tcmalloc/issues/2038)

[11] Google TCMalloc PR `#2040` — `Lazily allocate per-CPU resize metadata in CpuCache` (2026, open). [https://github.com/google/tcmalloc/issues/2040](https://github.com/google/tcmalloc/issues/2040)

[12] jemalloc Issue `#1832` — `fragmentation issue after adjusting DIRTY_DECAY_MS_DEFAULT` (2020). [https://github.com/jemalloc/jemalloc/issues/1832](https://github.com/jemalloc/jemalloc/issues/1832)

[13] jemalloc Issue `#1740` — `Increasing memory consumption - Expectation for fragmentation of arenas` (2020). [https://github.com/jemalloc/jemalloc/issues/1740](https://github.com/jemalloc/jemalloc/issues/1740)

[14] LLVM PR `#227072` — `[libc++] Fix use-after-free in the monotonic_buffer benchmark` (2026). [https://github.com/llvm/llvm-project/issues/227072](https://github.com/llvm/llvm-project/issues/227072)

[15] Linux Programmer's Manual — `rseq(2)` Restartable Sequences System Call. [https://man7.org/linux/man-pages/man2/rseq.2.html](https://man7.org/linux/man-pages/man2/rseq.2.html)

[16] Microsoft Research — `mimalloc`: Free List Sharding in Action. [https://github.com/microsoft/mimalloc](https://github.com/microsoft/mimalloc)

[17] jemalloc Issue `#2988` — `[RFC] Fragmentation Profiler` (2026). [https://github.com/jemalloc/jemalloc/issues/2988](https://github.com/jemalloc/jemalloc/issues/2988)

[18] Jason Evans — A Scalable Concurrent `malloc(3)` Implementation for FreeBSD (jemalloc paper). [https://people.freebsd.org/~jasone/jemalloc/bsdcan2006/jemalloc.pdf](https://people.freebsd.org/~jasone/jemalloc/bsdcan2006/jemalloc.pdf)

[19] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/memory_resource` (`polymorphic_allocator` & uses-allocator construction). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/memory_resource](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/memory_resource)

[20] Google TCMalloc Tuning Guide — Per-CPU Mode, Background Release & Heap Profiling. [https://google.github.io/tcmalloc/tuning.html](https://google.github.io/tcmalloc/tuning.html)

---

[← 上一篇：CPP-12 ELF 链接、lld/mold、Full LTO vs ThinLTO、PGO 与 BOLT](./12-elf-linking-lto-thinlto-pgo-bolt.md) · [目录](./README.md) · [下一篇：CPP-14 零开销异常、Itanium 两阶段展开、DWARF `.eh_frame` 与 `std::expected` →](./14-exceptions-zero-cost-unwind-dwarf.md)
