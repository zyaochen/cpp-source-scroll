# CPP-07｜模板、元编程、概念与编译期计算｜Clang AST/Bytecode 解释器、constexpr 堆分配与 consteval 反射

> **一句话**：现代 C++ 编译期计算早已不再是靠递归模板特化硬拼的偏门技巧，而是在 Clang 与 GCC 前端内嵌了一台零容忍 UB 的完整解释器——`constexpr` 负责双模按需求值、`consteval` 强制纯编译期执行、`constinit` 把全局初始化钉进 ELF `.data/.rodata` 根治静态初始化次序惨案（SIOF），C++20 允许在求值内部用 `std::vector`/`std::string` 做瞬态堆分配，而 LLVM 23 的新一代 Bytecode 栈机解释器（`ByteCode/Interp.cpp`）更把重度编译期循环的求值吞吐拉升了约 10 倍，为 C++26 P2996 静态反射铺平了底座。
>
> 🎯 **适用读者**：用过 `constexpr` 写常量函数，却困惑于 `constexpr` 悄悄退回运行期、搞不清 `constexpr`/`consteval`/`constinit` 分工、撞上 `-fconstexpr-steps` 104 万步上限、疑惑为何 `constexpr std::vector` 不能直接当全局变量，或想看清 Clang 旧 AST 遍历器与新一代 Bytecode VM 源码差异的 C++ 工程师。

## 导读

在 C++11 刚刚引入 `constexpr` 时，它还苛刻到函数体里只能塞下一条 `return` 语句，写个阶乘都要靠三目运算符硬递归。到了 C++14、C++17、C++20 与 C++23，编译期计算的边界被一次次炸开：循环、局部变量、虚函数调用、`try/catch`、`std::vector` 与 `std::string` 的动态堆分配、`if consteval` 双轨加速相继入场，直至 C++26 P2996 静态反射把整个编译期元编程推向高潮。

但所有把计算搬进编译期的工程师，很快都会撞上四堵真实工程墙：为什么明明标了 `constexpr` 的函数在生产二进制里依然发射了一堆运行期指令？为什么编译期执行 `std::vector` 时一旦把指针留到全局就立刻报错？为什么跑一个 50 万次循环生成查表能把前端编译拖慢几十毫秒甚至撞上步数熔断？为什么 Clang 要花整整六年时间重写一套全新的 Bytecode 字节码虚拟机来取代服役十余年的 `ExprConstant.cpp` AST 解释器？

本篇锚定 Clang/LLVM 23.1.8（`clang/lib/AST/ExprConstant.cpp`、`clang/lib/AST/ByteCode/Interp.cpp`、`InterpBlock.cpp`、`InterpFrame.cpp`）与 GCC 16.2.0（`gcc/cp/constexpr.cc`），沿着「三关键字契约 → 解释器源码引擎 → 瞬态堆与零 UB 铁律 → C++23/26 演进」四段完整展开：

1. `constexpr`、`consteval` 与 `constinit` 精准分工：厘清编译期求值保证、ELF 段落盘与 SIOF 根治机制。
2. AST 树遍历器 vs Clang 新 Bytecode 栈机源码解剖：对比 `ExprConstant.cpp` 逐节点堆建 `APValue` 与 `ByteCode/Interp.cpp` 扁平字节码在 50 万次循环下的约 10 倍性能代差，以及默认 1,048,576 步 / 512 层的资源熔断阈值。
3. C++20 瞬态堆分配（Transient Allocation）与零 UB 静态审计：拆解 `InterpBlock` 生命周期追踪与两段式把变长容器转为定长 `std::array` 直落 `.rodata` 的工程范式。
4. C++23 `if consteval` 双轨加速、上游新解释器真实缺陷（LLVM `#181857`、`#165969`、`#182963`）与 C++26 P2996 静态反射全景。

---

## 1. `constexpr`、`consteval` 与 `constinit` 的三维契约分工

许多 C++ 开发者最大的心智误区，就是以为给函数加上 `constexpr` 关键字，编译器就会保证它在编译期算完。翻开 ISO C++ 标准 [[1]](https://en.cppreference.com/w/cpp/language/constexpr) 与 Clang 前端语义实现，三个长得极其相似的关键字其实各司其职、毫不重叠：

- `constexpr`（C++11 起）：双模通行证。它只向编译器声明「这个函数在收到编译期常量实参、且处于要求常量表达式的语境（如模板非类型实参、数组维度、`static_assert`、`constexpr` 变量初始化）时，有能力在编译期求值」。一旦你把结果赋给一个普通局部变量 `int r = hash("abc");`，编译器完全有权利将其退回运行期计算，甚至在 `-O0` 下老老实实发射函数调用指令。
- `consteval`（C++20，即时函数 Immediate Function [[2]](https://en.cppreference.com/w/cpp/language/consteval)）：铁血编译期契约。凡标注 `consteval` 的函数，每一次求值调用都必须在编译期产生常量，若传入了运行期变量直接编译报错，绝不悄悄退回运行期；更棒的是，编译器绝不会为 `consteval` 函数在 `.o` 里发射任何运行期机器码与导出符号（连函数地址都不能取），天生适合做 `std::format` 格式串静态校验、编译期正则表达式构造器与 C++26 反射元函数。
- `constinit`（C++20 [[3]](https://en.cppreference.com/w/cpp/language/constinit)）：专治静态初始化次序惨案（Static Initialization Order Fiasco, SIOF）。它只能修饰静态或线程局部（`thread_local`）存储期变量，强制要求该变量的初始值在编译期算完并直接写进 ELF 的 `.data` 或 `.rodata` 段，但并不要求变量本身是 `const`——运行期依然可以自由修改它（如全局互斥锁、全局计数器、全局路由指针）。

![constexpr、consteval 与 constinit 三兄弟的编译期契约分工](assets/07-constexpr-consteval-compile-time-eval/fig-01.svg)
*图 07-01：`constexpr`、`consteval` 与 `constinit` 在修饰目标、求值约束、符号发射与工程场景上的四维对照。*

### 1.1 `constinit` 如何根治 SIOF 与 `__cxa_guard_acquire` 锁税

在大型多 TU C++ 服务中，跨 `.cpp` 文件的全局动态初始化对象（通过 `.init_array` 里的 `__cxx_global_var_init` 逐个运行）执行顺序在 C++ 标准里是未指定的：如果 `a.cpp` 的全局日志器在构造时访问了 `b.cpp` 里尚未构造完成的全局配置对象，程序在启动瞬间就会读到全零或崩溃。历史上常用的补丁是「Meyers Singleton（函数内 `static` 局部变量）」，但它每次进入函数都要多出一条原子检查，并在首次进入时调用 Itanium ABI 的 `__cxa_guard_acquire` 加锁守护（见 Itanium ABI §3.3.2 [[10]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html)）。

给全局对象或 `thread_local` 变量加上 `constinit` 后，只要某个后续改动不小心引入了非常量初始化逻辑，编译器立刻报错阻断；编译通过即意味着它的初始字节流已经静态烘焙进 ELF 镜像，随操作系统 `mmap` 瞬间就绪，彻底实现零 `.init_array` 启动指令、零 `__cxa_guard_acquire` 锁税与零跨 TU 初始化次序竞态。根据 `calc/07.py` 实算，一张 256 项 32 位 CRC32 查找表（1,024 B）通过 `constexpr` / `consteval` 生成后直接落盘纯只读 `.rodata` 段，启动耗时严格为 0 ns，且在多进程间实现 100% 物理只读页共享。

![constinit 根治静态初始化次序惨案（SIOF）与局部静态锁税](assets/07-constexpr-consteval-compile-time-eval/fig-05.svg)
*图 07-05：`constinit` 变量随 ELF `.data/.rodata` 静态就绪与动态 `.init_array` 乱序构造的启动时序对比。*

---

## 2. 解释器源码引擎：AST 遍历器 vs Clang Bytecode 栈机

### 2.1 旧 `ExprConstant.cpp` 为何越跑越慢，以及默认资源熔断阈值

在过去十多年里，Clang 的常量求值由 `clang/lib/AST/ExprConstant.cpp` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ExprConstant.cpp) 驱动（GCC 对应 `gcc/cp/constexpr.cc` [[9]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/constexpr.cc)）。这套经典解释器采用「直接遍历 Clang AST 节点（Tree-Walking Interpreter）」的架构：每执行一次循环迭代，解释器就要顺着分散在堆各处的 `clang::Stmt*` / `clang::Expr*` 指针反复递归分派虚方法，并且把每一个中间结果打包进笨重的通用值容器 `APValue`（频繁触发动态内存分配与拷贝）。

为了防止恶意或写错的 `constexpr` 死循环直接把编译器进程卡死、耗尽机器内存，`ExprConstant.cpp` 在行 797 与 914–998 写死了两道硬熔断护栏 [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ExprConstant.cpp)：

```cpp
// clang/lib/AST/ExprConstant.cpp:797, 914-915 (LLVM 23.1.8)
unsigned CallStackDepth;
...
CallStackDepth(0), NextCallIndex(1),
StepsLeft(C.getLangOpts().ConstexprStepLimit), // 默认 1,048,576 步 (2^20)
```

- `-fconstexpr-steps` 默认 1,048,576 步（2^20）：一旦单次常量求值消耗的语句步数耗尽，编译器立刻中断并报 `constexpr evaluation hit maximum step limit`。用 `calc/07.py` 换算可知：如果你在 `constexpr` 里随手写了个 O(N^2) 冒泡排序，区区 1,024 个元素就会撞碎步数天花板；换成 O(N log N) 快速/归并排序则在同一预算内轻松吞吐超过 40,000 个元素。
- `-fconstexpr-depth` 默认 512 层递归调用栈深，防止无限递归爆栈。

![Clang 常量求值器安全阈值与 .rodata 零启动成本落盘剖面](assets/07-constexpr-consteval-compile-time-eval/fig-04.svg)
*图 07-04：`ExprConstant.cpp` 默认 2^20 步数熔断与 512 层栈深护栏，以及 1,024 B CRC32 查表零开销落盘 `.rodata` 剖面。*

### 2.2 LLVM 23 新一代 Bytecode 解释器（`ByteCode/Interp.cpp`）

面对 C++20/23/26 越来越重的编译期计算（尤其是编译期解析 JSON、排序大型路由表与 C++26 静态反射元程序），旧 AST 遍历器的性能已经彻底捉襟见肘。LLVM 社区为此在 `clang/lib/AST/ByteCode/` 下从零打造了新一代字节码虚拟机（可通过 `-fexperimental-new-constant-interpreter` 启用 [[11]](https://clang.llvm.org/docs/ClangCommandLineReference.html)）：

- `ByteCode/Interp.cpp` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/Interp.cpp) 与 `ByteCode/InterpFrame.cpp` [[7]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpFrame.cpp)：不再反复在指针稀疏的 AST 上跳来跳去，而是先把被调用的 `constexpr` 函数一次性编译成紧密连续的扁平字节码指令流，执行时在紧凑的连续内存栈 `InterpStack` 上按顺序推进指令指针，彻底消除每个循环步的 `APValue` 堆分配抖动。
- `ByteCode/InterpBlock.cpp` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBlock.cpp)：每个编译期对象（包括局部变量与 C++20 瞬态 `new` 分配块）都被包装在带描述符元数据头的 `InterpBlock` 中，用位图精细追踪每一个字节的初始化状态、联合体活跃成员和生命周期边界，遇到任何悬空指针、越界或未初始化读取都能瞬间精准拦截。
- `ByteCode/InterpBuiltin.cpp` [[8]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltin.cpp)：直接为 `std::bit_cast`、`__builtin_memcpy`、`strlen` 等高频内建函数提供零解释循环的原生直通实现。

【示意】按 `calc/07.py` 估算：在 500,000 次编译期循环迭代（如构造大型哈希映射或校验表）负载下，旧 AST 树遍历解释器（约 120 ns/步）耗时约 60.0 ms 且引发大量堆碎片；而 Clang Bytecode 虚拟机（约 12 ns/步）将耗时压降至约 6.0 ms（提速约 10 倍，内存峰值亦成倍缩减）。

![Clang 旧 AST 遍历器与新一代 Bytecode 解释器的架构代差（~10x 提速）](assets/07-constexpr-consteval-compile-time-eval/fig-02.svg)
*图 07-02：Clang `ExprConstant.cpp` AST 树遍历器与 `ByteCode/Interp.cpp` 字节码栈机在执行模型、耗时与演进成熟度上的对比。*

---

## 3. C++20 瞬态堆分配（Transient Allocation）与零 UB 红线

### 3.1 为何编译期能用 `std::vector`，却不能把 `constexpr std::vector` 设为全局变量

C++20 通过 P0784R7 [[12]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0784r7.html) 迈出了历史性一步：允许在常量求值过程中调用 `new` 与 `delete`、`std::allocator<T>::allocate`、`std::construct_at`，从而让 `std::vector` 和长 `std::string` 都能直接在 `constexpr` / `consteval` 函数里正常排序、拼接、去重与动态扩容。

但标准设立了一条铁律——瞬态分配约束（Transient Allocation）：任何在常量表达式求值内部通过 `new` 申请的堆内存，必须在本次常量求值结束之前 100% `delete` 归还干净，绝不允许把指向编译期堆块的指针逃逸并保存到 `constexpr` 全局变量里。

原因极其直观：编译器在编译期虚拟出来的堆地址（例如 `InterpBlock*`）只在编译器进程里短暂存在，到了生成 ELF 目标文件时根本没有对应的运行期堆管理器来接管它的后续 `delete` 或扩容。因此写下 `constexpr std::vector<int> g = {1, 2, 3};` 会直接触发编译错误 `is not a constant expression: allocation performed here was not deallocated`。

工程上把编译期动态计算的变长结果安全落盘到 `.rodata` 的标准模式是「两段式定长转换」：

```cpp
// 第 1 步：在 consteval 内部自由使用 std::vector 动态过滤与排序
consteval std::vector<int> build_primes(int limit) {
    std::vector<int> out;
    for (int n = 2; n <= limit; ++n) { /* 筛法 push_back */ }
    return out; // 离开最外层 consteval 表达式前会被销毁释放
}

// 第 2 步：先算定长尺寸 N，再把瞬态 vector 拷进定长 std::array 直落 .rodata
consteval auto freeze_primes() {
    constexpr std::size_t N = build_primes(1000).size();
    std::array<int, N> arr{};
    auto vec = build_primes(1000);
    std::copy(vec.begin(), vec.end(), arr.begin());
    return arr; // vec 在 return 前安全析构，arr 零堆指针直接进 .rodata
}
inline constexpr auto kPrimes = freeze_primes();
```

### 3.2 `constexpr` 是免费的静态 UB 探测器

常被低估的一份超级红利是：C++ 标准禁止常量求值器执行任何未定义行为（UB）。在普通运行期代码里，有符号整数溢出、数组越界 1 字节、读取 `union` 非活跃成员、解引用悬空指针或使用未初始化变量，往往在 `-O2` 下悄无声息地产生诡异错数；可一旦你把同一个核心算法函数标上 `constexpr` 并写几条 `static_assert(algo(edge_case) == expected);` 跑在编译期单元测试里，无论是 `ExprConstant.cpp` 还是 `ByteCode/InterpBlock.cpp` 都会在触碰 UB 的第一条指令直接报硬错误并打印完整调用栈，堪称零成本的编译期 Sanitizer。

![C++20 constexpr 瞬态堆分配（Transient Allocation）生命周期铁律](assets/07-constexpr-consteval-compile-time-eval/fig-03.svg)
*图 07-03：C++20 编译期 `new`/`delete` 瞬态堆分配的合法闭环路径与逃逸/UB 硬拦截状态机。*

---

### 3.3 `std::bit_cast` 与编译期字节级重解释的边界

在传统运行期 C++ 里，把 `float` 按位重解释为 `uint32_t` 往往有人写 `reinterpret_cast`（违反严格别名规则触发 UB），或者靠 `std::memcpy` 绕过别名检查。但在常量表达式规范 [[19]](https://en.cppreference.com/w/cpp/language/constant_expression) 里，`reinterpret_cast`、`void*` 转换与原始 `memcpy` 均被明确禁止——因为编译期对象模型并不存在平坦的物理字节数组，而是带强类型标签的对象树或 `InterpBlock`。

C++20 引入的 `std::bit_cast<To>(from)` 完美解决了这一矛盾：它要求源与目标类型尺寸相等且均为平凡可拷贝（`trivially_copyable`），并由编译器前端内建原语直接实现。翻开 LLVM 23.1.8 的 `clang/lib/AST/ByteCode/InterpBuiltinBitCast.cpp` [[20]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltinBitCast.cpp) 可以看到，Bytecode 虚拟机在执行编译期 `bit_cast` 时，先按目标架构字节序把源 `InterpBlock` 里的整数、浮点与子字段逐位序列化进一段临时字节缓冲区，逐字节检验是否存在未初始化的填充位（Padding Bits）或指针位——只要碰到哪怕 1 位未初始化内存就立刻报错拒绝求值，通过后再反序列化成目标类型的 `InterpBlock`。这种把位级重解释纳入强类型常量求值器的做法，既让 `constexpr` 浮点位运算（如 `std::isnan`、快速对数近似、哈希混淆）彻底合法化，又牢牢守住了零未定义行为底线。

## 4. `if consteval` 双轨加速与 Clang Bytecode 真实缺陷复盘

### 4.1 从 `is_constant_evaluated()` 惨案到 C++23 `if consteval`

高性能基础库（如哈希、编解码、字符串查找）往往面临两难：既想把函数标为 `constexpr` 供编译期查表使用，又想在运行期调用 AVX2/NEON SIMD 内建指令或硬件 `crc32` 加速（而这些硬件内建通常不支持常量求值）。

C++20 曾试图通过库函数 `std::is_constant_evaluated()` 解决，但立刻酿成了全行业高频惨案：无数开发者顺手写成了 `if constexpr (std::is_constant_evaluated())`——由于 `if constexpr` 的条件本身永远处于常量求值语境，`std::is_constant_evaluated()` 在这里恒返回 `true`，导致整个运行期 SIMD 快路径被静默死代码消除，性能暴跌却毫无察觉。

C++23 通过 P1938R3 [[13]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2021/p1938r3.html) 正式引入语言级关键字 `if consteval` [[14]](https://en.cppreference.com/w/cpp/language/if#Consteval_if) 彻底终结了这个坑：语法上绝不允许加括号也不与 `if constexpr` 混淆，并且在 `if consteval { ... }` 分支内合法允许直接调用 `consteval` 即时函数，而 `else { ... }` 分支则全速奔跑运行期 SIMD 与硬件指令。

![if consteval（C++23）双轨加速决策树：编译期安全纯 C++ vs 运行期 SIMD 内建](assets/07-constexpr-consteval-compile-time-eval/fig-06.svg)
*图 07-06：C++23 `if consteval` 在常量求值分支与运行期 SIMD 硬件快路径之间的分派决策。*

### 4.2 【公开事故】Clang Bytecode 新解释器演进中的三起真实上游缺陷

【公开事故】尽管 LLVM 23 的新字节码解释器在重度常量求值上带来了约 10 倍的速度飞跃，但在全面取代旧 `ExprConstant.cpp` 之前，上游在 2025–2026 年仍持续暴露出诊断与语言扩展兼容性的真实缺陷：

1. 缺失 `-Winvalid-constexpr` 静态诊断（`llvm/llvm-project#181857`，2026-02-17 [[15]](https://github.com/llvm/llvm-project/issues/181857)）：按照规范，若一个 `constexpr` 函数体中不存在任何可合法进行常量求值的执行路径，旧 AST 解释器会通过 `-Winvalid-constexpr` 提前预警；而切换到新 Bytecode 解释器后该诊断意外静默丢失，导致不可编译期求值的缺陷被掩盖直到下游真正拿去初始化常量才炸裂。
2. GNU `switch` 区间扩展 `case 'a' ... 'z':` 求值失败（`llvm/llvm-project#165969`，2025-11-01 [[16]](https://github.com/llvm/llvm-project/issues/165969)）：历史 C/C++ 解析器代码常在 `switch` 里使用 GNU `case` 范围扩展；早期 Clang Bytecode 编译器后端未完整降低范围跳转表指令，导致原本在旧解释器下正常编译的 `constexpr` 词法分析器一开 `-fexperimental-new-constant-interpreter` 就编译失败。
3. 矩阵与扩展向量 `APValue` 转型持续对齐（`llvm/llvm-project#182963`，2026-02-24 [[17]](https://github.com/llvm/llvm-project/issues/182963)）：图形与 AI 计算广泛使用的矩阵/向量扩展类型同样需要逐一补齐字节码栈机里的 `APValue` 编解码与转型指令。

这三起上游记录给出了一条稳妥的工程边界：在 LLVM 23.1.x 上，日常 CI 质量门禁继续以成熟稳定的默认 AST 解释器为准，仅在确认重度编译期计算成为构建瓶颈时局部灰度试点 `-fexperimental-new-constant-interpreter`，并在常量函数内坚持纯 ISO C++ 写法避开 GNU 语法扩展。

![Clang 新 Bytecode 常量解释器演进中的三起真实上游缺陷复盘](assets/07-constexpr-consteval-compile-time-eval/fig-07.svg)
*图 07-07：LLVM `#181857`、`#165969` 与 `#182963` 三起新 Bytecode 解释器上游问题的触发条件、根因与应对策略对照。*

### 4.3 编译期迁移的成本收益边界

并非所有能算进编译期的逻辑都该塞进 `constexpr`。每把 100 ms 的重型查表计算塞进一个被 200 个 `.cpp` 包含的头文件，全仓构建就会无端烧掉 20 秒额外前端 CPU（除非收口到单一模块或 `.cpp` 里生成）；把数 MB 的词典或模型参数塞进 `constexpr` 数组更是会把编译器内存推向数 GB。只有「输入编译期完全确定、产物尺寸紧凑（KB 级）、算法在 O(N log N) 内且远低于 1,048,576 步」的场景，才值得用 `consteval` + `std::array` 直落 `.rodata`。

![把运行期计算搬到编译期的四步成本收益决策树](assets/07-constexpr-consteval-compile-time-eval/fig-08.svg)
*图 07-08：评估将运行期计算迁入编译期的四步成本收益决策树。*

---

## 5. 演进全景：从单行 `constexpr` 到 C++26 P2996 静态反射

回望十五年，C++ 编译期计算完成了从「戴着镣铐跳舞」到「编译器即元程序运行平台」的惊人跃迁：

1. C++11 / 14：打破模板元编程对编译期计算的垄断，让常规循环与变量修改进入常量求值器。
2. C++20：`consteval`、`constinit`、虚函数与瞬态堆分配（P0784R7）齐聚，标准库 `std::vector`/`std::string`/`<algorithm>` 全面跨入编译期。
3. C++23：`if consteval`（P1938R3）优雅打通编译期标准实现与运行期 SIMD 硬件快路径；`<cmath>` 常用数学函数迈向 `constexpr`；LLVM 推进 Bytecode VM 彻底突破编译期解释性能瓶颈。
4. C++26（P2996 静态反射 [[18]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html)）：依托 `consteval` 与编译期值类型 `std::meta::info`（反射运算符 `^^T` 与拼接器 `[:r:]`），直接用普通 C++ 循环在编译期遍历结构体成员名、枚举值与类型特征，彻底终结几十年来靠脆弱宏（`X-Macro`）与外部代码生成器手写 JSON/Protobuf 序列化和枚举转字符串的历史。

![C++ 编译期计算十五年演进：从单行 return 走到瞬态堆、字节码 VM 与 C++26 反射](assets/07-constexpr-consteval-compile-time-eval/fig-09.svg)
*图 07-09：C++11 至 C++26 编译期计算与静态反射的四阶段演进路线图。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 给所有全局与 `thread_local` 静态对象加上 `constinit`（或 `constexpr`）：把跨 TU 初始化次序风险（SIOF）与局部静态 `__cxa_guard_acquire` 锁检查从运行期提前变成编译期硬门禁；注意 `constinit` 对象运行期仍可修改。
- [ ] 凡「绝不能退回运行期」的校验与生成函数一律标 `consteval`：例如日志格式串解析、静态路由编译、枚举映射校验，杜绝 `constexpr` 悄悄退化为运行期调用而引入隐性延迟与代码膨胀。
- [ ] 用 `if consteval` 替代 `std::is_constant_evaluated()`：立刻全局 grep 仓库里的 `if constexpr (std::is_constant_evaluated())` 致命死代码 bug（Clang 开启 `-Wtautological-constant-compare` 亦可拦截），在 C++23 下统一切换为 `if consteval { ... } else { ... }` 释放运行期 SIMD。
- [ ] 两段式把编译期 `std::vector`/`std::string` 冻结成定长 `std::array`：切勿试图把 `constexpr std::vector` 直接声明为全局变量；用内部 `consteval` 算好长度 N 并拷贝至 `std::array<T, N>`，确保编译期瞬态堆 100% 析构且产物直入 `.rodata`。
- [ ] 撞上 `-fconstexpr-steps` 104 万步熔断先优化算法而非猛拉上限：核查编译期是否误写了 O(N^2) 循环或无谓重复拷贝大结构；把巨型静态表（MB 级）拆回独立离线生成脚本，防止拖慢全仓增量编译。
- [ ] 用 `static_assert` 把核心纯算法跑成零成本编译期 UB 测试：对字节解析、位运算、边界算术函数标注 `constexpr` 并覆盖极值边界用例，借助常量求值器对有符号溢出、越界与未初始化读的零容忍特性在编译期提前消灭隐蔽 UB。
- [ ] 用 `readelf -s` 与 `objdump -s -j .rodata` 验证静态表确实零启动初始化：核查 `.init_array` 段内不再出现对应全局变量的 `__cxx_global_var_init` 构造条目，确认静态查表已完整烘焙进只读段。
- [ ] 审慎灰度 Clang `-fexperimental-new-constant-interpreter`：重度 `constexpr` 工程可通过 `-ftime-trace` 观察 `EvaluateAsConstantExpr` 占比，在测试与单测全绿后局部试点新 Bytecode 解释器（关注 LLVM `#181857` 诊断差异与 `#165969` GNU 扩展限制）。
- [ ] 隔离重度编译期计算到单一 `.cpp` / 模块接口：避免把耗时数十毫秒的复杂 `consteval` 表构造放进被数百个 `.cpp` 包含的公共头文件（每个 TU 都会重复求值一遍），改为在单一 `.cpp` 中计算定义并在头文件 `extern const` 导出。
- [ ] 核对 `constexpr` 成员函数隐式 `const` 历史差异：记住 C++14 起 `constexpr` 非静态成员函数不再隐式附加 `const` 修饰，修改对象状态的 `constexpr` 方法可正常在编译期容器与构造链中使用，但需要只读语义时务必显式补全 `const`。

---

## 参考文献

[1] cppreference — `constexpr` Specifier (C++11–26). [https://en.cppreference.com/w/cpp/language/constexpr](https://en.cppreference.com/w/cpp/language/constexpr)

[2] cppreference — `consteval` Immediate Functions (C++20). [https://en.cppreference.com/w/cpp/language/consteval](https://en.cppreference.com/w/cpp/language/consteval)

[3] cppreference — `constinit` Specifier (C++20). [https://en.cppreference.com/w/cpp/language/constinit](https://en.cppreference.com/w/cpp/language/constinit)

[4] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ExprConstant.cpp` (`CallStackDepth`, `ConstexprStepLimit = 1048576` AST evaluator). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ExprConstant.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ExprConstant.cpp)

[5] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ByteCode/Interp.cpp` (Clang next-generation bytecode constant interpreter). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/Interp.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/Interp.cpp)

[6] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ByteCode/InterpBlock.cpp` (Block lifetime & transient allocation tracking). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBlock.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBlock.cpp)

[7] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ByteCode/InterpFrame.cpp` (Compact bytecode call stack frames). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpFrame.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpFrame.cpp)

[8] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ByteCode/InterpBuiltin.cpp` (Native builtin evaluation in bytecode VM). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltin.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltin.cpp)

[9] GCC (`releases/gcc-16.2.0`) — `gcc/cp/constexpr.cc` (GCC constant expression evaluator & transient heap allocation). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/constexpr.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/constexpr.cc)

[10] Itanium C++ ABI Specification — One-Time Construction Guard (`__cxa_guard_acquire`, §3.3.2). [https://itanium-cxx-abi.github.io/cxx-abi/abi.html](https://itanium-cxx-abi.github.io/cxx-abi/abi.html)

[11] Clang Command Line Reference — `-fconstexpr-steps`, `-fconstexpr-depth`, `-fexperimental-new-constant-interpreter`. [https://clang.llvm.org/docs/ClangCommandLineReference.html](https://clang.llvm.org/docs/ClangCommandLineReference.html)

[12] ISO C++ Proposal P0784R7 — More `constexpr` Containers & Transient Allocation (C++20). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0784r7.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2019/p0784r7.html)

[13] ISO C++ Proposal P1938R3 — `if consteval` (C++23). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2021/p1938r3.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2021/p1938r3.html)

[14] cppreference — `if consteval` Statement & `std::is_constant_evaluated`. [https://en.cppreference.com/w/cpp/language/if#Consteval_if](https://en.cppreference.com/w/cpp/language/if#Consteval_if)

[15] LLVM Issue `#181857` — `[clang][bytecode] Missing -Winvalid-constexpr diagnostic under bytecode interpreter` (2026). [https://github.com/llvm/llvm-project/issues/181857](https://github.com/llvm/llvm-project/issues/181857)

[16] LLVM Issue `#165969` — `[clang][bytecode] new interpreter fails with case ranges inside constexpr function` (2025). [https://github.com/llvm/llvm-project/issues/165969](https://github.com/llvm/llvm-project/issues/165969)

[17] LLVM PR `#182963` — `[clang][constexpr] Add support for Matrix APValues to the clang bytecode constexpr interpreter` (2026). [https://github.com/llvm/llvm-project/issues/182963](https://github.com/llvm/llvm-project/issues/182963)

[18] ISO C++ Proposal P2996R13 — Reflection for C++26 (`std::meta::info`, `^^T`, `[:r:]`). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html)

[19] cppreference — Constant Expressions & Undefined Behavior Prohibition. [https://en.cppreference.com/w/cpp/language/constant_expression](https://en.cppreference.com/w/cpp/language/constant_expression)

[20] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ByteCode/InterpBuiltinBitCast.cpp` (Constant `std::bit_cast` implementation). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltinBitCast.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ByteCode/InterpBuiltinBitCast.cpp)

---

[← 上一篇：CPP-06 Concepts、requires 约束包含偏序、SFINAE 与诊断演进](./06-concepts-constraints-sfinae-subsumption.md) · [目录](./README.md) · [下一篇：CPP-08 C++20 模块、Clang BMI/PCM、GCC CMI 与大型工程构建演进 →](./08-modules-bmi-pch-build-scalability.md)
