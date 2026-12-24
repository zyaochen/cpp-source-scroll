# CPP-08｜模板、元编程、概念与编译期计算｜Clang BMI/PCM、GCC CMI、依赖扫描与大型工程构建演进

> **一句话**：传统 `#include` 文本包含迫使 1,000 个编译单元把 18 万行标准库头文件反复词法分析与语法解析 1.8 亿行，且宏污染跨越一切边界；C++20 Named Modules 叠加 C++23 `import std;`、P1689 动态依赖扫描与 Clang Reduced BMI（`ASTWriter.cpp` 裁剪非内联实现体，体积直降 4 倍且改实现零级联重编）终于把前端构建复杂度从 O(TU × Headers) 压成 O(TU + Modules)，但跨编译器 BMI 格式不互通、全局模块片段符号归属陷阱以及 `-gmodules` 调试断裂（LLVM `#243801`）与 Reduced BMI 边界缺陷（`#231589`）决定了大仓迁移必须走渐进式架构路线。
>
> 🎯 **适用读者**：深受大型 C++ 仓库编译慢、头文件宏污染、改一行底层 `.h` 触发数百个 `.cpp` 级联重编之苦，想彻底搞懂 Clang BMI/PCM、Reduced BMI、GCC CMI、P1689 依赖扫描流水线以及如何稳妥落地 `import std;` 与命名模块的架构师与构建工程师。

## 导读

如果你在一份包含 1,000 个 `.cpp` 文件的现代 C++ 项目里跑一次全量编译，哪怕每个源文件只有 150 行有效业务代码，只要顶部 `#include` 了 `<vector>`、`<string>`、`<unordered_map>`、`<algorithm>`、`<ranges>` 与 `<format>`，预处理器就会在每一个 `.cpp` 里展开约 180,000 行头文件代码。1,000 个编译单元累加下来，编译器前端光是在标准库文本上就重复做了 1.8 亿行词法切分、宏展开与 AST 构建——更别提项目中层层嵌套的业务头文件与外部依赖。

这套源自 1972 年 C 语言的文本复制粘贴模型，是 C++ 大型工程编译速度长期垫底的头号原罪。C++20 引入的 Named Modules（命名模块）以及 C++23 补齐的 `import std;`（P2465R3），则是 C++ 诞生四十余年来对编译模型动过最深的一场外科手术。

本篇锚定 Clang/LLVM 23.1.8（`clang/lib/Serialization/ASTWriter.cpp`、`ASTReader.cpp`、`clang-scan-deps`）与 GCC 16.2.0（`gcc/cp/module.cc`），按「机制 → 源码 → 演进」三步剖开四个核心主题：

1. `#include` O(N×M) 文本税 vs 模块四段物理切分：剖析全局模块片段（GMF）、导出面、`module :private;` 与强符号所有权修饰（Itanium `_ZW` 前缀），量化 1,000 个 TU 从 1.8 亿行压回单次 18 万行的 1,000 倍前端解析削减。
2. Full BMI vs Clang Reduced BMI 与 GCC CMI 源码解剖：直击 `ASTWriter.cpp:3236, 4644` 的 `GeneratingReducedBMI` 裁剪机制如何把 `.pcm` 从 8.4 MiB 压到 2.1 MiB 并把 300 个下游重编清零，对比 GCC `module.cc` 的 Module Mapper 架构。
3. P1689R5 两阶段动态依赖扫描流水线：拆解为何构建系统（CMake 3.28+ / Ninja dyndep）必须先跑 `clang-scan-deps` 才能画出编译 DAG，以及 PCH、Header Units、Named Modules 与 Unity Build 四维对照。
4. 2026 年底 Clang 23.x 真实上游模块缺陷复盘（LLVM `#231589`、`#243801`、`#245098` / `#254032`）与存量大型仓库渐进式迁移路线图。

---

## 1. 告别 1.8 亿行重复解析：C++20 模块四段解剖与符号所有权

### 1.1 O(TU × Headers) 到 O(TU + Modules) 的复杂度跃迁

预处理器 `#include` 的本质是「无脑文本拼接」：头文件没有任何封装性，前一个 `#include` 里的 `#define min(a,b)` 会直接把后一个头文件里的 `std::min` 毁掉，不同的包含顺序甚至可能改变重载决议结果；更致命的是，编译器无法跨编译单元复用头文件的语法解析结果，N 个 `.cpp` 包含 M 个头文件必须实打实做 N × M 次解析。

C++20 Named Modules [[1]](https://en.cppreference.com/w/cpp/language/modules) 把接口编译变成独立的编译产物——二进制模块接口（Binary Module Interface, BMI；Clang 称 `.pcm`，GCC 称 `.gcm`，MSVC 称 `.ifc`）。当上游模块编译一次生成 BMI 后，下游无论有 100 个还是 1,000 个消费者 TU 写下 `import std;`（C++23 P2465R3 [[10]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2465r3.pdf)），编译器只需按需懒反序列化（Lazy Deserialization）用到的少量二进制 AST 记录，既不重跑预处理器，也彻底隔绝宏泄漏。

【示意】按 `calc/08.py` 复算 1,000 个编译单元引入约 180,000 行预处理标准库头文件的构建规模：

- 传统 `#include`：前端累计词法/语法解析 180,000,000 行文本（1.8 亿行）。
- C++23 `import std;`：`std.pcm` 仅在整次构建中编译解析 1 次（18 万行），下游 1,000 个 TU 全部 O(1) 按需加载二进制符号表，前端重复解析量直降 1,000 倍。

![传统 #include 迫使 1,000 个 TU 重复解析 1.8 亿行头文件，import std 压回单次](assets/08-modules-bmi-pch-build-scalability/fig-01.svg)
*图 08-01：1,000 个 TU 引入标准库在传统 `#include`（O(N×M) 1.8 亿行）与 C++23 `import std;`（O(N+M) 单次解析）下的前端工作量对比。*

### 1.2 单个模块接口单元的四段物理边界

一个完整的 C++20 模块接口文件（通常后缀 `.cppm` / `.ixx`）在语法上被清晰划分为四个物理区段：

```cpp
module;                         // 1. 全局模块片段 (Global Module Fragment, GMF)
#include <cstdint>              //    只能放预处理指令与遗留 #include，符号仍归全局模块

export module net.codec;        // 2. 模块导出面 (Module Purview)
import std;                     //    仅引入导出声明，绝不导入宏

export struct Packet { uint32_t id; };
export int encode(const Packet& p);

int internal_helper(int x);     // 3. 未导出模块内部声明（对外不可见，不污染下游名称查找）

module :private;                // 4. 私有模块片段 (Private Module Fragment)
int encode(const Packet& p) { return internal_helper(p.id); }
```

理解这四段边界是写出无坑模块代码的钥匙：

1. 全局模块片段（`module;`）：专门用来过渡性地 `#include` 传统 C 头文件或带宏的第三方老库，编译器保证这些头里声明的实体依然归属「全局模块（Global Module）」，保持原有的 C/Itanium 修饰名。
2. `export` 导出面：只有显式标了 `export` 的类、函数、命名空间或 `export import` 的子分区才对外部 `import` 可见（注意：外部代码虽然看不见未导出类型的名字，但若某个导出函数返回了未导出类型，外部依然可以通过 `auto` 持有并调用其成员——即「不可见但可达，Reachable」语义）。
3. 模块内未导出声明与模块实现单元（`module net.codec;` 无 `export`）：对外部名称查找完全隐藏，告别为了藏细节而发明的 `namespace detail`。
4. 私有模块片段（`module :private;`）：允许单文件模块把纯实现体隔离在文件尾部，修改该段内容理论上不影响模块对外接口哈希。

![C++20 模块接口单元四段解剖：全局模块片段、导出面、实现与私有片段](assets/08-modules-bmi-pch-build-scalability/fig-02.svg)
*图 08-02：单个 `.cppm` 模块接口单元从全局模块片段（GMF）、导出接口、内部声明到私有片段的四层可见性边界。*

### 1.3 模块所有权（Module Ownership）与强符号修饰革命

C++20 模块对底层链接模型带来了一场静默却深远的革命：强模块所有权（Strong Module Ownership）。在传统头文件时代，所有类与函数声明都飘浮在全局符号空间里，跨库同名就会撞车或触发隐蔽的 ODR 违背。进入模块后，任何在模块范围（Module Purview）内声明的非 `extern "C"` 实体，在 Itanium C++ ABI [[7]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 下都会被附加上专属模块前缀修饰名 `_ZW<模块名长度><模块名>...`（例如模块 `foo` 里的内部函数 `bar()` 会修饰为 `_ZW3foo3barv`）。

这意味着两个不同的模块里各自定义一个同名的内部类 `struct Config` 或函数 `helper()`，链接进同一个可执行文件时完全不会符号冲突。同时也埋下一条必须严守的红线：绝不能把第三方 `#include` 写在 `export module foo;` 之后——否则那些第三方符号全会被强行套上 `_ZW3foo...` 前缀，去链接真正的第三方 `.so`/`.a` 时立刻报大面积 `undefined reference`。所有遗留 `#include` 必须严丝合缝地放进 `module;` 全局模块片段中。

![模块所有权（Module Ownership）与强符号修饰名防冲突拓扑](assets/08-modules-bmi-pch-build-scalability/fig-06.svg)
*图 08-06：主模块接口、模块分区、模块实现单元共享 `_ZW` 模块强符号域与全局模块片段（GMF）的隔离拓扑。*

---

## 2. Full BMI vs Clang Reduced BMI 与 GCC CMI 源码解剖

### 2.1 为什么早期模块「改一行实现就重编 300 个文件」

早期试用 C++20 模块的团队普遍踩过一个令人沮丧的坑：我明明只是改了 `.cppm` 里一个非内联函数的内部 `if` 逻辑，一行对外接口签名都没动，为什么下游 300 个 `import` 它的 `.cpp` 文件全都重新编译了？

答案藏在 Clang 序列化器 `clang/lib/Serialization/ASTWriter.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTWriter.cpp) 里：传统的 `--precompile` 模式产出的是 Full BMI（完整二进制模块接口）——它把整个 `.cppm` 文件的完整 AST（包含所有非内联函数体、内部静态辅助函数、局部注释位置与私有片段细节）原封不动序列化进 `.pcm` 文件。只要你在函数体里多敲了一个空格或改了一行实现，整个 `.pcm` 文件的字节哈希立刻改变，CMake/Ninja 看到依赖文件变更，当场触发下游 300 个 TU 全量级联重编。

### 2.2 Clang Reduced BMI（`ASTWriter.cpp:3236, 4644`）源码裁剪术

为了切断这场级联重编难题，LLVM 团队在 Clang 18–23 中实现了 Reduced BMI（精简模块接口，通过 `-fmodule-output` 单步同时产出 `.pcm` 与 `.o` 或两阶段生成 [[6]](https://clang.llvm.org/docs/StandardCPlusPlusModules.html)）。翻开 LLVM 23.1.8 `clang/lib/Serialization/ASTWriter.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTWriter.cpp) 行 3236、3459–3473、4644–4738，可以看到 `GeneratingReducedBMI` 标志如何大刀阔斧做 AST 剪枝：

```cpp
// clang/lib/Serialization/ASTWriter.cpp:3459, 4738 (LLVM 23.1.8, 节选)
if (GeneratingReducedBMI && DC->isFunctionOrMethod())
  ... // 跳过非内联/非 constexpr/非模板函数体内部的无关局部声明
if (GeneratingReducedBMI && isLookupResultNotInteresting(*this, Result))
  ... // 从名称查找哈希表里剔除下游不可能触达的纯内部实体
```

经过这轮剪枝，Reduced BMI 只保留下游编译真正需要的最小信息集：导出声明、内联函数体、`constexpr` 函数体、模板定义以及被导出签名间接引用的可达类型，所有非内联实现体与内部细节全部剥离。反序列化端 `clang/lib/Serialization/ASTReader.cpp` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTReader.cpp) 则按需按哈希槽懒加载，连未触及的声明字节都不会读入内存。

【示意】按 `calc/08.py` 量化一个典型库模块接口及 300 个下游消费者 TU：

- Full BMI：单个 `.pcm` 体积约 8.4 MiB；改动非内联函数体导致 `.pcm` 哈希变化，触发 300 个下游 TU 级联重编。
- Clang Reduced BMI：`.pcm` 体积骤降至约 2.1 MiB（缩小 4.0 倍）；改动私有/非内联实现体后，重新生成的 Reduced BMI 字节内容与之前 100% 一致，构建系统比对内容哈希（或 Ninja `restat = 1`）后判定接口未变，下游重编数直接归零（0 个 TU）。

对照 GCC 16.2.0 的 `gcc/cp/module.cc` [[4]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/module.cc)：GCC 同样把编译接口序列化为紧凑的 CMI（Compiled Module Interface，后缀 `.gcm`），并独创了一套 Module Mapper 协议（支持进程内、管道或 TCP/Unix Socket 通信 [[5]](https://gcc.gnu.org/onlinedocs/gcc/C_002b_002b-Modules.html)），让 `g++` 在编译期实时向构建服务器询问模块名到 `.gcm` 路径的映射。但切记：Clang `.pcm`、GCC `.gcm` 与 MSVC `.ifc` 属于各家编译器内部 AST 内存快照，彼此完全不兼容，甚至同一编译器跨大版本也不兼容——它们绝不能像 `.so` 或 `.h` 那样直接打包分发，开源库对外交付仍需分发源码接口文件（`.cppm`）交由消费者本地编译。

![Clang 完整 BMI vs Reduced BMI（ASTWriter.cpp）：体积极缩 4 倍且斩断级联重编](assets/08-modules-bmi-pch-build-scalability/fig-03.svg)
*图 08-03：Full BMI、Clang Reduced BMI 与 GCC CMI 在产物体积、级联重编与跨编译器边界上的三方对照。*

---

## 3. P1689R5 动态依赖扫描流水线与四套加速方案对照

### 3.1 为什么 `make` 玩不转 C++20 模块，必须靠 `clang-scan-deps` + `dyndep`

传统 `#include` 时代，构建系统不需要在编译之前知道头文件依赖顺序——所有 `.cpp` 文件从第 0 秒开始就可以 100% 并发启动，编译器顺便用 `-MD -MF` 在编译后写出 `.d` 供下次增量构建参考。

但 C++20 模块打破了这个前提：如果 `b.cpp` 写了 `import foo;`，构建系统必须在启动 `b.cpp` 编译之前，先把 `export module foo;` 所在的 `.cppm` 编译出 `foo.pcm`。更麻烦的是，模块名 `foo` 与物理文件名没有任何强制对应关系（`foo` 可以定义在 `net_core.cppm` 里），构建系统光看目录列表根本画不出有向无环图（DAG）。

为此 ISO C++ SG15 工具组制定了 P1689R5 依赖描述格式标准 [[8]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p1689r5.pdf)，配合 Ninja 的 `dyndep`（动态依赖边）特性与 CMake 3.28+ `FILE_SET CXX_MODULES` [[9]](https://cmake.org/cmake/help/latest/manual/cmake-cxxmodules.7.html) 形成了标准的两阶段构建流水线：

1. 快速依赖扫描阶段：构建系统对所有源文件并行跑一遍轻量级词法扫描器（Clang 为 `clang-scan-deps`，GCC 为 `-fdeps-format=p1689r5`），只做极速预处理抽取每个文件的 `provides`（导出的模块名）与 `requires`（导入的模块名），输出标准 JSON 喂给 Ninja `dyndep`。
2. 拓扑编排与 BMI 流水线并行：Ninja 依据动态注入的 DAG 先编译上游 `.cppm`。借助 Clang 两阶段/单步 Reduced BMI 流水线，上游模块在前端刚吐出极轻量的 `.pcm` 的毫秒级瞬间，下游 300 个消费者 TU 立刻解锁并行启动——无需苦等上游模块漫长的 LLVM 后端优化与 `.o` 代码生成结束，把整个关键路径压到最短。

![C++20 模块两阶段构建流水线：先依赖扫描（P1689）出 DAG，再按拓扑编 BMI 与 .o](assets/08-modules-bmi-pch-build-scalability/fig-04.svg)
*图 08-04：CMake/Ninja 驱动 `clang-scan-deps`（P1689R5）扫描生成 DAG，再经 Reduced BMI 秒级解锁下游并行的全链路时序。*

### 3.2 PCH、Header Units、Named Modules 与 Unity Build 选型对照

在真实企业大仓里，面对历史遗留代码，构建加速通常有四张牌可打：

- PCH 预编译头：改造成本最低，但每 TU 仅能挂 1 个 PCH，且无宏隔离、任意 `-D` 宏变化整张缓存报废。
- Header Units（`import <vector>;`）：C++20 本想作为过渡桥梁，但它既允许向外导出宏、又极度敏感于 `-I` / `-D` 标志组合，构建图复杂度远超命名模块，社区实践已普遍建议跳过 Header Units，直接采用 `import std;` + Named Modules。
- Named Modules（命名模块）：最终正解——彻底宏隔离、自由组合、Reduced BMI 零级联重编，唯一前提是现代构建工具链就绪（CMake 3.28+ / Ninja 1.11+ / Bazel）。
- Unity / Jumbo Build：把多个 `.cpp` 拼成一个大翻译单元合并编译，在老旧大仓短期压低全量编译耗时极为有效，但会破坏精细增量构建并暴露匿名命名空间与静态函数同名冲突。

![PCH 预编译头、Header Units 与 Named Modules 四维架构对照](assets/08-modules-bmi-pch-build-scalability/fig-05.svg)
*图 08-05：PCH、Header Units、Named Modules 与 Unity Build 在宏隔离、组合性、标志敏感度与改造门槛上的四维对照。*

---

### 3.3 `SemaModule.cpp` 与标准库模块 `std.cppm` 的落地细节

从源码视角追踪一条 `import std;` 的真实落地路径，可以看到三大组件如何紧密协作：在语义层，Clang 的 `clang/lib/Sema/SemaModule.cpp` [[16]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaModule.cpp) 负责解析模块声明、维护当前翻译单元可见与可达的模块集合，并校验全局模块片段（GMF）与私有片段的合法性；在序列化层，`clang/include/clang/Serialization/ASTWriter.h` [[15]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/Serialization/ASTWriter.h) 定义了 Reduced BMI 与全量 PCM 的写入开关，确保仅把对外可达声明表与模板体落盘；而在标准库层，LLVM 23.1.8 与 GCC 16.2.0 均已把标准库导出列表模板化收口到单一源码清单——libc++ 为 `libcxx/modules/std.cppm.in` [[17]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/modules/std.cppm.in)，libstdc++ 为 `libstdc++-v3/src/c++23/std.cc.in` [[18]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/src/c++23/std.cc.in)，通过 `export namespace std { using std::vector; ... }` 精准导出 ISO C++23 规定的全部标准名称（同时另设 `std.compat` 导出全局命名空间下的 C 标准库符号）。

相比传统预编译头（PCH [[19]](https://clang.llvm.org/docs/PCHInternals.html)）把整个预处理器状态线性打包成单一巨型快照、且每 TU 只能挂接一份的僵化限制，模块搭配 Ninja `dyndep` [[20]](https://ninja-build.org/manual.html) 实现了真正可自由组合的细粒度二进制接口图：标准库 `std`、网络库 `net`、日志库 `log` 各自生成独立的轻量 BMI，按需组合导入而不必为每种编译宏组合维护多份巨型 PCH。

## 4. 【公开记录】Clang 23.x 真实上游模块缺陷复盘与大仓迁移决策

【公开记录】C++20 模块是编译器前端最复杂的子系统之一，直到 2026 年底，LLVM 23.x 上游仍在集中收口一系列真实的生产落地缺陷：

1. Reduced BMI 裁剪过度丢失已解析的 `operator delete` 导致前端崩溃（`llvm/llvm-project#231589`，2026-10-13 [[11]](https://github.com/llvm/llvm-project/issues/231589)）：在 Windows MS ABI 下开启 Reduced BMI 导出带析构函数的类时，AST 裁剪路径意外剥离了类析构所需的已解析 `operator delete` 声明，导致消费者导入时 Clang 前端直接崩溃。这说明 Reduced BMI 的可达性图分析属于极高精密工程，升级工具链前必须在全量回归矩阵里验证复杂继承、自定义 `operator new/delete` 与跨模块析构路径。
2. `-gmodules` 叠加 C++20 命名模块直接破坏 LLDB 调试体验（`llvm/llvm-project#243801`，2026-11-18 [[12]](https://github.com/llvm/llvm-project/issues/243801)）：许多苹果/macOS 或老 Clang 工程历史上默认开着 `-gmodules`（为传统 Clang Header Modules 生成 DWARF 类型索引）；一旦迁移到 C++20 命名模块却忘了关闭 `-gmodules`，生成的调试信息索引与 C++20 PCM 冲突，导致 LLDB 加载进程后完全无法展开变量与类成员类型。正确做法是迁移至 C++20 模块时明确移除 `-gmodules`，统一改用标准 DWARF5 或 Split DWARF（`-gsplit-dwarf`）。
3. 畸形模块声明静默吞码与 23.x 析构成员触达回溯修复（`llvm/llvm-project#245098`，2026-11-23 [[13]](https://github.com/llvm/llvm-project/issues/245098) & `#254032`，2026-12-18 [[14]](https://github.com/llvm/llvm-project/issues/254032)）：前者记录了写错模块前导语法时 Clang 未报错却把后续源码静默忽略的危险解析边界；后者则是 LLVM `release/23.x` 分支在 2026 年 12 月提交的回归修复回溯 PR（对应 `#248767`，评审中）——确保在模块懒反序列化析构函数时正确触达并加载所有类成员定义，避免链接期或代码生成期丢失子对象析构。

![Clang 23.x 围绕 C++20 模块的三起真实上游缺陷复盘](assets/08-modules-bmi-pch-build-scalability/fig-07.svg)
*图 08-07：LLVM `#231589`、`#243801` 与 `#245098`/`#254032` 三起 2026 年底真实模块缺陷的根因与工程对策对照。*

面对百万行存量老代码，最忌讳「立项停产半年全仓改模块」。最稳健的渐进式演进路径分三步走：先升级构建系统支持 P1689 并把头文件里的宏耦合与循环依赖清理干净；接着在新服务和底层无宏公共库中优先启用 `import std;` + Clang Reduced BMI 命名模块，绕开 Header Units；最后对强依赖外部宏头的老组件，用 Global Module Fragment（`module;`）做封装壳，逐模块逐步获得构建加速收益。

![存量大型 C++ 仓库演进到 C++20 模块的渐进式迁移决策树](assets/08-modules-bmi-pch-build-scalability/fig-08.svg)
*图 08-08：按构建系统就绪度、宏耦合度与 `import std;` 收益评估的存量 C++ 大仓模块化迁移决策树。*

---

## 5. 演进全景：半个世纪的编译模型自我救赎

把 1972 年至今的 C++ 构建模型演进拉成一条时间轴：

1. 1972–2000s（文本 `#include` + PCH 补丁）：C 预处理器在早期小项目上简单可靠，但随着 STL 与 Boost 动辄数十万行模板头文件爆发，O(N×M) 重复解析演变为工程生产力瓶颈，PCH 只能治标。
2. 2012–2019（Clang Header Modules 与 Modules TS 实验）：大型科技公司率先在内部验证了二进制 AST 序列化模块能把百万行仓构建压降数倍，同时暴露了宏导出与各编译器不统一的痛点。
3. C++20（Named Modules + P1689R5）：ISO 标准告别宏导出，确立强模块所有权、分区、私有片段与构建系统动态扫描协议。
4. C++23 / 26（`import std;` + Reduced BMI 默认化）：C++23 P2465R3 把占前端解析大头的标准库一次性模块化；LLVM 23 与 GCC 16 通过 Reduced BMI 与 CMI 增量优化把「改实现零级联重编」变成现实，C++ 终于在半个世纪后拥有了不输 Rust crate / Go package 的现代编译抽象。

![C++ 编译模块化演进：从 1972 C 预处理器文本包含到 Reduced BMI 与 import std](assets/08-modules-bmi-pch-build-scalability/fig-09.svg)
*图 08-09：1972 至 2026 年 C++ 模块化编译与构建扩展性的四代演进主线。*

---

## 6. 排障与调优清单（Runbook）

- [ ] 优先落地 C++23 `import std;` 获得低改造成本收益：在 CMake 3.30+ / Clang 23 + libc++ 或 GCC 16 + libstdc++ 环境下启用 `CMAKE_EXPERIMENTAL_CXX_IMPORT_STD` / 标准库模块支持，单这一项即可把数百个 TU 的标准库重复解析压降一到两个数量级，且完全跳过脆弱的 Header Units。
- [ ] 在 Clang 下默认开启 Reduced BMI + `restat` 斩断级联重编：配合 `-fmodule-output`（或两阶段 Reduced BMI 编译）与 Ninja 的 `restat = 1`，验证修改 `.cppm` 非内联函数体时，生成的 `.pcm` 字节哈希不变、下游消费者 TU 重编数为 0。
- [ ] 所有遗留 `#include` 必须严守 Global Module Fragment（`module;`）：排查跨库链接报 `_ZW...` 修饰名 `undefined reference` 时，立刻检查是否不小心把 `#include <third_party.h>` 写在了 `export module` 声明之后导致第三方符号被错加模块前缀。
- [ ] C++20 模块工程明确禁用 `-gmodules`，统一改用 DWARF5 / Split DWARF：避免踩中 LLVM `#243801` 引发 LLDB 无法解析模块内类型信息的调试断裂问题。
- [ ] 严禁把 `.pcm`/`.gcm`/`.ifc` 当作跨版本或跨编译器制品分发：BMI 是编译器内部 AST 内存快照，跨编译器或跨小版本即失效；开源/跨团队库必须随制品提供 `.cppm` 模块接口源码及标准 `CMake` `FILE_SET CXX_MODULES` 元数据，由消费方用本地工具链按需编译。
- [ ] 构建缓存键必须完整纳入影响 BMI 的 ABI 与语言标志：接入 ccache / sccache / Bazel 远端缓存时，把编译器精确版本号、`-std=`、`-stdlib=`、目标三元组及关键 `-D` 宏纳入 `.pcm` 缓存键，防止错拿不匹配 BMI 引发静默 AST 崩溃。
- [ ] 紧跟 LLVM 23.1.x 维护版本并覆盖模块析构回归用例：对于导出带自定义析构与 `operator delete` 类的模块，在 CI 中覆盖跨模块构造/析构/异常展开测试，避开早期 Reduced BMI 裁剪遗漏（`#231589`、`#254032`）。
- [ ] 用 `clang-scan-deps --format=p1689` 离线排障模块循环依赖：遇到构建系统报模块依赖环或找不到模块映射时，直接手动对可疑 `.cppm` 跑 `clang-scan-deps` 检查输出的 JSON `provides` 与 `requires` 列表，快速定位隐蔽循环 `import` 或拼错的模块声明（防范 `#245098`）。
- [ ] 合理使用模块分区（`export module foo:part;`）替代超大型单文件模块：把超过千行接口的超大型模块拆分为逻辑正交的内部/导出分区，既保持对外单一 `import foo;` 入口，又把模块内部编译并发度与增量粒度做到最优。
- [ ] 老仓暂未具备 P1689 工具链时先用 IWYU + PCH + `extern template` 止血：用 `include-what-you-use` 剥离传递冗余包含、用前向声明切断头文件耦合、用 `-ftime-trace` 精准治理最重的 10 个头文件，为未来平滑迁移到 Named Modules 扫清地基。

---

## 参考文献

[1] cppreference — C++20 Modules (Module Units, Partitions, GMF & Private Fragment). [https://en.cppreference.com/w/cpp/language/modules](https://en.cppreference.com/w/cpp/language/modules)

[2] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Serialization/ASTWriter.cpp` (`GeneratingReducedBMI` pruning & PCM serialization). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTWriter.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTWriter.cpp)

[3] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Serialization/ASTReader.cpp` (Lazy BMI deserialization & lookup tables). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTReader.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Serialization/ASTReader.cpp)

[4] GCC (`releases/gcc-16.2.0`) — `gcc/cp/module.cc` (GCC CMI `.gcm` serialization & Module Mapper). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/module.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/module.cc)

[5] GCC Online Documentation — C++ Modules & Module Mapper Protocol. [https://gcc.gnu.org/onlinedocs/gcc/C_002b_002b-Modules.html](https://gcc.gnu.org/onlinedocs/gcc/C_002b_002b-Modules.html)

[6] Clang Documentation — Standard C++ Modules (Reduced BMI, `-fmodule-output` & Two-Phase Compilation). [https://clang.llvm.org/docs/StandardCPlusPlusModules.html](https://clang.llvm.org/docs/StandardCPlusPlusModules.html)

[7] Itanium C++ ABI Specification — Module Mangling (`_ZW` strong module ownership prefix). [https://itanium-cxx-abi.github.io/cxx-abi/abi.html](https://itanium-cxx-abi.github.io/cxx-abi/abi.html)

[8] ISO C++ Proposal P1689R5 — Format for Describing Dependencies of Source Files (Build System Interoperability). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p1689r5.pdf](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p1689r5.pdf)

[9] CMake Documentation — `cmake-cxxmodules(7)` (`FILE_SET CXX_MODULES` & Ninja `dyndep`). [https://cmake.org/cmake/help/latest/manual/cmake-cxxmodules.7.html](https://cmake.org/cmake/help/latest/manual/cmake-cxxmodules.7.html)

[10] ISO C++ Proposal P2465R3 — Standard Library Modules `std` and `std.compat` (C++23). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2465r3.pdf](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2465r3.pdf)

[11] LLVM Issue `#231589` — `[Clang][MS ABI][Module] clang front-end crash: reduced BMI loses a resolved operator delete` (2026). [https://github.com/llvm/llvm-project/issues/231589](https://github.com/llvm/llvm-project/issues/231589)

[12] LLVM Issue `#243801` — `[clang][modules][lldb] -gmodules with C++20 modules breaks LLDB` (2026). [https://github.com/llvm/llvm-project/issues/243801](https://github.com/llvm/llvm-project/issues/243801)

[13] LLVM Issue `#245098` — `[Clang][C++20 Modules] Malformed module declarations are silently accepted and subsequent code is ignored` (2026). [https://github.com/llvm/llvm-project/issues/245098](https://github.com/llvm/llvm-project/issues/245098)

[14] LLVM PR `#254032` — `release/23.x: [C++20] [Modules] Touch members for dtor (#248767)` (2026, open). [https://github.com/llvm/llvm-project/issues/254032](https://github.com/llvm/llvm-project/issues/254032)

[15] LLVM Project (`llvmorg-23.1.8`) — `clang/include/clang/Serialization/ASTWriter.h` (Module interface writing flags). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/Serialization/ASTWriter.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/Serialization/ASTWriter.h)

[16] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaModule.cpp` (Module declaration, import & visibility semantics). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaModule.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaModule.cpp)

[17] LLVM Project (`llvmorg-23.1.8`) — `libcxx/modules/std.cppm.in` (libc++ `export module std;` standard module interface). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/modules/std.cppm.in](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/modules/std.cppm.in)

[18] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/src/c++23/std.cc.in` (libstdc++ `export module std;` standard module interface). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/src/c++23/std.cc.in](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/src/c++23/std.cc.in)

[19] Clang Documentation — Precompiled Headers (PCH) vs Modules Trade-offs. [https://clang.llvm.org/docs/PCHInternals.html](https://clang.llvm.org/docs/PCHInternals.html)

[20] Ninja Build System Manual — Dynamic Dependencies (`dyndep` for C++20 Modules). [https://ninja-build.org/manual.html](https://ninja-build.org/manual.html)

---

[← 上一篇：CPP-07 Clang AST/Bytecode 解释器、constexpr 堆分配与 consteval 反射](./07-constexpr-consteval-compile-time-eval.md) · [目录](./README.md) · [下一篇：CPP-09 Clang 前端管线：预处理器、递归下降解析、Sema 与 IR CodeGen →](./09-clang-frontend-ast-sema-codegen.md)
