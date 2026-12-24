# CPP-03｜对象模型、Itanium ABI 与类型系统｜unique_ptr、shared_ptr 原子控制块、weak_ptr 与零开销析构

> **一句话**：`std::unique_ptr` 借空基类压缩与零控制块做到了和裸指针同占 8 B 的编译期独占所有权，而 `std::shared_ptr` 则是在背后用 16 B 双指针句柄加一张堆上虚表控制块（libc++ 为 24/32 B、libstdc++ 为 16/24 B）、强弱双原子引用计数与虚删除器换来的运行期共享生命周期；不了解 `make_shared` 的弱引用驻留放大、跨核 `lock xadd` 缓存行乒乓、libstdc++ 64 位合并原子快路径以及 `shared_ptr` 本体的非线程安全边界，就会在线上同时踩中内存激增、吞吐腰斩与双重释放。
>
> 🎯 **适用读者**：每天都在用智能指针代替裸 `new`/`delete`，却在接口设计中随手按值传 `shared_ptr`、用 `make_shared` 分配大缓冲区后被残留 `weak_ptr` 钉死数 GB 物理内存、在成员函数里误写 `shared_ptr<T>(this)` 酿成 Double Free，或想看清 LLVM 23.1.8 libc++ 与 GCC 16.2.0 libstdc++ 控制块源码差异的 C++ 工程师。

## 导读

RAII（Resource Acquisition Is Initialization）是 C++ 区别于带垃圾回收语言的核心支柱：把堆内存、文件描述符、互斥锁与网络套接字的释放动作绑定到栈对象的确定性析构上，无论函数正常返回还是中途抛出异常，析构器总能在栈展开期间准时收尾。在 C++ 标准库里，这一思想最直接的承载者就是 `<memory>` 中的智能指针家族：`std::unique_ptr`、`std::shared_ptr` 与 `std::weak_ptr`。

然而在工程一线，智能指针往往被错误地当成「自动垃圾回收的平替」——有人把所有堆对象一刀切塞进 `std::shared_ptr`，有人把函数指针直接当作 `unique_ptr` 删除器让指针体积凭空翻倍，还有人误以为 `shared_ptr` 全程线程安全而在多线程下并发 `reset()` 同一个实例酿成 Use-After-Free。

本篇锚定 LLVM 23.1.8 libc++（`libcxx/include/__memory/unique_ptr.h`、`shared_count.h`、`shared_ptr.h`、`libcxx/src/memory.cpp`）与 GCC 16.2.0 libstdc++（`libstdc++-v3/include/bits/unique_ptr.h`、`shared_ptr_base.h`），从源码级剖开四大核心问题：

1. `std::unique_ptr` 的零开销边界：EBO / `[[no_unique_address]]` 如何把默认删除器压成 0 字节，为何换成函数指针删除器瞬间膨胀至 16 B，以及 C++23 `std::out_ptr` 如何优雅对接 C 风格出参 API。
2. `std::shared_ptr` 控制块的跨库解剖：对比 libc++（两个 8 B `long`、0 起算、`-1` 触发销毁）与 libstdc++（两个 4 B `_Atomic_word`、1 起算、`0x100000001` 64 位合并原子快路径跳过两次 RMW）。
3. `make_shared` 与 `weak_ptr` 的隐蔽内存陷阱：拆解强弱双计数状态机与 `weak_ptr::lock()` 无锁 CAS 防 UAF 时序，以及 1,000 个 1 MiB 大对象在 `make_shared` 下被残留 `weak_ptr` 钉死 1,000.0 MiB 内存（32,768 倍开销）的真实账单。
4. 线程安全红线、别名构造与 C++26 演进：拆解为何旧版 `std::atomic_load(&sp)` 藏着 32 把全局互斥锁桶并已在 C++26 P2869R4（LLVM `#194544`）被删除，以及 `shared_ptr` 边界约束（LWG4110 / `#247520`）与数组越界加固（P3697R1 / `#251639`）。

---

## 1. `std::unique_ptr`：零开销独占所有权与删除器陷阱

### 1.1 空基类压缩如何把 `unique_ptr` 压到精确 8 B

`std::unique_ptr<T, Deleter>` 的全部运行时语义都在编译期兑现：删除拷贝构造与拷贝赋值、只保留移动语义、析构时若内部裸指针非空则调用 `Deleter` 释放资源。因为删除器类型 `Deleter` 是 `unique_ptr` 模板签名的一部分（而非像 `shared_ptr` 那样做类型擦除塞进堆控制块），编译器在编译期就能直接内联 `delete ptr`，全程零控制块、零虚函数调用、零原子指令 [[1]](https://en.cppreference.com/w/cpp/memory/unique_ptr)。

为了确保默认的无状态删除器 `std::default_delete<T>` 不占额外字节，libc++（`libcxx/include/__memory/unique_ptr.h` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/unique_ptr.h)）使用 `_LIBCPP_NO_UNIQUE_ADDRESS`（历史版本为 `__compressed_pair` 私有继承 EBO），libstdc++（`libstdc++-v3/include/bits/unique_ptr.h` [[7]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/unique_ptr.h)）则通过 `__uniq_ptr_impl` 内部嵌套的 `std::tuple<pointer, _Dp>`（利用 EBO 压缩空元组元素）把 `sizeof(std::unique_ptr<T>)` 死死压在 8 B——与裸指针 `T*` 一模一样。

但是，只要把函数指针（如 C 标准库的 `fclose`）直接塞进模板参数，零开销神话立刻破产：

```cpp
// 反模式：函数指针是有状态指针（占 8 B），sizeof 立刻翻倍为 16 B，且阻断内联
using BadFilePtr = std::unique_ptr<FILE, decltype(&std::fclose)>;
BadFilePtr f1(std::fopen("a.txt", "r"), &std::fclose); // sizeof(f1) == 16 B

// 正解：无状态空函数对象（0 B），sizeof 压回 8 B 且编译器直接内联 fclose 调用
struct FileCloser {
    void operator()(FILE* fp) const noexcept { if (fp) std::fclose(fp); }
};
using GoodFilePtr = std::unique_ptr<FILE, FileCloser>;
GoodFilePtr f2(std::fopen("a.txt", "r"));              // sizeof(f2) == 8 B
```

根据 `calc/03.py` 实算：无状态函数对象删除器不仅把海量句柄数组内存直接腰斩（8 B vs 16 B），还免除了构造时每次传入 `&std::fclose` 的冗余实参以及析构时的间接函数指针跳转。

![unique_ptr 借空基类压缩与裸指针同占 8 B，换函数指针删除器即翻倍为 16 B](assets/03-raii-smart-pointers-control-blocks/fig-01.svg)
*图 03-01：`std::unique_ptr<T>`（默认无状态删除器）、函数指针删除器版本与 `std::shared_ptr<T>` 句柄本体的字节布局对照。*

### 1.2 不完整类型与 `Pimpl` 析构点陷阱、C++23 `std::out_ptr`

在大型 C++ 工程中用 `std::unique_ptr<Impl>` 实现 Pimpl（Pointer to Implementation）以削减头文件编译依赖时，新手极易撞上编译错误：`invalid application of 'sizeof' to incomplete type 'Impl'`。根源在于 `std::default_delete<Impl>::operator()` 内部必须执行 `static_assert(sizeof(Impl) > 0)` 防止对不完整类型误用 `delete`（否则不调用 `~Impl()` 触发 UB）；如果外层类 `Widget` 没有在头文件里声明析构函数，编译器会在包含头文件的每个 TU 里隐式内联生成 `~Widget()`，此时 `Impl` 尚未定义。解法极简：在 `widget.h` 中仅声明 `~Widget();`（及移动构造/赋值声明），在已经看到完整 `struct Widget::Impl` 定义的 `widget.cpp` 里写 `Widget::~Widget() = default;` 即可。

另一个长期痛点是如何把 `std::unique_ptr` 安全交给 C 风格出参 API（如 `int open_handle(Handle** out)`）。过去必须先声明裸指针再手动 `reset()`，稍有不慎就漏释。C++23 在 `<memory>` 引入了 `std::out_ptr` 与 `std::inout_ptr`（libc++ 源码见 `libcxx/include/__memory/out_ptr.h` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/out_ptr.h) 与 `inout_ptr.h` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/inout_ptr.h)，libstdc++ 见 `libstdc++-v3/include/bits/out_ptr.h` [[9]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/out_ptr.h)）：`open_handle(std::out_ptr(ptr))` 在临时适配器析构时自动把 C API 写回的裸指针安全移交给 `unique_ptr`，零人工接管漏洞。

---

## 2. `std::shared_ptr` 控制块源码解剖：libc++ vs libstdc++

### 2.1 双指针句柄与虚表类型擦除

与 `unique_ptr` 的 8 B 单指针不同，一个 `std::shared_ptr<T>` 对象本体恒为 16 B，包含两根指针：

- 指向被观察对象的裸指针 `T* __ptr_`（用于热路径解引用 `operator*` / `operator->`，无需二次跳转控制块，同时也是别名构造的基石）。
- 指向堆上控制块（Control Block）的指针 `__shared_weak_count* __cntrl_`（libstdc++ 称为 `_Sp_counted_base<>* _M_pi`）。

正是借助控制块里的虚函数表（`vptr`），`shared_ptr<Base>` 才得以在不把删除器和分配器写进自身模板签名的前提下，实现彻底的类型擦除：即便 `Base` 的析构函数不是虚函数，`std::shared_ptr<Base> p = std::make_shared<Derived>();` 在释放时仍会通过控制块虚表派发到 `_Sp_counted_ptr_inplace<Derived>::_M_dispose()`，精准调用 `~Derived()` 而不发生切片泄漏。这种便利的代价是每份独立控制块都要承担一个 8 B `vptr` 以及至少两个原子引用计数字段。

### 2.2 libc++ 与 libstdc++ 控制块的底层分道扬镳

把 LLVM 23.1.8 libc++ 与 GCC 16.2.0 libstdc++ 的控制块源码并排摊开，两套顶级标准库在字宽选择、计数初值和原子释放优化上做出了截然不同的工程权衡：

1. libc++（`libcxx/include/__memory/shared_count.h:45-106` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_count.h)）：
   - 基类 `__shared_weak_count` 包含 `vptr`（8 B）、`long __shared_owners_`（8 B）与 `long __shared_weak_owners_`（8 B），基块合计 24 B；若是 `shared_ptr(new T)` 走独立指针包装类 `__shared_ptr_pointer`（`shared_ptr.h:93` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_ptr.h)），再加一根 `T*` 指针，共占 32 B（外加 `T` 本体共 2 次堆分配）。
   - 一个极易看花眼的细节是：libc++ 的引用计数以 0 代表 1 个所有者（`__shared_owners_(0)`），`use_count()` 返回 `__atomic_load_n(&__shared_owners_, __ATOMIC_RELAXED) + 1`，当原子减 1 返回 `-1` 时触发 `__on_zero_shared()`。
   - 在 `libcxx/src/memory.cpp:81` [[10]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory.cpp) 的 `__release_weak()` 中，libc++ 做了一项精妙优化：先执行一次便宜的 `__ATOMIC_ACQUIRE` 读，若读到 `__shared_weak_owners_ == 0`（说明自己是最后一个弱引用，绝无其他并发访问者），直接跳过昂贵的 `lock xadd` 原子写操作而销毁控制块。源码注释同时坦诚说明为何不能在 `__release_shared()` 里照搬：因为此时仍可能有并发的 `weak_ptr::lock()` 正在读改 `__shared_owners_`。

2. libstdc++（`libstdc++-v3/include/bits/shared_ptr_base.h:124-192, 392-415` [[8]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_base.h)）：
   - 基类 `_Sp_counted_base` 选用两个紧邻的 4 B `_Atomic_word`（`int`）存放 `_M_use_count(1)` 与 `_M_weak_count(1)`，基块仅占 `8 + 4 + 4 = 16 B`（独立 `new T` 控制块 24 B），比 libc++ 紧凑整整 8 字节。
   - 更绝的是，由于两个 32 位计数紧挨在一起且 8 字节对齐，libstdc++ 在 `_Sp_counted_base<_S_atomic>::_M_release()`（行 392–415）里放出了64 位合并原子读取快路径：

```cpp
// libstdc++-v3/include/bits/shared_ptr_base.h:404-415 (GCC 16.2.0, 节选)
constexpr long long __unique_ref = 1LL + (1LL << __shiftbits); // 0x100000001
auto __both_counts = reinterpret_cast<long long*>(&_M_use_count);

if (__atomic_load_n(__both_counts, __ATOMIC_ACQUIRE) == __unique_ref) {
  // 同一瞬间观测到 use==1 且 weak==1：绝无其他 shared_ptr 或 weak_ptr 存在。
  // 直接跳过两次 lock xadd，先后调 _M_dispose() 与 _M_destroy()
  ...
}
```

这条快路径直接化解了 libc++ 注释里提到的难题：同时观测到 `use == 1 && weak == 1` 就从数学上证明了此时不存在任何外部 `weak_ptr`（唯一的那个 `weak == 1` 是所有强引用共享的哨兵），因此连 `weak_ptr::lock()` 竞态都彻底不可能发生。在最常见的单所有者创建并销毁 `shared_ptr` 场景下，libstdc++ 用一条普通 `mov`（x86-64 上 `ACQUIRE` 免费）省掉了整整两条昂贵的 `lock xadd` 总线锁定指令。

![shared_ptr 控制块在 libc++ 占 24/32 B，在 libstdc++ 仅占 16/24 B](assets/03-raii-smart-pointers-control-blocks/fig-02.svg)
*图 03-02：libc++ `__shared_weak_count`（24/32 B，0 起算）与 libstdc++ `_Sp_counted_base`（16/24 B，1 起算且支持 64 位合并读）的控制块字节剖面。*

---

## 3. `make_shared` 的 32,768 倍弱引用驻留与双计数状态机

### 3.1 `make_shared` 的双刃剑：合并分配的收益与代价

相比 `std::shared_ptr<T>(new T(args...))` 必须分别向分配器申请 `T` 对象和控制块（2 次堆分配、跨两个可能远离的内存页），`std::make_shared<T>(args...)`（libc++ 底层为 `__shared_ptr_emplace<T>`，`shared_ptr.h:130` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_ptr.h)）把控制块与对象 `T` 的存储空间合并成单次连续堆分配（大小分别为 `24 + sizeof(T)` 或 `16 + sizeof(T)`）。在高频小对象场景下，这不仅让堆分配和释放减半，还大幅提升了控制块与对象的 L1 Cache 空间局部性。

但是，所有合并分配都带来一个硬物理约束：内存归还分配器（`operator delete`）只能以整块为单位进行。在 `shared_ptr` 的双计数协议里：

- 当强引用计数（`use_count`）归零时，控制块调用 `_M_dispose()` / `__on_zero_shared()` 执行对象析构函数 `~T()`。如果是独立分配的 `shared_ptr(new T)`，这一步顺手就把 `T` 占用的大内存 `delete` 归还给堆了，只留下区区 24–32 B 的控制块继续陪伴残留的 `weak_ptr`。
- 如果是合并分配的 `make_shared<T>`，强计数归零时确实跑了 `~T()`，对象逻辑上已经死了，但由于控制块与 `T` 的原始字节住在同一块 `malloc` 出来的内存里，只要还有哪怕 1 个 `weak_ptr` 没被销毁（例如全局缓存表、观察者列表或定时清理队列里挂着一个已过期却未摘除的 `weak_ptr`），整块内存就绝对不能 `free`。

【示意】通过 `calc/03.py` 实算：假设服务里创建了 1,000 个各占 1 MiB 内部固定数组缓冲区（如 `struct Frame { std::array<uint8_t, 1024*1024> buf; };`）的大对象，随后所有强引用释放完毕，但在懒惰清理的索引表里各残留了 1 个过期 `weak_ptr`：

- 使用 `shared_ptr(new Frame)`（2 次分配）：1,000 MiB 的 `Frame` 内存立即归还堆，仅留 31.2 KiB 控制块驻留。
- 使用 `make_shared<Frame>`（1 次合并分配）：虽然 `~Frame()` 全都执行完了，整整 1,000.0 MiB 的堆内存却被 1,000 个 32 B 控制块牢牢钉死在 RSS 里——相当于真实所需控制块内存的 32,768 倍。

![shared_ptr(new T) 与 make_shared<T> 在分配次数与弱引用驻留上存在根本取舍](assets/03-raii-smart-pointers-control-blocks/fig-03.svg)
*图 03-03：`make_shared<T>`、`shared_ptr(new T)` 与 `allocate_shared<T>` 在堆分配次数、强计数归零行为及残留 `weak_ptr` 内存账单上的三方对比。*

### 3.2 强弱双计数状态机与 `weak_ptr::lock()` 无锁 CAS 时序

为了避免强引用归零与弱引用归零并发竞争释放控制块，libc++ 与 libstdc++ 统一采用「强引用集合共同持有一份虚拟弱引用（哨兵 `+1`）」的不变量：

1. 初始构造完成后，`strong = 1`，`weak = 1`（所有强引用合占这 1 份弱计数，外加每新增一个 `weak_ptr` 给 `weak` 再加 1）。
2. 每当强计数降至 0，触发 `_M_dispose()` 销毁对象 `*T`（并在 `dispose` 与 `weak--` 之间放置 `__ATOMIC_ACQ_REL` 内存屏障，确保析构写操作对最终释放控制块的线程可见，见 `shared_ptr_base.h:181` [[8]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_base.h)），随后才把那份哨兵弱计数减 1。
3. 只有当 `weak` 计数也彻底归零，才调用 `_M_destroy()` 释放控制块本身。

![强计数归零仅触发对象析构，弱计数归零才释放控制块整块内存](assets/03-raii-smart-pointers-control-blocks/fig-04.svg)
*图 03-04：强弱双引用计数的四态迁移与哨兵弱计数不变量。*

再看最精妙的并发边界：`weak_ptr::lock()` 如何在不加互斥锁的前提下，安全地与另一个线程的「释放最后一个 `shared_ptr`」并发赛跑？翻开 `libcxx/src/memory.cpp:96` [[10]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory.cpp) 与 `libstdc++` `shared_ptr_base.h:350` [[8]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_base.h)，两者都写了一个教科书级的无锁 CAS 循环（`compare_exchange_weak`）：

```cpp
// libstdc++-v3/include/bits/shared_ptr_base.h:350-362 (GCC 16.2.0)
_Atomic_word __count = _M_get_use_count();
do {
  if (__count == 0) return false; // 强计数已归零，绝不允许把已销毁对象死灰复燃
} while (!__atomic_compare_exchange_n(&_M_use_count, &__count, __count + 1,
                                      true, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED));
return true;
```

绝不能用简单的 `fetch_add(1)`，因为若线程 A 刚把 `use` 从 1 减到 0 并开始跑 `~T()`，线程 B 的 `fetch_add` 会把 `use` 从 0 拉回 1，返回一个指向正在析构对象的悬空 `shared_ptr`。而 CAS 循环只有当 `use != 0` 时才原子递增；同时，因为线程 B 手里握着 `weak_ptr`（`weak >= 1`），控制块本身在 CAS 期间绝不会被 `free`，避免了控制块 UAF。

![weak_ptr::lock() 用无锁 CAS 阻断并发析构中的 Use-After-Free 竞态](assets/03-raii-smart-pointers-control-blocks/fig-05.svg)
*图 03-05：线程 A 释放最后一个强引用与线程 B 调用 `weak_ptr::lock()` 并发撞车时的无锁 CAS 同步时序。*

---

## 4. 热点缓存行争抢、别名构造与 `enable_shared_from_this`

### 4.1 随手按值传 `shared_ptr` 的隐藏性能税

很多 C++ 项目里随处可见 `void process(std::shared_ptr<const Config> cfg)` 这种函数签名，哪怕 `process` 只是读一下 `cfg->timeout` 就立刻返回。每次按值传参都在调用入口执行一次 `lock xadd +1`、出口执行一次 `lock xadd -1`；更糟的是，所有工作线程都在高频读写同一个热点控制块的同一条 64 B 缓存行，在多核 CPU 上会剧烈触发 MESI 缓存一致性协议的 RFO（Read For Ownership）跨核乒乓。

【示意】通过 `calc/03.py` 量化：8 个 CPU 核心并发拷贝与销毁同一个热点全局 `shared_ptr` 各 1,000 万次（共 8,000 万次拷贝 = 1.6 亿次原子 RMW）：

- 跨核缓存行争抢下（按典型 ~60 ns/次估算）：累计烧掉约 9.60 s 聚合 CPU 时间，吞吐直接被单条缓存行锁死。
- 单核无争抢场景（~5 ns/次）：耗时约 0.80 s（相差 12 倍）。
- 按 C++ Core Guidelines R.30 [[13]](https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines) 改为传递借用 `const Config&` 或 `const Config*`：原子 RMW 次数直降为 0，refcount 开销 0.00 s，且函数不再把调用方绑死在「必须用 `shared_ptr` 分配」的枷锁上。

![函数接口传参选型树：借用一律传裸引用或指针，切忌按值透传 shared_ptr](assets/03-raii-smart-pointers-control-blocks/fig-06.svg)
*图 03-06：智能指针与借用引用在函数接口设计中的三层选型决策树。*

### 4.2 别名构造与 `enable_shared_from_this` 的双重释放红线

`shared_ptr` 16 B 双指针结构带来的最优雅副产品是别名构造（Aliasing Constructor）：

```cpp
auto parent = std::make_shared<Parent>();
// stored ptr 指向 parent->field，但控制块 ctrl* 共享 parent 的强计数。
std::shared_ptr<Field> field_ptr(parent, &parent->field);
```

只要 `field_ptr` 还活着，哪怕外层的 `parent` 变量早已销毁，`parent` 整块对象也绝不会被释放，直到最后一个 `field_ptr` 退出作用域才销毁 `Parent`。这在零拷贝解析大型协议包、向异步回调透传子结构视图时极其趁手。

与之相对的头号致命陷阱，是在类成员函数里直接写 `std::shared_ptr<T>(this)` 把当前对象交给异步回调——这会凭空创建第二份完全独立的控制块，两份控制块各自计数归零时各 `delete this` 一次，当场触发 Double Free 崩溃。正确做法是让类公开继承 `std::enable_shared_from_this<T>` [[14]](https://en.cppreference.com/w/cpp/memory/enable_shared_from_this)（内藏一个 `mutable weak_ptr<T> __weak_this_`，由 `shared_ptr` 构造函数自动探测并回填指向唯一控制块），再在成员函数里调用 `shared_from_this()`（本质即调 `__weak_this_.lock()`）。切记两条硬约束：绝不可在构造函数体内调用 `shared_from_this()`（此时外层 `shared_ptr` 尚未完成回填，必抛 `std::bad_weak_ptr`），且不能对非 `shared_ptr` 管理的栈对象调用。

![shared_ptr 别名构造与 enable_shared_from_this 的指针解耦拓扑](assets/03-raii-smart-pointers-control-blocks/fig-07.svg)
*图 03-07：别名构造与 `enable_shared_from_this` 共享唯一控制块的所有权拓扑及裸 `this` 重建陷阱。*

---

## 5. 线程安全红线、32 桶全局锁与 C++26 真实上游缺陷

### 5.1 控制块线程安全 != `shared_ptr` 实例线程安全

C++ 标准对 `std::shared_ptr` 的线程安全承诺只有严格一半 [[12]](https://en.cppreference.com/w/cpp/memory/shared_ptr)：

- 多线程同时读写指向同一对象的不同 `shared_ptr` 副本（例如拷贝一份私有副本或析构私有副本）：完全线程安全，因为只原子修改共享控制块里的计数器。
- 多线程同时读写同一个 `shared_ptr` 对象实例（例如全局 `std::shared_ptr<Config> g_cfg;`，线程 A 读 `auto c = g_cfg;`，线程 B 写 `g_cfg = new_cfg;`）：属于未定义行为（Data Race）。因为 `g_cfg` 本体是 16 B 的非原子双指针（`ptr` + `ctrl*`），线程 A 刚读出旧 `ctrl*` 还没来得及给引用计数加 1，线程 B 就可能已经把旧对象释放了，线程 A 紧接着递增的就是一块已释放内存。

### 5.2 【公开记录】32 桶全局锁淘汰（LLVM `#194544` / `#99980`）、LWG4110（`#247520`）与边界加固（`#251639`）

【公开记录】围绕 `shared_ptr` 的并发访问、删除器约束与数组越界安全，LLVM/libc++ 上游在 2024–2026 年集中暴露并推进了三起极具工程警示意义的变更与缺陷：

1. 旧版 `std::atomic_load(&sp)` 32 桶全局锁与 C++26 删除（`llvm/llvm-project#194544` [[15]](https://github.com/llvm/llvm-project/issues/194544) & `#99980` [[16]](https://github.com/llvm/llvm-project/issues/99980)）：翻开 `libcxx/src/memory.cpp:105-145` [[10]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory.cpp) 可以直接看到，C++11 引入的自由函数 `std::atomic_load(shared_ptr*)` / `std::atomic_store` 底层并非无锁，而是把 `shared_ptr` 的地址哈希映射进一张仅有 32 个槽位的全局互斥锁数组 `mut_back[32]`（`hash(p) & 31`）。两个毫不相干的业务模块只要对象地址哈希撞进同一个桶，就会在线上爆发莫名其妙的伪锁竞争。C++20 通过 P0718R2（LLVM `#99980`）推出了显式类型安全的 `std::atomic<std::shared_ptr<T>>` 专化（GCC 16.2.0 实现见 `libstdc++-v3/include/bits/shared_ptr_atomic.h` [[11]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_atomic.h)），而 C++26 通过 P2869R4（LLVM `#194544`，2026-04-28 [[15]](https://github.com/llvm/llvm-project/issues/194544)）正式在 libc++ 中删除了这套误导人的旧自由函数接口。
2. `shared_ptr(nullptr_t, Deleter)` 过严约束误杀合理删除器（LWG4110 / `llvm/llvm-project#247520`，2026-12-01 [[17]](https://github.com/llvm/llvm-project/issues/247520)）：2026 年底社区披露，标准中 `shared_ptr(nullptr_t, D d)` 构造函数的 SFINAE / 约束条件要求 `d(static_cast<element_type*>(nullptr))` 合法，却过度排斥了只接受特定句柄指针或带额外重载约束的合法自定义删除器，造成升级高标准版本时既有代码编译失败。
3. `shared_ptr<T[]>::operator[]` 数组越界加固（P3697R1 / `llvm/llvm-project#251639`，2026-12-11 [[18]](https://github.com/llvm/llvm-project/issues/251639)）：随着现代 C++ 安全加固浪潮推进，libc++ 上游于 2026 年 12 月提交 P3697R1 加固 PR（仍在上游评审中），计划在开启标准库 Hardening 模式时对 `shared_ptr<T[]>::operator[]` 强制执行非空指针与边界前置检查，把历史上静默越界读写的内存破坏问题转化为可控快速中止。

![shared_ptr 线程安全边界与 C++26 废除旧原子自由函数（P2869R4）](assets/03-raii-smart-pointers-control-blocks/fig-08.svg)
*图 03-08：`shared_ptr` 四类并发访问场景的线程安全性、底层实现（含 libc++ 32 桶全局锁）与 C++26 演进对照。*

---

## 6. 演进脉络：从 `auto_ptr` 惨案到 C++26 加固与 RCU 演进

回顾三十年 C++ 资源管理史，智能指针的演进是一条不断收紧「所有权可表达性、零开销与并发扩展性」的清晰主线：

1. C++98（`std::auto_ptr`）：在还没有移动语义的年代强行用拷贝构造函数转移所有权，放入 `std::vector` 排序后直接把元素清空引发灾难，最终在 C++11 弃用、C++17 移除。
2. C++11 / 14（`unique_ptr`、`shared_ptr`、`weak_ptr`、`make_unique`）：依托右值引用区分独占与共享所有权，奠定现代 C++ RAII 格局；`make_unique`（C++14）补齐了最后一块异常安全拼图（防止 `f(unique_ptr<A>(new A), unique_ptr<B>(new B))` 在 C++17 前因参数求值交错引发泄漏）。
3. C++17 / 20（数组支持、`make_shared_for_overwrite`、`std::atomic<shared_ptr>`）：补齐 `shared_ptr<T[]>` 与跳过零填充的 `make_shared_for_overwrite` [[20]](https://en.cppreference.com/w/cpp/memory/shared_ptr/make_shared)（大缓冲区省去无意义 `memset`），并用 P0718R2 替代易误用的旧原子自由函数。
4. C++23 / 26（`out_ptr`/`inout_ptr`、P2869R4 删除旧锁接口、P3697R1 加固、RCU 与 Hazard Pointer）：打通 C API 边界并加固数组访问；对于读多写少、连引用计数原子增减都不能容忍的超热全局只读快照，C++26 正式引入 `<rcu>` 与 `<hazard_pointer>` [[19]](https://en.cppreference.com/w/cpp/memory/weak_ptr)，把读侧开销压降到零原子写。

![C++ RAII 与智能指针三十年演进：从 auto_ptr 惨案到 C++26 加固与原子专化](assets/03-raii-smart-pointers-control-blocks/fig-09.svg)
*图 03-09：1998 至 2026 年 C++ 智能指针与所有权管理的四代架构演进。*

---

## 7. 排障与调优清单（Runbook）

- [ ] 默认首选 `std::unique_ptr`，仅在生命周期真正无单一归属时升格 `std::shared_ptr`：用 `static_assert(sizeof(MyUniquePtr) == sizeof(void*))` 锁死每个自定义删除器 `unique_ptr`，发现膨胀为 16 B 时立刻将函数指针替换为无状态空结构体函数对象。
- [ ] 全面扫查按值传 `shared_ptr` 的热点函数：用 clang-tidy `performance-unnecessary-value-param` 与 `perf record -e cache-misses` 定位因热点 `shared_ptr` 拷贝导致 `lock xadd` 缓存行乒乓的函数，非接管所有权场景一律改传 `const T&` 或 `T*`。
- [ ] 大对象 + 长生命周期 `weak_ptr` 严禁盲用 `make_shared`：当对象体积达到百 KiB 以上且外部存在长期缓存/观察者 `weak_ptr` 时，改用 `std::shared_ptr<T>(new T(...))` 分离控制块与对象堆块，防止 1 个残留 `weak_ptr` 钉死整块大内存（避免 32,768 倍驻留放大）。
- [ ] 大缓冲区改用 C++20 `make_shared_for_overwrite` / `make_unique_for_overwrite`：对 `std::make_unique<uint8_t[]>(4 << 20)` 这类马上被 `read()`/`recv()` 覆写的缓冲区，使用 `_for_overwrite` 跳过多余的 4 MiB 零初始化。
- [ ] 破除 `shared_ptr` 循环引用泄漏：审查双向图结构（如父子节点、Session 与 Timer 回调），规定「拥有方持 `shared_ptr`，回指方持 `weak_ptr` 或保证生命周期的裸指针」；线上排查可配 Heap Profiler 与 ASan/LSan 定位永不归零的控制块环。
- [ ] 严禁在成员函数里写 `shared_ptr<T>(this)`：需要把自身移交异步回调时统一继承 `std::enable_shared_from_this<T>` 并调 `weak_from_this()` / `shared_from_this()`；绝不在构造函数内调用，避免 `std::bad_weak_ptr`。
- [ ] 杜绝多线程并发读写同一 `shared_ptr` 实例：开启 ThreadSanitizer（`-fsanitize=thread`）扫描全局/成员 `shared_ptr` 指针的并发 `reset()` / 赋值竞态；读多写少全局配置切换迁至 `std::atomic<std::shared_ptr<T>>`、互斥锁保护副本或 RCU，切勿继续使用 C++26 已删除的 `std::atomic_load(&sp)`（规避 libc++ 32 桶全局锁与 `#194544` 升级中断）。
- [ ] 利用 `std::out_ptr` / `std::inout_ptr` 封装 C 出参 API：在 C++23 工程中逐步替换手工裸指针中转，消除异常提前返回时的资源泄漏窗口。
- [ ] 正确处理 Pimpl 不完整类型析构：使用 `std::unique_ptr<Impl>` 时在 `.h` 中仅声明 `~Class();` 与移动操作，在完整定义 `Impl` 后的 `.cpp` 中写 `= default`。
- [ ] 开启标准库 Hardening 拦截智能指针越界与空解引用：在 clang++ / libc++ 23 构建中开启 `-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST`（并跟进 P3697R1 `shared_ptr<T[]>::operator[]` 加固 PR [[18]](https://github.com/llvm/llvm-project/issues/251639) 的上游落地进度），把隐蔽越界提前暴露在测试和灰度阶段。
- [ ] 大批量分配小控制块时优先 `allocate_shared` + PMR / Arena：配合 `std::pmr::polymorphic_allocator` 把控制块与对象一并落入线程本地内存池，绕开全局分配器锁并消除堆碎片。

---

## 参考文献

[1] cppreference — `std::unique_ptr` Specification & Deleter Requirements. [https://en.cppreference.com/w/cpp/memory/unique_ptr](https://en.cppreference.com/w/cpp/memory/unique_ptr)

[2] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__memory/unique_ptr.h` (`unique_ptr` & `_LIBCPP_NO_UNIQUE_ADDRESS` layout). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/unique_ptr.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/unique_ptr.h)

[3] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__memory/shared_count.h` (`__shared_count`, `__shared_weak_count` 0-based atomic refcounts). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_count.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_count.h)

[4] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__memory/shared_ptr.h` (`__shared_ptr_pointer`, `__shared_ptr_emplace`, `enable_shared_from_this`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_ptr.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/shared_ptr.h)

[5] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__memory/out_ptr.h` (C++23 `std::out_ptr`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/out_ptr.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/out_ptr.h)

[6] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__memory/inout_ptr.h` (C++23 `std::inout_ptr`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/inout_ptr.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__memory/inout_ptr.h)

[7] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/include/bits/unique_ptr.h` (`__uniq_ptr_impl` & EBO tuple storage). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/unique_ptr.h](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/unique_ptr.h)

[8] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/include/bits/shared_ptr_base.h` (`_Sp_counted_base`, `_M_add_ref_lock_nothrow`, 64-bit fused `_M_release`). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_base.h](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_base.h)

[9] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/include/bits/out_ptr.h` (C++23 `out_ptr` / `inout_ptr`). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/out_ptr.h](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/out_ptr.h)

[10] LLVM Project (`llvmorg-23.1.8`) — `libcxx/src/memory.cpp` (`__release_weak` acquire shortcut, `lock()` CAS, 32-bucket `__sp_mut` global table). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/src/memory.cpp)

[11] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/include/bits/shared_ptr_atomic.h` (`std::atomic<std::shared_ptr<T>>` lock/split-count). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_atomic.h](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/shared_ptr_atomic.h)

[12] cppreference — `std::shared_ptr` Thread Safety Guarantees & Aliasing Constructor. [https://en.cppreference.com/w/cpp/memory/shared_ptr](https://en.cppreference.com/w/cpp/memory/shared_ptr)

[13] C++ Core Guidelines — Resource Management (R.20–R.37 Smart Pointer Parameter Passing). [https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines](https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines)

[14] cppreference — `std::enable_shared_from_this`. [https://en.cppreference.com/w/cpp/memory/enable_shared_from_this](https://en.cppreference.com/w/cpp/memory/enable_shared_from_this)

[15] LLVM PR `#194544` — `[libc++][atomics] P2869R4: Remove Deprecated shared_ptr Atomic Access APIs from C++26` (2026). [https://github.com/llvm/llvm-project/issues/194544](https://github.com/llvm/llvm-project/issues/194544)

[16] LLVM Issue `#99980` — `P0718R2: Atomic shared_ptr` tracking issue (2024). [https://github.com/llvm/llvm-project/issues/99980](https://github.com/llvm/llvm-project/issues/99980)

[17] LLVM Issue `#247520` — `LWG4110: shared_ptr(nullptr_t, Deleter) is overconstrained` (2026). [https://github.com/llvm/llvm-project/issues/247520](https://github.com/llvm/llvm-project/issues/247520)

[18] LLVM PR `#251639` — `[libc++] [P3697R1] Harden array access in shared_ptr::operator[]` (2026, open). [https://github.com/llvm/llvm-project/issues/251639](https://github.com/llvm/llvm-project/issues/251639)

[19] cppreference — `std::weak_ptr` & `lock()` Specification. [https://en.cppreference.com/w/cpp/memory/weak_ptr](https://en.cppreference.com/w/cpp/memory/weak_ptr)

[20] cppreference — `std::make_shared` & `std::make_shared_for_overwrite`. [https://en.cppreference.com/w/cpp/memory/shared_ptr/make_shared](https://en.cppreference.com/w/cpp/memory/shared_ptr/make_shared)

---

[← 上一篇：CPP-02 值类别、移动语义、NRVO 与强制拷贝省略](./02-value-categories-move-copy-elision-rvo.md) · [目录](./README.md) · [下一篇：CPP-04 std::string SSO、vector 扩容、deque 与 flat_map →](./04-string-sso-vector-deque-containers.md)
