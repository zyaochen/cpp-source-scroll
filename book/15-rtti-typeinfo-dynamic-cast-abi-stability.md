# CPP-15｜内存管理、异常机制与运行时库｜RTTI、`type_info`、`dynamic_cast` 源码与二进制 ABI 演进困境

> **一句话**：Itanium C++ ABI 将运行时类型信息（RTTI）藏在虚表 `vtable[-1]` 负偏移指向的 `_ZTI` 元数据图里——单继承且静态偏移已知时 `__dynamic_cast` 可走 ~4.5 ns 指针快路径，但一旦落入深层多继承或菱形虚继承，`libcxxabi/src/private_typeinfo.cpp:913` 必须对 `__vmi_class_type_info` 继承图做双向深度优先搜索，单次耗时飙至 ~38 ns（比 LLVM 风格枚举标签 `isa<T>` 慢 63.3 倍）；而比 RTTI 更沉重的是 C++ 标准库二十年二进制 ABI 冻结的长期代价，从 GCC 5 `_GLIBCXX_USE_CXX11_ABI` 双 ABI 阵痛、libc++ `std::__1` 隔离，到 `std::unordered_map` 与 `std::regex` 性能被历史布局永久锁死，共同迫使现代工程在「跨 `.so` 稳定边界用 C ABI」与「热路径换 `flat_map`/无 RTTI 判别」之间做出清醒切割。
>
> 🎯 **适用读者**：被跨 `.so` 插件里「明明是同一个类、`dynamic_cast` 却返回 `nullptr`」折磨过，或想彻底读懂 `vtable[-1]` `_ZTI`/`_ZTS` 布局、`__dynamic_cast` 源码、`-fno-rtti`、LLVM 风格 `isa<T>` 与 C++ ABI 冻结争议（P1863R1）底层真相的架构师与基础库作者。

## 导读

在 [CPP-01](./01-object-model-vtable-itanium-abi.md) 里我们拆解了虚表地址点之前的两个负偏移槽位：`vtable[-2]` 是 `offset_to_top`，而 `vtable[-1]` 正是本篇主角——指向 `std::type_info` 运行时类型对象的指针。绝大多数 C++ 教材只告诉你「多态类用 `dynamic_cast` 向下转型比 `static_cast` 安全、慢一点」，却很少展开回答四个决定大型工程生死的关键问题：

1. `dynamic_cast` 慢的根源究竟是虚表查表，还是继承 DAG 双向深度搜索？为什么 LLVM 自身全仓开启 `-fno-rtti` 并手写 `isa<T>`/`dyn_cast<T>`，单次向下转型能比深层多继承 `dynamic_cast` 快出 63.3 倍？
2. 为什么同一个多态类在主程序和 `.so` 动态插件之间传递，只要忘了标 `visibility("default")` 或少了 Key Function，`dynamic_cast` 就会莫名其妙返回 `nullptr`、`catch (const MyError&)` 也会当场漏接？
3. 为什么 `std::regex` 在三大标准库里公认极慢、`std::unordered_map` 性能输给 SwissTable 3–5 倍，委员会却在 2020 年布拉格会议上忍痛投票放弃打破 ABI？
4. 面对 ARM64 相对 32 位虚表与非唯一 RTTI（Non-Unique RTTI）以及 C++26 静态反射（P2996），现代 C++ 的类型识别与二进制兼容边界该怎么画？

本篇锚定 LLVM 23.1.8（`libcxxabi/src/private_typeinfo.cpp:177-276,913`）与 GCC 16.2.0（`libstdc++-v3/libsupc++/dyncast.cc:45`），按「机制 → 源码 → 演进」逐一揭晓答案。

---

## 1. Itanium RTTI 内存布局与 `dynamic_cast` 63 倍延迟悬崖

### 1.1 `vtable[-1]` → `_ZTI` → `_ZTS` 的三层只读图谱

在 Itanium C++ ABI [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html#rtti) 规范中，编译器为每一个需要 RTTI 的多态类发射一对只读静态符号（以及若干继承描述子表）：

- `_ZTS<mangled>`（Typeinfo Name String）：以 `\0` 结尾的修饰类型名常量字符串（如 `3Foo`）。
- `_ZTI<mangled>`（Typeinfo Object）：真正的 `std::type_info` 运行时对象，存放在 `.data.rel.ro` 段中；对象的虚表负偏移 `vtable[-1]`（即 `vptr - 8` 字节处）就存着指向它的指针。根据类的继承形态，`_ZTI` 实际是 `libcxxabi/src/private_typeinfo.h` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.h) 定义的三种底层子类之一：
  1. `__class_type_info`：无基类的根类（仅含虚表指针 + `_ZTS` 名称指针，16 B）。
  2. `__si_class_type_info`：单一公有非虚继承类（追加 1 个指向基类 `_ZTI` 的指针，24 B）。
  3. `__vmi_class_type_info`（Virtual / Multiple Inheritance）：凡涉及多继承、私有/保护继承或虚继承的类，内部携带标志位 `vmi_flags`（标注是否含菱形重复基类或公有基类）以及变长基类描述数组 `__base_class_type_info[]`（逐项记录每个直接基类的 `_ZTI*`、公有性标志与字节偏移/虚基表偏移）。

按 `calc/15.py` 实算：在一个包含 10,000 个多态类的大型 C++ 二进制里，每个类平均附带约 112 B 的 `_ZTI` 与 `_ZTS` 只读元数据（外加重定位表条目），合计占用约 1,093.8 KiB（~1.07 MiB）。这部分包体在服务端不算太大，但在移动端或超精简嵌入式固件中，叠加 `-fno-rtti` 后常能与 `-fno-exceptions` 联合省下可观体积与动态符号解析时间。

![Itanium ABI RTTI 运行时元数据结构：vtable 负偏移 → _ZTI → _ZTS 与继承描述表](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-02.svg)
*图 15-02：多态对象经 `vtable[-1]` 索引 `_ZTI`（三种 `__class_type_info` 子类）与 `_ZTS` 修饰名字符串的只读结构。*

### 1.2 1 亿次向下转型实测：0.6 ns、4.5 ns 与 38.0 ns 的三级阶梯

按 ISO C++ `dynamic_cast` 规范 [[20]](https://en.cppreference.com/w/cpp/language/dynamic_cast)，除了向下转型（Downcast）与菱形交叉转型（Crosscast），`dynamic_cast<void*>(ptr)` 还有一个鲜为人知的 O(1) 特例——无需任何继承图搜索，编译器直接通过 `vtable[-2]`（`offset_to_top`）一步返回完整最派生对象起始地址，常用于自定义内存调试器与序列化框架定位真实对象边界。但对于绝大多数运行时向下转型场景，开销差距极为悬殊。

【示意】按 `calc/15.py` 对比三种典型多态向下转型在 1 亿次热循环中的开销：

- LLVM 风格静态枚举标签 `isa<T>` / `dyn_cast<T>`（基类头部放一个 `uint16_t Kind`，零 RTTI）：1 次 L1 缓存读 + 整数比较，耗时 ~0.6 ns/次，1 亿次仅 60.0 ms。
- 单继承快路径 `dynamic_cast<Derived*>(base)`：走一次虚表加载与 ABI 函数调用，命中单继承指针相等快路径，耗时 ~4.5 ns/次，1 亿次约 450.0 ms（比枚举标签慢 7.5 倍）。
- 深层多继承 / 菱形虚继承 `dynamic_cast<Target*>(src)`：必须调用运行时库在 `__vmi_class_type_info` 继承图上递归搜索并验证唯一公有路径，单次耗时飙至 ~38.0 ns，1 亿次高达 3,800.0 ms（比枚举标签慢 63.3 倍）。

![1 亿次向下转型耗时对比：LLVM 风格枚举标签 isa<T>（0.6 ns）vs 深层多继承 dynamic_cast（38 ns）](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-01.svg)
*图 15-01：LLVM 风格枚举标签（60 ms）、单继承 `dynamic_cast`（450 ms）与深层多继承 `dynamic_cast`（3,800 ms，慢 63.3 倍）对照（来源：`calc/15.py`）。*

---

## 2. `__dynamic_cast` 源码精读与跨 `.so` 隐蔽陷阱

### 2.1 `private_typeinfo.cpp:913` 与 `dyncast.cc:45` 的双阶段搜索算法

翻开 LLVM `libcxxabi/src/private_typeinfo.cpp:913` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.cpp) 与 GCC `libstdc++-v3/libsupc++/dyncast.cc:45` [[3]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/dyncast.cc)，编译器把一条 `dynamic_cast<Dst*>(src)` 编译为四个参数的函数调用：

```cpp
extern "C" void* __dynamic_cast(
    const void* static_ptr,               // 源指针（已判非空）
    const __class_type_info* static_type, // 源指针静态类型 _ZTI
    const __class_type_info* dst_type,    // 目标类型 _ZTI
    ptrdiff_t src2dst_offset);            // 编译期静态提示偏移（-1未知/-2非公有基/-3多继承）
```

运行时库内部的精密决策步骤如下：

1. 一步跳回最派生对象起点：从 `static_ptr` 读出虚表指针 `vptr`，取出 `vtable[-2]`（`offset_to_top`）加到 `static_ptr` 上，立即得到完整最派生对象（Most Derived Object）的起始地址 `dynamic_ptr`；同时读出 `vtable[-1]` 得到该对象的真实动态类型 `dynamic_type`。
2. 零搜索快路径：如果 `dynamic_type == dst_type`（要转的恰好就是最派生类型，且 `src2dst_offset >= 0` 或公有可达），直接返回 `dynamic_ptr`；对于单继承向下转型，若 `src2dst_offset >= 0` 静态已知偏移，直接做一次指针校验即可快速返回，免去全图 DFS。
3. 通用双向 DAG 深度搜索（`search_above_dst` / `search_below_dst`，`private_typeinfo.cpp:177,256`）：在跨分支交叉转型（Crosscast，从菱形左分支转右分支）或虚继承场景下，算法以 `dynamic_type` 为根深度遍历所有 `__vmi_class_type_info` 基类边，既要定位匹配 `dst_type` 的子对象精确地址，又要确认该路径完全公有（`public_path`），还要继续搜寻是否存在第二个同类型 `dst_type` 子对象——若发现多个候选路径产生歧义，严格按 ISO C++ 规定返回 `nullptr`（引用转型则抛 `std::bad_cast`）。

![libcxxabi __dynamic_cast 完整源码执行路径：单继承快路径 vs 菱形 DAG 双向搜索](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-03.svg)
*图 15-03：`libcxxabi/src/private_typeinfo.cpp:177-276,913` 从 `vtable[-2/-1]` 获取最派生对象、命中快路径与退回 DAG 双向搜索的时序。*

### 2.2 为什么跨 `.so` 插件里同类型 `dynamic_cast` 会返回 `nullptr`

这是 C++ 服务端插件架构里最臭名昭著的线上奇案之一：主程序和 `dlopen("plugin.so", RTLD_LOCAL)` 加载的动态插件编译了同一份头文件里的 `class MyPlugin : public Base`，插件 `new MyPlugin()` 返回给主程序，主程序执行 `dynamic_cast<MyPlugin*>(ptr)` 居然返回 `nullptr`，或者插件 `throw MyError()` 在主程序的 `catch (const MyError&)` 里直接漏接崩溃。

根因就藏在 `std::type_info::operator==` 的比较方式与符号可见性里（参见 GCC Visibility Wiki [[8]](https://gcc.gnu.org/wiki/Visibility) 与 [CPP-01](./01-object-model-vtable-itanium-abi.md) Key Function）：

- 在经典 Linux ELF Itanium ABI 上，为了把 `type_info` 判等压成一条指针比较指令（`__type_name == rhs.__type_name`），运行时假定全进程内每个类只有一份全局唯一的 `_ZTI`/`_ZTS` 符号（由动态链接器合并弱符号）。
- 可一旦动态库编译时开启了 `-fvisibility=hidden` 而多态基类/异常类忘了标 `[[gnu::visibility("default")]]`，或者该类所有虚函数都写在头文件里（没有锚定在共享库 `.cpp` 里的 Key Function）叠加 `dlopen(..., RTLD_LOCAL)` 隔离符号空间，主程序和 `plugin.so` 就会各自持有一份地址完全不同的 `_ZTI_MyPlugin`。
- 当 `__dynamic_cast` 或 `__gxx_personality_v0` 比对两个 `_ZTI` 地址时发现不相等，立刻冷酷宣判「不是同一个类」。

Apple ARM64 ABI 等现代平台（见下节 LLVM `#251731`）专门引入了「非唯一 RTTI（Non-Unique RTTI）」方案：在 `_ZTS` 指针最高位打上标志位，跨库判等时在指针不等时退回到 `strcmp` 比对完整修饰名串，以多花几纳秒的代价换取更快的动态库启动和更稳健的跨模块隔离。但在通用 Linux ELF 上，凡是跨越 `.so` 边界的多态类与异常类，仍必须显式导出 `visibility("default")` 并提供锚定在共享库 `.cpp` 中的 Key Function（如非内联虚析构函数）。

![跨动态库（.so）的 RTTI 隐蔽陷阱：RTLD_LOCAL 与 -fvisibility=hidden 致 dynamic_cast 返回 nullptr](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-04.svg)
*图 15-04：隐藏可见性或 `RTLD_LOCAL` 导致主程序与插件各持独立 `_ZTI`、令地址相等快路径误判失败的时序。*

---

## 3. C++ 二进制 ABI 冻结困境与无 RTTI 替代三剑客

### 3.1 为什么标准库连换掉慢 5 倍的 `std::unordered_map` 都做不到

很多从 Rust/Go 转来 C++ 的开发者百思不得其解：既然 SwissTable（`absl::flat_hash_map`）比拉链式 `std::unordered_map` 快 3–5 倍、RE2/Hyperscan 比 `std::regex` 快一个数量级、且 `std::unique_ptr` 只要加上 `[[clang::trivial_abi]]` 就能进寄存器传递（见 [CPP-02](./02-value-categories-move-copy-elision-rvo.md)），标准库为什么不直接原地升级实现？

答案只有三个残酷的字母：**ABI（Application Binary Interface）**。由于 C++ 长期缺乏像 Rust Cargo 那样「全依赖从源码统编」的单一包生态，整个 Linux 发行版、商业 SDK 与闭源驱动库都强依赖「用 GCC 11 编好的 `.so` 必须能无缝链接到 GCC 16 编好的主程序」。只要一个标准库类的内存字节布局（成员顺序、尺寸、虚表槽位或修饰名）发生哪怕 1 字节变化，新旧 `.o`/`.so` 混链就会立刻发生内存错位崩溃。

2015 年 GCC 5 为满足 C++11 禁止 COW `std::string` 与 O(1) `std::list::size()` 要求，被迫通过 `inline namespace __cxx11` 推行双 ABI（`_GLIBCXX_USE_CXX11_ABI=0/1` [[6]](https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html)），引发了整个 Linux/Python 扩展生态长达数年的混链难题。汲取这次惨痛教训后，ISO C++ 委员会在 2020 年布拉格会议（围绕 Titus Winters 的 P1863R1《ABI - Now or Never》[[5]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2020/p1863r1.pdf)）上以压倒性票数决定优先守护 ABI 稳定——而代价就是 `std::regex` 与 `std::unordered_map` 的历史性能短板被永久锁死在旧名字下。现代工程与标准委员会共同摸索出了三条务实破局路：

1. 命名空间版本隔离：LLVM libc++ 将全部符号封装在 `inline namespace std::__1` 下（`ABI v1` [[7]](https://libcxx.llvm.org/ABIChangelog.html)），源码全量自建的大型仓可选用 `_LIBCPP_ABI_UNSTABLE`（`v2`）解锁寄存器传 `unique_ptr` 等优化，但不破坏公共发行版默认稳定线。
2. 新名字旁路演进：不动老 `std::map` / `std::unordered_map`，而是推出全新名字的现代容器（C++23 `std::flat_map`、基于 SSE2/NEON 控制字节探测的 Abseil SwissTable `absl::flat_hash_map` [[18]](https://abseil.io/about/design/swisstables)、Boost `boost::unordered_flat_map`），以及用基于线性时间确定性有限自动机的 Google RE2 [[19]](https://github.com/google/re2) 与编译期正则库 CTRE 取代历史包袱沉重、容易因严重回溯（Catastrophic Backtracking）爆栈的 `std::regex`。
3. 跨二进制边界收口为稳定 C ABI：凡是需要跨团队、跨编译器版本或长期分发 `.so` 插件的接口，核心内部尽情享受最新 C++23/26 特性，对外边界则只暴露纯 `extern "C"` 不透明句柄 + 结构体版本号字段。这种「C 边界 + 现代 C++ 内核」的架构模式，也是 SQLite、LLVM C API、ONNX Runtime 与众多主流基础软件能够横跨十余年编译器升级而永不断链的根本秘诀。

此外，针对内部可全量源码统编的大型 Monorepo（单一代码仓），业界还流行「Live at Head」策略：全仓锁死单一 Clang/LLVM 与 libc++ 版本并随主干持续滚动升级，因此不再受制于跨发行版二进制 ABI 冻结，可以直接开启 `_LIBCPP_ABI_UNSTABLE`（ABI v2）与 `[[clang::trivial_abi]]`，同时把 `std::unique_ptr` 放进寄存器传递、精简 `std::string` 与 `std::shared_ptr` 布局，把标准库自身的性能潜力释放到极致。两种路线并无优劣之分，关键在于团队必须诚实识别自己的交付物究竟是「全量可控源码的内部服务」，还是「必须兼容任意下游编译器的二进制 SDK」。

理解二进制 ABI 冻结还有一个极其实用的工程副产品：在设计自家基础库公共头文件时，任何放进 `class` 体内的私有成员变量、`inline` 函数体或模板参数列表，实质上都在你发布第一个 `.so` 版本的那一刻被永久焊进了下游二进制里。如果某个核心基础类将来必然要增删私有字段、替换内部缓存结构或切换第三方依赖，经典的 Pimpl（Pointer to Implementation，把所有私有字段藏在堆上独立 `struct Impl` 并只对外暴露一根 `std::unique_ptr<Impl>` 指针）或纯虚接口工厂模式，虽然每次构造多一次小堆分配，却能换来长达十年的零破坏二进制向后兼容——这正是 Qt、LLVM 与大型数据库客户端库跨越数代编译器仍能保持平滑升级的底层工程智慧。对于对堆分配极度敏感的嵌入式或底层库，还可以演进为「Fast Pimpl（在栈上预留定长 `alignas(MaxAlign) std::byte storage_[N]` 缓冲区并通过 placement new 原地构造 `Impl`）」，在保持类头尺寸固定、零外部头文件依赖的同时省去堆分配开销，但需在 `.cpp` 内部写 `static_assert(sizeof(Impl) <= N && alignof(Impl) <= MaxAlign)` 严格看守缓冲区边界。

另一条常被忽视的 ABI 治理红线是标准库混链：哪怕你的业务代码只用到了一个看似人畜无害的 `std::string` 或 `std::vector`，只要主程序使用 GCC `libstdc++` 编译而某个第三方 `.a`/`.so` 使用 LLVM `libc++`（或旧版 `_GLIBCXX_USE_CXX11_ABI=0`）编译，两者在传递这些类型时就会因为 `std::__1::basic_string` 与 `std::__cxx11::basic_string` 符号名与字节布局截然不同而立刻在链接期失败或运行期踩踏堆内存。在多团队协同研发中，把编译器主版本、标准库实现与 ABI 宏写入顶层构建工具链锁文件，并配合 `abidiff` 在每次发版前对核心动态库做自动化的二进制导出符号与类布局比对，是杜绝此类隐蔽 ABI 破坏灾难的唯一可靠隔离屏障。

![二进制 ABI 冻结的沉重代价：std::regex、std::unordered_map 与 libstdc++/libc++ 应对路线](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-05.svg)
*图 15-05：libstdc++ 双 ABI、libc++ `std::__1`、`std::unordered_map` 与 `std::regex` 的 ABI 锁死代价与绕过方案对照。*

### 3.2 无 RTTI 高性能类型识别三剑客

当项目追求极致延迟（告别 38 ns 深搜）或需要全局开启 `-fno-rtti` 时，现代 C++ 早已沉淀出三套远胜 `dynamic_cast` 的工业级模式：

1. LLVM 风格 `isa<T>` / `dyn_cast<T>` [[9]](https://llvm.org/docs/HowToSetUpLLVMStyleRTTI.html)：在封闭类层次的基类里存一个 2 B `enum Kind` 字段，每个派生类提供一个静态 `static bool classof(const Base* b)` 判断 `b->getKind()` 是否落在自身或子类的连续枚举区间内。它不仅快出 63 倍（~0.6 ns）、100% 兼容 `-fno-rtti`，还支持一条范围比较 `k >= FirstExpr && k <= LastExpr` 瞬间判断中间抽象基类。
2. C++17 `std::variant<A, B, C>` + `std::visit` [[10]](https://en.cppreference.com/w/cpp/utility/variant)：面对类型集合固定且尺寸相近的状态机、协议消息体或词法 Token，直接用栈上标签联合体消除虚表指针与堆分配，且编译器会在新增类型漏写分支时当场报编译错误。
3. 开放虚方法派发：面对允许第三方动态扩展的开放插件体系，直接把行为定义为基类纯虚函数（单次 `vtable` 跳转仅 ~1.5 ns），从设计源头消灭外部调用方对具体派生类型的窥探。

![无 RTTI 高性能运行时类型识别三剑客：LLVM isa<T>、std::variant 与虚方法派发](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-06.svg)
*图 15-06：LLVM `isa<T>`、`std::variant` 与开放虚方法派发在机制、性能与适用边界上的三维对照。*

---

## 4. 【公开记录】RTTI、`type_info` 与 ABI 的三起真实上游记录复盘

【公开记录】RTTI 与 ABI 虽已历经近三十年打磨，但在 C++20/26 新特性叠加与 ARM64 新 ABI 演进下仍不断涌现值得警惕的上游真实记录：

1. `std::type_info::operator==` 在 UBSan 与 C++20 下触发无限递归（`llvm/llvm-project#48273`，2021-01-28 [[11]](https://github.com/llvm/llvm-project/issues/48273)）：在向 C++20 迁移并开启 UBSan 期间，C++20 新增的相等运算符自动重写规则与旧版 `type_info::operator==` 实现产生循环调用，导致简单的类型判等直接引发调用栈溢出。
2. 常量求值期尝试销毁 `std::type_info` 触发 Clang 前端崩溃（`llvm/llvm-project#237168`，2026-10-30 [[12]](https://github.com/llvm/llvm-project/issues/237168)）：随着 C++20/23 放开越来越多运行时元信息进入 `constexpr` 上下文，当异常代码在常量求值期试图显式调用静态单例 `type_info` 的析构时，Clang 常量求值器因未拦截该非法销毁而直接崩溃。
3. ARM64 相对 32 位虚表叠加非唯一 RTTI 支持演进（`llvm/llvm-project#251731`，2026-12-11 [[13]](https://github.com/llvm/llvm-project/issues/251731)）：在 ClangIR（CIR）适配 Apple ARM64 ABI 时，上游提交专项 PR（评审中）以补齐 `non-unique-rtti` 与 32 位相对虚表支持——也提醒所有跨平台 C++ 工程师，切忌在业务代码里直接拿 `&typeid(T)` 指针地址当全局唯一整型 Key 跨 `.so` 哈希，务必使用 `std::type_index` [[15]](https://en.cppreference.com/w/cpp/types/type_index) 或标准 `==` 运算符。

![RTTI、`type_info` 与 ABI 跨平台演进的三起真实上游记录复盘](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-07.svg)
*图 15-07：LLVM `#48273`、`#237168` 与 `#251731` 三起 RTTI 与 ABI 上游真实记录对照。*

面对项目里的 RTTI 开关取舍与跨库 ABI 治理，沿着四步决策树可快速拍板：热循环多继承转型一律改 `isa<T>` / `variant`；跨 `.so` 插件明确导出可见性与 Key Function（或直接切 C ABI）；极端包体与安全隐藏符号场景全仓 `-fno-rtti`；通用服务则统一全仓 ABI 宏严禁混链。

![RTTI 开关与 C++ 跨库 ABI 治理决策树](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-08.svg)
*图 15-08：基于转型热点、跨 `.so` 边界与包体约束的 RTTI 与 ABI 治理四步决策树。*

---

## 5. 演进全景：从 1998 ABI 定型到 C++26 静态反射（P2996）

纵观近三十年，C++ 对类型自省与二进制演进的思考正迎来一次历史性跃迁：

1. 1998–2011（Itanium ABI 确立与标准库定型）：统一了虚表、`_ZTI` 与 `__dynamic_cast`，却无意把早期 `string` COW、`regex` 与 `unordered_map` 布局永久锁死。
2. 2015（GCC 5 双 ABI 阵痛）：`inline namespace __cxx11` 完成 C++11 合规大迁徙，却让社区深刻见识了破坏 ABI 的生态核爆级成本。
3. 2020（布拉格 ABI 投票 P1863R1）：明确优先守护存量 ABI 稳定，推动性能革命通过全新类型名（`std::flat_map`、第三方 SwissTable/RE2）旁路演进。
4. 2024–2026（非唯一 RTTI 与 C++26 P2996 静态反射 [[14]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html)）：C++26 正式接纳编译期静态反射（`^^T`、`std::meta::info`），把序列化、枚举转字符串、RPC 绑定与依赖注入等原本被迫依赖运行期 RTTI 或手写宏的场景，全部前移至零运行期开销的编译期完成。

![C++ RTTI 与 ABI 治理演进：从 1998 静态锁死到内联命名空间与 C++26 编译期反射](assets/15-rtti-typeinfo-dynamic-cast-abi-stability/fig-09.svg)
*图 15-09：1998 至 2026 年 C++ RTTI 与二进制 ABI 演进的四代关键里程碑。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 排查跨 `.so` 动态库 `dynamic_cast` 返回 `nullptr` 或 `catch` 漏接时，第一时间用 `nm -CD libfoo.so | grep _ZTI` 检查主程序与各 `.so` 是否重复存在局部符号（小写 `t`/`d` 或 hidden `_ZTI`）：为跨边界多态基类与异常类加上 `[[gnu::visibility("default")]]` 并把虚析构函数（Key Function）定义放进唯一共享库 `.cpp` 中。
- [ ] 热循环内禁用深层多继承或虚继承 `dynamic_cast`：封闭类型体系改用 LLVM 风格 `Kind` 枚举 + `classof()`（单次 0.6 ns，快 63 倍）或 `std::variant` + `std::visit`；开放扩展体系改用基类虚函数派发。
- [ ] 绝不在生产高性能路径使用标准库 `std::regex` 或对内存敏感的热点表使用 `std::unordered_map`：文本匹配替换为 RE2 / Hyperscan / CTRE，热哈希表替换为 `absl::flat_hash_map` / `boost::unordered_flat_map`（有序只读查表换 C++23 `std::flat_map`），绕开历史 ABI 锁死包袱。
- [ ] 全仓与全部第三方预编译静态库严格锁死同一套标准库 ABI 宏（Linux 下全量 `-D_GLIBCXX_USE_CXX11_ABI=1`，不混链 `libstdc++` 与 `libc++` 对象文件）：在 CMake/Bazel 构建入口加编译期校验，杜绝难以捉摸的跨 ABI 内存踩踏。
- [ ] 切勿把 `&typeid(T)` 裸指针地址当成跨共享库或跨进程的唯一类型标识存入哈希表：必须改用 `std::type_index`（内部走 `type_info::operator==` 与 `hash_code()`）以兼容 ARM64 Non-Unique RTTI（防 `#251731` 类差异）。
- [ ] 对外长期分发二进制 SDK / 插件接口时，采用「内部现代 C++23 + 边界稳定 `extern "C"` 不透明句柄（Opaque Handle）+ 显式结构体 `size`/`version` 字段」架构：彻底免疫下游升级编译器或切换 libc++/libstdc++ 导致的 ABI 断裂。
- [ ] 面向移动端、游戏引擎、编译器或高安全反逆向目标时，成对评估 `-fno-rtti`：用 `bloaty` 对比 `_ZTI`/`_ZTS` 体积降幅（每万类约 1.07 MiB）并顺带消除暴露内部类名的修饰字符串泄漏。
- [ ] 使用 `abi::__cxa_demangle`（`<cxxabi.h>` [[16]](https://gcc.gnu.org/onlinedocs/libstdc++/manual/ext_demangling.html)）还原线上崩溃栈或 `typeid(x).name()` 修饰名时，切记用 `std::unique_ptr<char, decltype(&std::free)>` 接管其内部 `malloc` 返回的缓冲区，避免日志打印路径发生内存泄漏。
- [ ] 引入第三方 ABI 变更检查工具 `libabigail`（`abidiff` [[17]](https://sourceware.org/libabigail/)）进共享库 CI 门禁：每次改公共头文件自动比对 `.so` DWARF 布局与导出符号变化，防止无意增删虚函数或重排字段悄悄破坏下游二进制兼容性。
- [ ] 在 Clang + ThinLTO 环境下对全程序封闭层次开启 `-fwhole-program-vtables` 与 `-fvisibility=hidden`：让编译器自动去虚化唯一派生类调用，享受虚函数可读性的同时逼近静态分派速度。

---

## 参考文献

[1] Itanium C++ ABI — Section 2.9 Run-Time Type Information (RTTI) & `__dynamic_cast`. [https://itanium-cxx-abi.github.io/cxx-abi/abi.html#rtti](https://itanium-cxx-abi.github.io/cxx-abi/abi.html#rtti)

[2] LLVM Project (`llvmorg-23.1.8`) — `libcxxabi/src/private_typeinfo.cpp` (`__dynamic_cast`, `search_above_dst` & `search_below_dst`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.cpp)

[3] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/libsupc++/dyncast.cc` (libsupc++ `__dynamic_cast` implementation). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/dyncast.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc%2B%2B-v3/libsupc%2B%2B/dyncast.cc)

[4] LLVM Project (`llvmorg-23.1.8`) — `libcxxabi/src/private_typeinfo.h` (`__class_type_info`, `__si_class_type_info` & `__vmi_class_type_info`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxxabi/src/private_typeinfo.h)

[5] Titus Winters (ISO C++ Paper P1863R1) — ABI - Now or Never (Prague 2020 WG21 Debate). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2020/p1863r1.pdf](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2020/p1863r1.pdf)

[6] GNU libstdc++ Manual — Dual ABI (`_GLIBCXX_USE_CXX11_ABI` & `inline namespace __cxx11`). [https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html](https://gcc.gnu.org/onlinedocs/libstdc++/manual/using_dual_abi.html)

[7] LLVM libc++ Documentation — ABI Changelog (`std::__1` ABI v1 vs `_LIBCPP_ABI_UNSTABLE` v2). [https://libcxx.llvm.org/ABIChangelog.html](https://libcxx.llvm.org/ABIChangelog.html)

[8] GCC Wiki — Symbol Visibility, `RTLD_LOCAL` & Cross-DSO RTTI/Exceptions. [https://gcc.gnu.org/wiki/Visibility](https://gcc.gnu.org/wiki/Visibility)

[9] LLVM Programmer's Manual — How to Set Up LLVM-Style RTTI (`isa<T>`, `cast<T>`, `dyn_cast<T>`). [https://llvm.org/docs/HowToSetUpLLVMStyleRTTI.html](https://llvm.org/docs/HowToSetUpLLVMStyleRTTI.html)

[10] cppreference — `std::variant` & `std::visit` (C++17 Type-Safe Discriminated Union). [https://en.cppreference.com/w/cpp/utility/variant](https://en.cppreference.com/w/cpp/utility/variant)

[11] LLVM Issue `#48273` — `Infinite recursion in type_info::operator== under UBSan` (2021). [https://github.com/llvm/llvm-project/issues/48273](https://github.com/llvm/llvm-project/issues/48273)

[12] LLVM Issue `#237168` — `[Clang] Crash when attempting to destroy a type_info object in constant evaluation` (2026). [https://github.com/llvm/llvm-project/issues/237168](https://github.com/llvm/llvm-project/issues/237168)

[13] LLVM PR `#251731` — `[CIR] Add CIRGenAppleARM64CXXABI and non-unique-rtti + 32 bit vtable` (2026, open). [https://github.com/llvm/llvm-project/issues/251731](https://github.com/llvm/llvm-project/issues/251731)

[14] ISO C++26 Paper P2996R13 — Reflection for C++26. [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2025/p2996r13.html)

[15] cppreference — `std::type_index` & `std::type_info`. [https://en.cppreference.com/w/cpp/types/type_index](https://en.cppreference.com/w/cpp/types/type_index)

[16] GNU libstdc++ Manual — Demangling (`abi::__cxa_demangle`). [https://gcc.gnu.org/onlinedocs/libstdc++/manual/ext_demangling.html](https://gcc.gnu.org/onlinedocs/libstdc++/manual/ext_demangling.html)

[17] Red Hat / Sourceware — `libabigail` (`abidiff` ABI Compatibility Checker). [https://sourceware.org/libabigail/](https://sourceware.org/libabigail/)

[18] Abseil C++ — SwissTable (`absl::flat_hash_map`) Design Notes. [https://abseil.io/about/design/swisstables](https://abseil.io/about/design/swisstables)

[19] Google RE2 — Regular Expression Engine vs `std::regex` Backtracking. [https://github.com/google/re2](https://github.com/google/re2)

[20] cppreference — `dynamic_cast` Conversion Rules & Ambiguity Semantics. [https://en.cppreference.com/w/cpp/language/dynamic_cast](https://en.cppreference.com/w/cpp/language/dynamic_cast)

---

[← 上一篇：CPP-14 零开销异常、Itanium 两阶段展开、DWARF `.eh_frame` 与 `std::expected`](./14-exceptions-zero-cost-unwind-dwarf.md) · [目录](./README.md) · [下一篇：CPP-16 C++ 内存模型、原子操作、`memory_order` 与无锁并发 →](./16-memory-model-atomics-happens-before.md)
