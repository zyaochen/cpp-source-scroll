# CPP-18｜并发内存模型、原子原语与协程异步｜C++20 无栈协程、协程帧、`CoroSplit`/HALO 与 C++26 `std::execution`

> **一句话**：C++20 无栈协程（Stackless Coroutines）不是操作系统级轻线程，而是由 Clang 与 LLVM `CoroSplit.cpp` 在编译期自动改写而成的「紧凑状态机 + 精确跨 `co_await` 存活变量帧」——承载 100 万并发异步连接时，传统 OS 线程需 ~68.7 GiB 栈内存、64 KiB 有栈协程需 ~61.0 GiB，而 ~192 B 的 C++20 无栈协程帧仅占 **0.18 GiB（瘦身 341.3 倍）**，恢复切换仅 ~4.5 ns（比内核切换快 400 倍）；配合 `await_suspend` 对称转移（`musttail` 尾调用）杜绝深链爆栈、LLVM `CoroElide.cpp` HALO 消除堆分配以及 C++26 P2300 `std::execution` 零堆异步图，现代 C++ 终于同时兼得了同步代码可读性与贴近硬件极限的并发密度。
>
> 🎯 **适用读者**：写过 `co_await` 却被 `promise_type`、`coroutine_handle` 与「临时捕获 Lambda 跨 `co_await` 崩溃 UAF」绕晕，或想彻底看透 LLVM 23.1.8 `CoroSplit.cpp`、`CoroElide.cpp` HALO 优化与 C++26 `std::execution`（P2300）底层机制的网络与异步框架工程师。

## 导读

在单机承载百万级长连接（C1M）的现代网关、消息推送与分布式存储引擎里，传统「一连接一线程」早在二十年前就因内存与内核调度开销彻底破产。之后工业界分化出两条路线：一条是以 Boost.Asio / `epoll` 为代表的回调状态机——快、省内存，但控制流被撕碎成层层嵌套的回调地狱，异常处理、循环与 RAII 资源清理痛苦不堪；另一条是以 `bthread`/Boost.Context 为代表的用户态有栈协程（Stackful Fiber）——写起来像同步代码、兼容旧同步库，但为了防止深层调用栈溢出，每条连接仍得预留 32–64 KiB 独立调用栈，100 万连接立刻吃掉 61 GiB 以上内存。

C++20 无栈协程（Stackless Coroutines [[1]](https://en.cppreference.com/w/cpp/language/coroutines)）走出了第三条极客之路：把手工写状态机的脏活累活全部交给编译器前端（`clang/lib/CodeGen/CGCoroutine.cpp` [[13]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCoroutine.cpp)）与中端（`llvm/lib/Transforms/Coroutines/CoroSplit.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroSplit.cpp)），只为跨越 `co_await` 挂起点依然存活的少数局部变量分配精确字节大小的协程帧，把百万并发内存硬生生从 61 GiB 压缩到 180 MiB（完整底层编译展开示例亦可参阅 Andreas Fertig 的 C++20 协程专著 [[20]](https://andreasfertig.com/books/2021/09/programming-with-cpp20/)）。

本篇锚定 LLVM 23.1.8 协程中端源码（`CGCoroutine.cpp`、`CoroSplit.cpp`、`CoroElide.cpp:237,451`）、C++23 `std::generator`（P2502R2）与 C++26 `std::execution`（P2300R10），系统剖析五个核心层面：

1. 百万连接 341.3 倍内存瘦身与 400 倍切换提速：用 `calc/18.py` 算清 OS 线程、有栈 Fiber 与 C++20 无栈协程的真实资源消耗，并逐字段解剖 LLVM Switch-Resumed ABI 协程帧布局（`resume_fn*`、`destroy_fn*`、`promise`、`index` 与跨点存活变量）。
2. `co_await` 三元协议与对称转移（Symmetric Transfer）：拆解 `await_ready` / `await_suspend` / `await_resume` 协议，揭示为何旧式 `void await_suspend` 连续同步命中会耗尽调用栈，而返回 `coroutine_handle<>` 经 Clang `musttail` 尾调用如何将栈深锁死在 O(1)。
3. LLVM `CoroElide.cpp` HALO（堆分配消除优化）：追踪编译器如何在证明协程生命周期严格嵌套于调用方后，彻底抹除 `operator new`/`delete`，把协程帧直接变成调用者栈上的普通 `alloca`（~1.2 ns）。
4. 头号悬垂红线（捕获 Lambda 协程 UAF）与四大异步模型对比（回调、有栈 Fiber、C++20 协程、C++26 P2300 `std::execution`）。
5. 2026 年 12 月 LLVM 23.x 三起真实协程中端与画像缺陷复盘（`#248074`、`#253387`、`#253817`）及工程选型决策树与 Runbook。

---

## 1. 341 倍内存瘦身与 LLVM `CoroSplit.cpp` 协程帧解剖

### 1.1 100 万并发连接的物理内存与切换延迟实算

【示意】按 `calc/18.py` 量化同一台服务器承载 1,000,000 个同时挂起等待网络 I/O 的异步 RPC 处理器时的真实开销：

- Linux OS 原生线程（每线程 ~64 KiB 已触达用户栈 RSS + 8 KiB 内核栈 ≈ 72 KiB）：100 万线程高达 68.66 GiB 物理内存，且一次内核调度上下文切换耗时 ~1,800 ns，单机几乎不可行。
- 用户态有栈协程（如 64 KiB 独立 Fiber 栈）：虽然切换降到用户态保存 callee-saved 寄存器（~25 ns），但 100 万条独立栈依然吞掉 61.04 GiB 内存，且始终悬着「某次深层调用栈溢出踩坏相邻页」的潜在风险。
- C++20 无栈协程（典型异步 RPC 处理器跨 `co_await` 存活变量 + 帧头 ≈ 192 B）：100 万并发协程帧合计仅占 0.18 GiB（约 183 MiB）——较 64 KiB 有栈协程瘦身 341.3 倍，一次 `handle.resume()` 实质上就是一次 8 B 函数指针间接调用，仅耗时 ~4.5 ns（比 OS 线程切换快 400 倍）。

![100 万并发连接的内存悬崖：OS 线程（68.7 GiB）、有栈协程（61.0 GiB）vs C++20 无栈协程（0.18 GiB）](assets/18-coroutines-frame-halos-sender-receiver/fig-01.svg)
*图 18-01：100 万并发异步任务在 OS 线程（68.7 GiB）、64 KiB 有栈 Fiber（61.0 GiB）与 C++20 无栈协程（0.18 GiB，省 341.3 倍）间的内存与切换耗时对照（来源：`calc/18.py`）。*

### 1.2 `CoroSplit.cpp` 如何把函数切成「入口 Ramp + 状态机 Resume + 清理 Destroy」

当 Clang 前端在任意函数体内检测到 `co_await`、`co_yield` 或 `co_return` 关键字之一时，`clang/lib/CodeGen/CGCoroutine.cpp` [[13]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCoroutine.cpp) 就将该函数标记为协程，按标准生命周期依次插入 `promise` 构造、`initial_suspend`、`try { body } catch (...) { unhandled_exception(); }`、`final_suspend` 骨架，并在 LLVM IR 中发射 `@llvm.coro.id`、`@llvm.coro.begin`、`@llvm.coro.suspend` 等内建标记（详见 LLVM 协程文档 [[4]](https://llvm.org/docs/Coroutines.html)）。随后在中端 `CGSCC` 管线阶段，`llvm/lib/Transforms/Coroutines/CoroSplit.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroSplit.cpp) 对该函数执行一次极其精密的外科手术：

1. 活跃变量分析（Cross-Suspend Liveness）：分析每一个局部变量的存活区间。只在两个 `co_await` 之间短暂用过的临时变量继续留在普通 CPU 寄存器和当前调用栈上；只有真正跨越了 `co_await` 挂起点还需用到的变量与参数，才会被打包搬进协程帧结构体（Coroutine Frame）。同时，对互不重叠的生命周期槽位，`CoroFrame` 会复用同一偏移字节，进一步压缩帧尺寸。
2. 生成标准 Switch-Resumed ABI 协程帧布局（固定前缀对齐保证任意 `std::coroutine_handle<>` 无需知道具体协程类型即可通用恢复/销毁）：
   - Offset `0`（8 B）：`resume_fn` 函数指针（指向拆分出的状态机恢复函数 `foo.resume(Frame*)`）。
   - Offset `8`（8 B）：`destroy_fn` 函数指针（指向异常/取消清理函数 `foo.destroy(Frame*)`）。
   - Offset `16+`：`promise_type` 对象实例（存放返回值/异常指针与调度器钩子）。
   - 紧随其后：状态编号 `index`（记录当前停在第几个 `co_await` 点）+ 全部跨挂起点存活的局部变量与 `Awaiter` 槽位。
3. 一拆为三：原函数本体被拆分成三段机器码——入口函数 `ramp`（通过 `promise_type::operator new` 或全局 `operator new` 分配并初始化协程帧、执行到第一个挂起点后立刻返回 `Task` 对象给调用方）、`resume` 函数（开头是一张按 `frame->index` 跳转的大 `switch` 跳转表，瞬间直达上次挂起的断点继续执行）以及 `destroy` 函数（按当前状态号逆序析构所有已构造的帧内局部变量并释放协程帧）。

![LLVM CoroSplit.cpp 如何把一个异步 C++ 函数拆解成「堆上协程帧 + 状态机恢复函数」](assets/18-coroutines-frame-halos-sender-receiver/fig-02.svg)
*图 18-02：LLVM Switch-Resumed ABI 协程帧从 `resume_fn*`、`destroy_fn*`、`promise_obj` 到跨 `co_await` 变量的紧凑内存布局。*

---

## 2. 对称转移（Symmetric Transfer）与 HALO 堆分配消除

### 2.1 为什么 `await_suspend` 返回 `coroutine_handle<>` 是防爆栈的生命线

每一次 `co_await expr;` 都被编译器展开为对 Awaiter 三个钩子方法的固定编排：

1. `await_ready()`：若异步结果早已就绪（例如本地缓存命中），直接返回 `true` 跳过整个挂起与恢复流程，零开销直线继续执行。
2. `await_suspend(std::coroutine_handle<> self)`：在结果未就绪时被调用，当前协程状态已安全落盘进协程帧，可放心地把 `self` 句柄注册给 `epoll`/`io_uring` 或交给下一个协程。
3. `await_resume()`：协程恢复时调用，取回结果值或重新抛出异步阶段捕获的异常。

这里藏着 C++20 协程设计中最关键的一项演进——对称转移（Symmetric Transfer，详见 Lewis Baker 经典剖析 [[5]](https://lewissbaker.github.io/2020/05/11/understanding_symmetric_transfer)）。在早期 TS 草案中，`await_suspend` 返回 `void` 或 `bool`：当子协程 A 完成并在 `final_suspend` 里想唤醒正在等它的父协程 B 时，只能手写 `continuation.resume();`。倘若一条异步循环连续 10 万次同步命中本地缓存，A 调 B、B 调 A、A 再调 B……调用栈会像递归函数一样一层层持续膨胀，几万次后当场栈溢出（Stack Overflow）崩溃。

C++20 正式允许 `await_suspend` 返回另一个 `std::coroutine_handle<>`（无目标时返回 `std::noop_coroutine()`）。Clang 将这一返回动作直接降级为带 `musttail` 标记的 LLVM 尾调用指令（汇编层编译为单条无栈帧增长的 `jmp [rax]`），在彻底弹掉当前 `resume` 栈帧的同时一步切入目标协程 `B.resume_fn()`，把任意深度的同步/异步链式切换栈深永久锁死在 O(1)。需额外留意的是，`-O0` 调试模式下部分旧版本编译器未能强制尾调用优化，因此在跑百万级链式切换测试时应开启 `-O1` 及以上验证 `musttail` 生效。

![co_await 挂起与对称转移（Symmetric Transfer）完整执行时序：杜绝深链爆栈](assets/18-coroutines-frame-halos-sender-receiver/fig-03.svg)
*图 18-03：`await_ready` 快路径与 `await_suspend` 返回 `coroutine_handle` 经 `musttail` 尾调用实现 O(1) 栈深对称转移的时序。*

### 2.2 LLVM `CoroElide.cpp` HALO：彻底蒸发协程堆分配

既然每个协程默认要 `operator new` 一块 ~192 B 帧，如果一个热循环里嵌套调用了十几个小异步辅助协程，高频堆分配会不会拖慢延迟？答案是 LLVM 中端专门为此内置了 HALO（Heap Allocation eLision Optimization，Gor Nishanov P0981R0 [[6]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2018/p0981r0.html)），落地在 `llvm/lib/Transforms/Coroutines/CoroElide.cpp:237,451` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroElide.cpp)。

当满足两条前提时——(1) 子协程的入口 `ramp` 函数成功被内联进调用者（或经 ThinLTO 跨 TU 导入）；(2) `CoroElidePass` 证明该子协程帧的生命周期严格嵌套在调用者函数执行期之内（即调用者返回前必定已对它执行 `destroy`，且帧指针未逃逸给外部长寿数据结构）——`CoroElide.cpp` 会直接调用 `coro::elideCoroFree` 抹掉成对的 `operator new`/`operator delete`，把原本 192 B 的堆帧改写为调用者栈上的一块普通局部 `alloca`。于是整个子协程的创建、挂起与销毁彻底绕过全局堆分配器，耗时压进 ~1.2 ns（`calc/18.py`）。若目标协程跨编译单元导致 HALO 未触发，还可以直接在 `promise_type` 中重载 `operator new(std::size_t n, Args&...)`，让参数携带请求级 `std::pmr::memory_resource`（见 [CPP-13](./13-allocators-pmr-tcmalloc-jemalloc.md)）实现 O(1) 线性池分配作为第二道兜底。

![LLVM CoroElide.cpp HALO（堆分配消除优化）：把协程帧直接提升到调用者栈上](assets/18-coroutines-frame-halos-sender-receiver/fig-04.svg)
*图 18-04：`CoroElidePass` 借入口内联与逃逸证明，将协程堆帧提升为调用者栈上 `alloca` 实现 0 次堆分配的时序。*

---

## 3. 头号悬垂红线（捕获 Lambda）与 C++26 `std::execution`（P2300）

### 3.1 为什么「临时捕获 Lambda 协程」是 100% 必炸的 UAF 陷阱

如果说传统 C++ 内存安全的第一坑是悬垂引用，那么 C++20 协程的头号杀手一定是捕获变量的临时 Lambda 协程（C++ Core Guidelines CP.51 [[12]](https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines#cp51-do-not-use-capturing-lambdas-that-are-coroutines)）：

```cpp
// 致命 UAF：临时 lambda 闭包在第一次 co_await 返回给调度器后立刻析构
auto spawn_bad(int id) {
    return [id]() -> Task<int> {
        co_await async_sleep(10ms);
        co_return id; // 此时 lambda 的 this 指针已悬垂，读取 id 触发 UAF
    }();
}

// 正确写法：使用无捕获静态/自由协程函数，按值传参让编译器把 id 拷入协程帧
Task<int> spawn_good(int id) {
    co_await async_sleep(10ms);
    co_return id; // id 安全存放在堆上协程帧内部，跨 co_await 永久有效
}
```

根因出人意料地简单：C++ 协程机制只会把「函数形参」拷贝或移动进堆上协程帧，而 Lambda 表达式本质上是一个匿名类对象的 `operator()` 成员函数——它的捕获列表 `[id]` 其实是该匿名对象的成员变量，通过隐式 `this` 指针访问。协程帧里只存了这根指向栈上临时 Lambda 对象的 `this` 指针；一旦协程在第一次 `co_await` 挂起并返回 `Task`，那行语句结束，临时 Lambda 对象当场析构，恢复时再读 `id` 瞬间踩中 Use-After-Free。同样道理，对任意类成员函数协程，在 `co_await` 挂起期间也必须由调用方（如 `shared_from_this`）确保宿主对象 `this` 存活。

![C++20 协程头号悬垂杀手：临时 Lambda 捕获跨 co_await 瞬间触发 Use-After-Free](assets/18-coroutines-frame-halos-sender-receiver/fig-06.svg)
*图 18-06：临时捕获 Lambda 仅将悬垂 `this` 存入协程帧导致恢复期 UAF，对照按值传参安全托管进协程帧。*

### 3.2 四大异步并发范式对比与 C++26 P2300 `std::execution`

C++20 发布后最大的社区槽点是「标准只给了低层协程组装积木，连一个开箱即用的 `std::task<T>` 都没给」。此后标准委员会分两步彻底补齐了高层生态：C++23 率先推出了零样板同步惰性生成器 `std::generator<T>`（P2502R2 [[7]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2502r2.pdf) [[14]](https://en.cppreference.com/w/cpp/coroutine/generator)），无缝对接 `<ranges>`；而真正改变未来十年 C++ 异步与异构计算版图的，则是 C++26 正式入标的 `std::execution`（P2300R10 Sender/Receiver [[8]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2024/p2300r10.html)）：

- 编译期静态组合、绝对零堆分配：通过 `schedule(sched) | then(f) | let_value(g) | when_all(...)` 拼装出的整条异步任务图，在 `connect(sender, receiver)` 时于编译期计算出一个确定的单一 `operation_state` 聚合体，整条链路可以做到 0 次动态 `malloc`、0 次虚函数调用。
- 原生结构化并发与取消传播：任何子任务失败或外部触发 `stop_token` 取消，整个父作用域 `when_all` / `async_scope` 自动按结构化树向上下游安全收敛，绝不留下游离后台僵尸任务。
- 与 C++20 协程完美互补而非取代：P2300 的 Sender 天然可直接 `co_await`——在现代 C++26 架构里，底层高性能并发库、io_uring 与 GPU 异构调度器用 `std::execution`（如参考实现 NVIDIA `stdexec` [[15]](https://github.com/NVIDIA/stdexec)）写成零堆分配引擎，而上层复杂业务编排依然用 `co_await` 写出最清爽的直线同步代码。

### 3.3 协程与异常、取消及调试体验的真实工程边界

在将 C++20 无栈协程大规模铺向生产之前，还有三项实战工程边界必须提前布防：

1. 异常跨挂起点传播与 `unhandled_exception()`：当协程体内抛出未捕获异常时，编译器生成的包裹 `try/catch` 块会自动拦截并调用 `promise.unhandled_exception()`，通常在内部通过 `std::current_exception()` 把异常存入 `std::exception_ptr` 成员，随后经 `final_suspend` 唤醒父协程并在父协程的 `await_resume()` 里调用 `std::rethrow_exception()`。如 [CPP-14](./14-exceptions-zero-cost-unwind-dwarf.md) 所述，高频超时或连接断开错误切勿走协程异常传播，应让 `Task<std::expected<T, Error>>` 直接以值语义返回错误，将异常仅留给极罕见的致命故障。
2. 异步取消与 `stop_token` 穿透：C++20 协程不会像旧式线程中断那样强行在任意字节处撕裂执行；安全取消必须依靠协作式 `std::stop_token`（或框架内置取消令牌）逐层穿透到底层 `epoll`/`io_uring` 挂起点，及时撤销内核监听句柄、恢复协程沿正常 RAII 路径析构局部变量并平稳收敛，绝不能在协程仍挂在内核回调队列里时强行调用 `handle.destroy()`，否则 I/O 完成回调唤醒已销毁句柄会立刻引发严重 UAF。
3. 异步调用栈调试（Async Stack Traces）：由于无栈协程恢复时每次都是从事件循环顶层直接调用 `resume_fn()`，GDB/LLDB 里敲 `bt` 往往只能看到当前这一层协程函数和底层的 `epoll_wait`，丢失了「究竟是哪个父协程一路 `co_await` 调到这里」的完整异步血缘链。现代生产框架（如 Folly.coro）会在每个 `promise_type` 里串联一条极轻量的 `AsyncStackFrame` 双向链表指针（仅 16–24 B），配合 LLDB Python 扩展脚本即可在 coredump 离线排查时完整还原出跨 20 层异步 RPC 的逻辑调用栈；同时开启编译器 `-fno-omit-frame-pointer` 并记录每一层挂起时的协程创建源位置（`std::source_location::current()`），能让异步恢复节点与底层 `io_uring` 回调栈帧清晰衔接，极大缩短线上超时与资源泄漏故障的定界耗时。

![C++ 异步并发四大模型对照：回调地狱、有栈协程、C++20 无栈协程与 C++26 std::execution](assets/18-coroutines-frame-halos-sender-receiver/fig-05.svg)
*图 18-05：异步回调、有栈 Fiber、C++20 无栈协程与 C++26 P2300 `std::execution` 在开销、组合性与痛点上的四维对照。*

---

## 4. 【公开记录】LLVM 23.x 协程中端与画像的三起真实上游缺陷复盘

【公开记录】协程把普通函数撕成多段状态机再交给中端优化器，是编译器里交互最复杂的模块之一。仅在 2026 年 12 月，LLVM 23.x 上游就连续披露并追踪了三起具有代表性的协程缺陷：

1. 内联汇编 `callbr` 输出跨 `co_await` 引发 `CoroSplit` 崩溃（`llvm/llvm-project#248074`，2026-12-02 [[9]](https://github.com/llvm/llvm-project/issues/248074)）：当协程内部调用的一个被内联辅助函数包含 `asm goto`（LLVM IR `callbr`）且其输出值跨越 `co_await` 挂起点存活时，`coro::getSpillInsertionPt` 在寻找将值写入协程帧的安全插入点时未能正确处理 `callbr` 终结指令边，直接引发编译器崩溃。
2. 复杂协程状态机优化误编译（`llvm/llvm-project#253387`，2026-12-16 [[10]](https://github.com/llvm/llvm-project/issues/253387)）：在开启中端优化编译复杂 C++20 协程状态机时，跨挂起点局部变量与内存槽位的别名/生命周期在 `CoroSplit` 拆分边界产生失配（相关重物化修复另见 `#247047` [[16]](https://github.com/llvm/llvm-project/issues/247047)），导致运行期行为偏离源码语义。
3. SamplePGO / AutoFDO 画像与 C++20 协程拆分函数映射失准（`llvm/llvm-project#253817`，2026-12-17 [[11]](https://github.com/llvm/llvm-project/issues/253817)）：开启线上 LBR 采样的 SampleProfile 优化时，因协程在 `CoroSplit` 后分裂出 `ramp`/`resume`/`destroy` 多份克隆体，旧版采样匹配逻辑未能准确把线上样本回填给拆分后的恢复函数，直接影响了 AutoFDO 收益；上游于 2026 年 12 月立项追踪协程样本画像对齐改进（仍处于推进中）。

![LLVM 23.x 协程降级、内联汇编与画像优化的三起真实上游缺陷复盘（2026-11/12）](assets/18-coroutines-frame-halos-sender-receiver/fig-07.svg)
*图 18-07：LLVM `#248074`、`#253387` 与 `#253817` 三起 2026 年 12 月协程中端与画像缺陷复盘。*

工程选型切忌盲目追新，按四步异步选型决策树对号入座最稳妥：必须兼容深层不可改写同步旧库选有栈 Fiber；可控源码的十万至百万级异步 I/O 服务选 C++20 无栈协程（搭配 Boost.Asio [[17]](https://think-async.com/Asio/) / Folly.coro [[18]](https://github.com/facebook/folly/tree/main/folly/coro) / `libunifex` [[19]](https://github.com/facebookexperimental/libunifex)）；面向异构 CPU+GPU 零堆分配任务图提前对接 P2300 `stdexec`；几千连接以内的常规业务保持简洁线程池即可。

![C++20 协程、有栈协程与 P2300 异步选型树](assets/18-coroutines-frame-halos-sender-receiver/fig-08.svg)
*图 18-08：基于同步库依赖、百万连接规模与异构调度需求的四步异步模型选型决策树。*

---

## 5. 演进全景：从回调地狱到 C++20 协程、C++23 `generator` 与 C++26 P2300

C++ 异步并发二十年走过了一条从「底层机制先行」到「高层结构化标准统一」的清晰主线：

1. 2005–2016（回调与有栈 Fiber 双雄）：`epoll`/Asio 回调与用户态 Fiber 率先破解 C10K，但分别受困于控制流撕裂与 61 GiB 栈内存墙。
2. 2020（C++20 无栈协程语言内核落地）：`co_await` + `CoroSplit`/HALO 把百万连接压至 180 MiB，确立无栈协程底层 ABI 主流地位。
3. 2023（C++23 `std::generator` 首发）：首个标准库协程类型落地，验证与范围适配器零开销协同。
4. 2026（C++26 P2300 `std::execution` 集大成）：Sender/Receiver 零堆静态任务图、结构化取消与 CPU/GPU 异构统一调度正式入标，与 C++20 协程合流成完整的现代 C++ 异步大厦。

![C++ 异步并发二十年演进：从回调地狱到 C++20 无栈协程、C++23 generator 与 C++26 P2300](assets/18-coroutines-frame-halos-sender-receiver/fig-09.svg)
*图 18-09：2005 至 2026 年 C++ 异步并发体系的四代演进路线。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 绝不手写带变量捕获的临时 Lambda 协程（`[x]() -> Task { co_await ...; }`，违背 CP.51 必出 UAF）：一律改写为自由/静态协程函数按值传参，或者对非临时成员协程用 `shared_from_this()` 明确锁定宿主生命周期。
- [ ] 所有自定义 `Task` / `Awaiter` 的 `final_suspend` 与链式交接必须实现对称转移（`await_suspend` 返回 `std::coroutine_handle<>`，无后继返回 `std::noop_coroutine()`）：严禁在 `void await_suspend` 中递归调用 `next.resume()`，并用 100 万次连续同步就绪循环单测验证栈深恒定 O(1)。
- [ ] 警惕协程参数里的 `std::string_view`、`std::span` 与 `const T&` 悬垂引用：协程帧只拷贝引用/视图指针本身（8–16 B），不会延长外部临时对象的生命期；一旦协程可能脱出当前表达式异步挂起，参数必须按值传入 `std::string` / `std::vector` 或显式托管所有权。
- [ ] 严禁在 `co_await` 挂起点跨越 `std::lock_guard<std::mutex>` 持锁休眠：协程恢复后极可能被线程池调度到另一个操作系统线程上运行，由非加锁线程调用 `mutex.unlock()` 属于明确未定义行为（直接崩溃或永久死锁）；跨挂起点互斥必须使用专门的异步协程锁（如 `folly::coro::Mutex` / `asio::experimental::channel`）。
- [ ] 警惕协程体内跨 `co_await` 缓存 `thread_local` 变量指针或引用：恢复后切换物理线程会让你静默读写到旧线程的 TLS 槽位引发隐蔽数据竞争；如需在协程里读 TLS，禁止将其缓存在跨挂起点的局部变量中（或给辅助函数加 `[[gnu::noinline]]` 避免 LLVM 跨点 CSE 合并 TLS 地址）。
- [ ] 缩减协程帧体积以进一步压榨百万连接内存与缓存局部性：用局部 `{ ... }` 块作用域及时销毁不需要跨越 `co_await` 的大临时对象（如 4 KiB 解析缓冲），防止 `CoroSplit` 误判其跨挂起点存活而塞进堆帧。
- [ ] 对高频短生命周期协程（如解析器内部小任务）用 `promise_type::operator new` 接入 PMR / 线程本地 Slab 池，或通过同 TU 定义 + ThinLTO 解锁 LLVM `CoroElide` HALO 堆分配消除，并用 `clang++ -O2 -S -emit-llvm` 核验 `@_Znwm` 堆分配已消失。
- [ ] 生产异步服务切勿从零手写完整协程运行时与调度器：优先选用经过大规模验证的成熟库（Boost.Asio C++20 协程、Folly.coro、Seastar、NVIDIA `stdexec`），并严格执行结构化并发（如 `async_scope`）保证服务优雅停机时 0 孤儿协程泄漏。
- [ ] 协程重度工程在 CI 强制叠加 ASan + UBSan 跑异步取消与超时边界测试，并避免把含 `asm goto`（`callbr`）的内联底层汇编代码直接混入协程体（防 `#248074`）。
- [ ] 开启线上 AutoFDO/SamplePGO 优化重度协程服务前，确认目标工具链已包含上游围绕 `#253817` 追踪的协程样本映射修复，并用真实压测对拍验证 P99 与吞吐正向收益后再全量放开。

---

## 参考文献

[1] cppreference — Coroutines (C++20 `co_await`, `co_yield`, `co_return`, `promise_type` & `coroutine_handle`). [https://en.cppreference.com/w/cpp/language/coroutines](https://en.cppreference.com/w/cpp/language/coroutines)

[2] LLVM Project (`llvmorg-23.1.8`) — `llvm/lib/Transforms/Coroutines/CoroSplit.cpp` (Switch-Resumed ABI splitting & frame layout). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroSplit.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroSplit.cpp)

[3] LLVM Project (`llvmorg-23.1.8`) — `llvm/lib/Transforms/Coroutines/CoroElide.cpp` (HALO heap allocation elision optimization). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroElide.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/llvm/lib/Transforms/Coroutines/CoroElide.cpp)

[4] LLVM Documentation — Coroutines in LLVM (`@llvm.coro.*` Intrinsics & ABI). [https://llvm.org/docs/Coroutines.html](https://llvm.org/docs/Coroutines.html)

[5] Lewis Baker — C++ Coroutines: Understanding Symmetric Transfer (2020). [https://lewissbaker.github.io/2020/05/11/understanding_symmetric_transfer](https://lewissbaker.github.io/2020/05/11/understanding_symmetric_transfer)

[6] Gor Nishanov & Richard Smith (ISO C++ Paper P0981R0) — HALO: Coroutine Heap Allocation eLision Optimization. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2018/p0981r0.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2018/p0981r0.html)

[7] ISO C++23 Paper P2502R2 — `std::generator`: Synchronous Coroutine Generator for Ranges. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2502r2.pdf](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2502r2.pdf)

[8] ISO C++26 Paper P2300R10 — `std::execution` (Senders, Receivers & Structured Concurrency). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2024/p2300r10.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2024/p2300r10.html)

[9] LLVM Issue `#248074` — `[Coroutines] coro::getSpillInsertionPt crashes when callbr (asm goto) output from inlined helper lives across co_await` (2026). [https://github.com/llvm/llvm-project/issues/248074](https://github.com/llvm/llvm-project/issues/248074)

[10] LLVM Issue `#253387` — `Miscompile with coroutines` (2026). [https://github.com/llvm/llvm-project/issues/253387](https://github.com/llvm/llvm-project/issues/253387)

[11] LLVM Issue `#253817` — `[SampleProfile][coro] Use sample profiles correctly for C++ coroutines` (2026, open). [https://github.com/llvm/llvm-project/issues/253817](https://github.com/llvm/llvm-project/issues/253817)

[12] C++ Core Guidelines — CP.51: Do Not Use Capturing Lambdas That Are Coroutines. [https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines#cp51-do-not-use-capturing-lambdas-that-are-coroutines](https://isocpp.github.io/CppCoreGuidelines/CppCoreGuidelines#cp51-do-not-use-capturing-lambdas-that-are-coroutines)

[13] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/CGCoroutine.cpp` (Clang coroutine AST-to-LLVM-IR lowering). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCoroutine.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCoroutine.cpp)

[14] cppreference — `std::generator` (C++23 Standard Synchronous Coroutine Range). [https://en.cppreference.com/w/cpp/coroutine/generator](https://en.cppreference.com/w/cpp/coroutine/generator)

[15] NVIDIA `stdexec` — Reference Implementation of P2300 `std::execution`. [https://github.com/NVIDIA/stdexec](https://github.com/NVIDIA/stdexec)

[16] LLVM PR `#247047` — `[CoroSplit] Rematerialize insertvalue/insertelement` (2026). [https://github.com/llvm/llvm-project/issues/247047](https://github.com/llvm/llvm-project/issues/247047)

[17] Boost.Asio / Standalone Asio — C++20 Coroutines (`asio::awaitable` & `co_spawn`). [https://think-async.com/Asio/](https://think-async.com/Asio/)

[18] Meta Folly — `folly::coro` Production C++20 Coroutine Library & AsyncScope. [https://github.com/facebook/folly/tree/main/folly/coro](https://github.com/facebook/folly/tree/main/folly/coro)

[19] Meta `libunifex` — Unified Executors & Sender/Receiver C++ Framework. [https://github.com/facebookexperimental/libunifex](https://github.com/facebookexperimental/libunifex)

[20] Andreas Fertig — Programming with C++20: Coroutines Under the Hood. [https://andreasfertig.com/books/2021/09/programming-with-cpp20/](https://andreasfertig.com/books/2021/09/programming-with-cpp20/)

---

[← 上一篇：CPP-17 `std::mutex`、`futex`、条件变量、`std::latch` 与 C++20 `atomic::wait`](./17-mutex-futex-condition-variable-latch.md) · [目录](./README.md) · [下一篇：CPP-19 C++20/23 Ranges、Views、`std::span`、`std::mdspan` 与零成本抽象边界 →](./19-ranges-views-span-simd-zero-abstraction.md)
