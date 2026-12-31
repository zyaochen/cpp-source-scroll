# C++ 源码长卷

一本按「机制 → 源码 → 演进」三步讲清 LLVM/Clang/libc++/lld/BOLT/compiler-rt `23.1.8`（commit `8bd1f7f0e7`）与 GCC/libstdc++ `16.2.0`（commit `78d4ac73dd`）一手源码的手绘读本。

正文在 [`book/`](book/README.md)，从总览 CPP-00 读起。在线阅读：<https://zyaochen.github.io/cpp-source-scroll/>；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

所属系列：[语言源码长卷与 nginx](https://zyaochen.github.io/lang.html)（跨书检索与运行时对比实验台）。

## 这本书在做什么

现代 C++ 从来不只是语法糖的堆砌：底层有 Itanium ABI 对象虚表、值类别与强制拷贝省略、智能指针控制块与 SSO 字符串布局；编译前端与中端有两阶段名称查找、Concepts 约束包含、`constexpr` 字节码求值器、C++20 Modules、Clang AST/Sema、LLVM SSA 向量化、TBAA/UB 边界与 ThinLTO + PGO + BOLT 全链优化；运行时与并发层有 PMR/`tcmalloc`/`jemalloc` 分配器、零成本 DWARF 异常展开、RTTI 与 ABI 冻结、Happens-Before 原子内存模型、Linux `futex` 与 `atomic::wait`、无栈协程 `CoroSplit`/HALO、C++26 `std::execution` 与 Ranges/`mdspan`/`simd`；最后落脚到 ASan/HWASan/TSan/MSan/libFuzzer、亚百分点生产加固（libc++ Hardening Fast、CFI、PAC/BTI、C++26 Contracts）以及 perf/LBR/eBPF/DWARF5/Minidump 生产排障闭环。

我写这本书的目标很朴素：当你写下一行虚函数调用、`std::move`、`make_shared`、`co_await`、`std::views::filter`、`std::atomic::wait` 或加一个编译/链接标志时，能清楚它在 LLVM `23.1.8` 与 GCC `16.2.0` 源码里对应哪段实现、为什么这样设计、线上踩过哪些真实生产坑。

- **22 篇正文 + 1 篇总览**，六阶段：对象模型、Itanium ABI 与类型系统 → 模板、元编程、概念与编译期计算 → 前端解析、LLVM IR、优化管线与链接 → 内存管理、异常机制与运行时库 → 并发内存模型、原子原语与协程异步 → 安全加固、Sanitizer 源码与生产排障
- **199 张手绘 SVG**（每篇 9 张 + 总览 1 张，统一由 [sketch-figure](https://github.com/zyaochen/skills) 引擎在 spec 上确定性生成，禁止 `<foreignObject>` 与外链字体）
- **66 起公开缺陷与上游记录**（全部来自 LLVM/Clang/libc++/lld/compiler-rt、GCC/libstdc++、tcmalloc、jemalloc 等社区的公开 Issue、PR 与安全工程报告）与 **6 条单命令探针**（[`probes/`](probes/README.md)：用本机 `clang++` 直接观察结构体/虚表布局、LLVM IR、ASan、UBSan 与 `std::string` SSO）
- **446 条一手引用**，全部核对至双工具链源码树与公开一手资料

它不教「C++ 语法入门」。它聚焦在：现代 C++ 抽象如何映射到底层内存、汇编、编译器 Pass 与操作系统原语，哪些地方真的零开销、哪些地方藏着抽象泄漏与 ABI/UB 悬崖，以及生产环境如何低成本完成安全加固与故障定界。

## 源码基线

- [`llvm/llvm-project`](https://github.com/llvm/llvm-project) `llvmorg-23.1.8`（commit `8bd1f7f0e7`）
  - Clang 前端（`clang/lib/`）、LLVM 中端与协程（`llvm/lib/Transforms/`）、libc++ / libc++abi / libunwind（`libcxx/`、`libcxxabi/`、`libunwind/`）、`ld.lld`（`lld/`）、BOLT（`bolt/`）、Sanitizers & CFI（`compiler-rt/`）
- [`gcc-mirror/gcc`](https://github.com/gcc-mirror/gcc) `releases/gcc-16.2.0`（commit `78d4ac73dd`）
  - `libstdc++-v3/`、`libgcc/`、`gcc/cp/`

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | CPP-00 总览、阅读路线与问题速查 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名编号与标题里的 `CPP-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图 SVG（已生成可直接浏览） |
| `figures/NN-slug/KK.json` | 配图 spec：判断句标题、结构要素、数字与来源 |
| `probes/` | 单命令编译器/运行时探针，说明见 [`probes/README.md`](probes/README.md) |
| `book.json` | 篇号前缀、阶段名与门禁阈值 |
| `tools/check_book.py` | 全书门禁：标题格式、引用一一对应、配图标题对账、Runbook 清单、篇幅与禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 是否与 spec 一致 |
| `mkdocs.yml`、`docs-site/` | 在线阅读站配置、构建钩子与锁定依赖 |

## 本地校验

```bash
python3 -m unittest discover -s tools     # check_book 单测
python3 -m unittest discover -s docs-site # MkDocs 构建钩子单测
python3 tools/check_book.py --all         # 全部 Markdown 门禁检查
python3 tools/build_figures.py --check    # 配图 spec ↔ SVG 一致性
```

## 限制

- 所有事实只用公开来源。上游缺陷、安全记录与演进提案标【公开记录】并附公开 Issue、PR 或报告链接；按机制构造的算例标【示意】，参数与算式在正文给出；`probes/` 仅作机制层面的可复现观察，不替代目标硬件基准压测。
- 内存布局与性能常数锚定 64 位 Linux（x86-64 System V ABI / Itanium C++ ABI 及明确标注的 ARM64 对比），不替代目标硬件上的真实业务基准压测。
- LLVM、GCC 与 ISO C++ 标准持续演进，内部行号与实验标志可能随上游版本变动。如发现过期或疏漏，欢迎提 Issue。

## 许可

[MIT](LICENSE)。文中引用的标准文档、源码注释与公开技术报告，版权归原作者所有。
