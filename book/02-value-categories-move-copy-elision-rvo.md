# CPP-02｜对象模型、Itanium ABI 与类型系统｜左值/右值/纯右值、移动语义、NRVO 与强制拷贝省略

> **一句话**：C++ 的值类别体系、移动语义、C++17 强制拷贝省略（Guaranteed Copy Elision）与 `[[clang::trivial_abi]]` 共同决定了对象在函数调用与返回边界上到底走零开销寄存器直传、调用方 `sret` 原位构造、指针窃取移动还是全量深拷贝；写错一句 `return std::move(x)`、漏掉移动构造上的 `noexcept`，或误判 SysV AMD64 ABI 对非平凡类型的栈传递约束，就会在无任何报错的情况下把热路径吞吐拖慢数十倍。
>
> 🎯 **适用读者**：会写 `std::move` 与 `std::forward` 却屡屡踩中 `-Wpessimizing-move`、`std::vector` 扩容静默退回深拷贝、多分支返回导致 NRVO 失效，或想知道 8 字节 `std::unique_ptr` 为何在标准 Itanium ABI 下必须走栈传递而无法放进寄存器 `rdi`/`rax` 的 C++ 工程师。

## 导读

在 C++98 时代，「按值返回大对象」几乎等同于性能事故：构造局部对象、拷贝到临时返回值、再拷贝到调用方接收变量，最后连跑两次析构。为此工程代码被迫充斥着 `bool build_result(Result* out)` 这类反直觉的出参指针。C++11 带来了右值引用与移动语义，C++17 通过 P0135R1 彻底改写了 `prvalue` 的底层定义并确立强制拷贝省略，C++23 又借助 P2266R3 统一了 `return` 语句的隐式移动规则。

然而，把源码放进 Clang/LLVM 23.1.8（`8bd1f7f0e7`）与 GCC 16.2.0（`78d4ac73dd`）的语义分析（Sema）与代码生成（CodeGen）阶段审视时，许多广为流传的口诀都经不起推敲：`std::move` 根本不移动任何内存，C++17 的 RVO 根本不是「省略拷贝」而是压根不产生临时对象，NRVO 会因为多分支返回不同局部量或 `alignas` 超对齐而悄然失效，而即便是只有 8 字节的 `std::unique_ptr`，在经典 Itanium ABI 下传值时也绝不会进寄存器。

本篇按「机制 → 源码 → 演进」三步展开四个核心断面：

1. 五类值类别的二维正交定义与 Clang `Expr.h` 源码表示：`glvalue`、`rvalue`、`lvalue`、`xvalue`、`prvalue` 如何在 AST 层精确驱动重载决议与原位构造。
2. C++17 强制拷贝省略与 NRVO 判定源码：剖析 `CGExprAgg.cpp` 的 `sret` 地址透传、`SemaStmt.cpp:3509` 的 `getNamedReturnInfo` 状态机，以及真实上游缺陷（LLVM `#53847`、`#100902`）。
3. `std::move`、引用折叠、`std::forward` 与 `std::move_if_noexcept`：拆解移动后对象状态契约、为何遗漏 `noexcept` 会让 104 万次 `vector` 扩容搬迁白白深拷贝 256.0 MiB。
4. SysV AMD64 / Itanium 调用约定与 `[[clang::trivial_abi]]`：剖析 `SemaDeclCXX.cpp:6975` `canPassInRegisters` 与 `ItaniumCXXABI.cpp` 的 16 字节与非平凡析构门槛，以及 Clang 属性交互带来的真实 ABI 事故（LLVM `#88857`、`#215142`、`#222294`）。

---

## 1. 五类值类别与 Clang AST 表示

### 1.1 两条正交轴：有身份 vs 可被移动

C++98 只有粗粒度的左值（lvalue）和右值（rvalue）二分法，一旦引入移动语义就捉襟见肘：一个通过 `std::move(x)` 转换出来的表达式，它明明在内存里有确切地址和身份（像左值），但又允许被窃取内部资源（像右值）。Bjarne Stroustrup 在 N3055 中提出了基于两条正交性质的五类值类别分类体系 [[1]](https://en.cppreference.com/w/cpp/language/value_category)：

- 具有身份（has identity，称为 `glvalue`，generalized lvalue）：表达式指向一个已在内存中确定身份的对象或函数，可以区分两个表达式是否指代同一实体。
- 可被移动（can be moved from，称为 `rvalue`）：表达式代表的对象资源即将不再被原持有者依赖，允许调用移动构造函数或移动赋值运算符将其内部指针/句柄窃取走。

这两条正交轴切出三个互斥的基础值类别与两个复合类别：

- `lvalue`（左值）：有身份、不可默认被移动。例如具名变量 `x`、字符串字面量 `"abc"`、解引用 `*p`、返回左值引用 `T&` 的函数调用。
- `xvalue`（将亡值，eXpiring value）：既有身份又可被移动。例如 `std::move(x)`、返回右值引用 `T&&` 的函数调用、对右值访问非静态数据成员 `f().member`。
- `prvalue`（纯右值，Pure rvalue）：没有身份、可被移动。例如字面量 `42`、按值返回的函数调用 `make_widget()`、构造表达式 `Widget{a, b}`。C++17 之后，类类型的 `prvalue` 不再表示一个「临时对象」，而是表示一份「如何初始化目标内存槽位的配方（initializer）」。
- 复合类别：`glvalue = lvalue ∪ xvalue`，`rvalue = prvalue ∪ xvalue`。

### 1.2 Clang `Expr.h` 源码里的三级 `ExprValueKind`

翻开 Clang `clang/include/clang/AST/Expr.h` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/Expr.h) 行 284–287，可以看到编译器在 AST 节点上并不直接存储五种枚举，而是精准存储三个互斥基础值类别 `VK_LValue`、`VK_PRValue`、`VK_XValue`，再用极简位判断导出复合类别：

```cpp
// clang/include/clang/AST/Expr.h:284-287 (LLVM 23.1.8)
bool isLValue()  const { return getValueKind() == VK_LValue; }
bool isPRValue() const { return getValueKind() == VK_PRValue; }
bool isXValue()  const { return getValueKind() == VK_XValue; }
bool isGLValue() const { return getValueKind() != VK_PRValue; }
```

对应的 GCC 前端在 `gcc/cp/tree.cc` [[10]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/tree.cc) 中以 `lvalue_kind()` 返回 `clk_ordinary`（lvalue）、`clk_rvalueref`（xvalue）与 `clk_none`（prvalue）完成同样映射。

一个极容易踩坑的语义细节是：具名右值引用变量本身是一个 `lvalue`，而非 `rvalue`。当函数签名为 `void sink(Widget&& w)` 时，在函数体内部表达式 `w` 有名字、有持久作用域内的身份，因此 `w` 的 `ExprValueKind` 是 `VK_LValue`。如果在函数体内直接把 `w` 传给下一个函数 `consume(w)`，重载决议会选中拷贝构造 `consume(const Widget&)`；必须显式写成 `consume(std::move(w))` 才能将其重新标记为 `VK_XValue`。设计这条反直觉规则的初衷是为了安全：防止开发者在函数体内连用两次 `w` 时，第一次使用就悄悄把 `w` 掏空导致第二次读到空壳。

![C++11/17 用「有身份」与「可被移动」两根正交轴划分五类表达式](assets/02-value-categories-move-copy-elision-rvo/fig-01.svg)
*图 02-01：五类值类别在「有身份 (glvalue)」与「可被移动 (rvalue)」二维矩阵上的划分，以及 Clang `Expr.h` 对应的三种 `ExprValueKind`。*

---

## 2. C++17 强制拷贝省略与 NRVO 源码剖析

### 2.1 `prvalue` 延迟物化与 `sret` 槽位透传

在 C++17（P0135R1 [[13]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0135r1.html)）之前，写下 `Widget x = make_widget();` 在抽象机语义上意味着 `make_widget()` 先构造一个临时对象，再调用 `Widget` 的拷贝或移动构造函数去初始化 `x`，编译器只是「被允许优化掉」这次构造（称为 RVO）。因此如果 `Widget` 把拷贝构造和移动构造全部 `= delete`（例如 `std::mutex` 或 `std::atomic<int>`），代码在 C++14 下根本通不过编译。

C++17 彻底推翻了这套心智模型：类类型的 `prvalue` 直到遇到「临时量物化转换（Temporary Materialization Conversion，将 `prvalue` 转为 `xvalue`，例如绑定到 `const T&` 或访问其成员）」之前，压根不会创建临时对象。当一个 `prvalue` 直接初始化同类型对象 `x` 时，它在语义层面就是直接在 `x` 的内存地址上调用构造函数。

在 Clang 代码生成后端 `clang/lib/CodeGen/CGExprAgg.cpp` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGExprAgg.cpp) 行 808 与 `clang/lib/CodeGen/CGCall.cpp` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCall.cpp) 中，这种语义与 SysV AMD64 ABI 的隐藏返回指针 `sret`（Structure Return）天衣无缝地契合：

1. 调用方在自己栈帧里为目标变量 `x` 预留未初始化空间（地址为 `&x`）。
2. 调用方通过隐藏第一参数寄存器 `rdi` 把 `&x` 作为 `sret` 指针传给 `make_widget`。
3. 在 `make_widget` 内部，`EmitAggExpr` 收到这个目标 `AggValueSlot`（`&x`），如果 `make_widget` 写的是 `return make_inner();`，它把同一个 `Slot` 原封不动继续透传给 `make_inner`，哪怕套了十层工厂函数，最底层构造函数收到的 `this` 指针始终是调用方栈帧里的 `&x`。
4. 全程既没有临时对象，也不调用移动或拷贝构造函数，即使在 `-O0` 下也 100% 强制生效。

![C++17 强制拷贝省略把 prvalue 直接落盘进调用方 sret 槽位](assets/02-value-categories-move-copy-elision-rvo/fig-02.svg)
*图 02-02：C++17 强制拷贝省略的 `sret` 透传时序。调用方通过 `rdi` 传入 `&x`，`EmitAggExpr` 将目标槽位直达底层构造函数，零临时对象、零移动构造。*

### 2.2 具名返回值优化（NRVO）：`SemaStmt.cpp:3509` 判定源码

与强制生效的 `prvalue` 拷贝省略不同，当函数体里先声明了一个具名局部变量再返回它时（`Widget w; w.init(); return w;`），由于 `w` 是 `lvalue`，能否直接把 `w` 建在调用方的 `sret` 地址上属于「具名返回值优化（Named Return Value Optimization, NRVO）」，C++ 标准将其定为可选优化（拷贝省略完整规则见 cppreference [[22]](https://en.cppreference.com/w/cpp/language/copy_elision)）。

Clang 在 `clang/lib/Sema/SemaStmt.cpp` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaStmt.cpp) 行 3509–3592 的 `Sema::getNamedReturnInfo` 中完整编码了 NRVO 与 C++20/23 隐式移动的资格判定：

```cpp
// clang/lib/Sema/SemaStmt.cpp:3509-3555 (LLVM 23.1.8, 节选)
Sema::NamedReturnInfo Sema::getNamedReturnInfo(const VarDecl *VD) {
  NamedReturnInfo Info{VD, NamedReturnInfo::MoveEligibleAndCopyElidable};

  if (VD->getKind() == Decl::ParmVar)
    Info.S = NamedReturnInfo::MoveEligible;          // 形参不可 NRVO，仅可隐式移动
  else if (VD->getKind() != Decl::Var)
    return NamedReturnInfo();

  if (VD->isExceptionVariable())
    Info.S = NamedReturnInfo::MoveEligible;          // catch 变量不可 NRVO
  if (!VD->hasLocalStorage())
    return NamedReturnInfo();                        // static / 全局 / 成员不可 NRVO

  ...
  // 对齐要求高于类型 ABI 对齐的局部变量不能直接放到调用方 sret 槽位
  if (!VD->hasDependentAlignment() && !VDType->isIncompleteType() &&
      Context.getDeclAlign(VD) > Context.getTypeAlignInChars(VDType))
    Info.S = NamedReturnInfo::MoveEligible;
```

这段一手源码揭开了四个极易被忽视的 NRVO 失效条件：

1. 显式写 `return std::move(w);`：`std::move(w)` 不再是裸标识符 `DeclRefExpr`，而是函数调用产生的 `xvalue`。Clang 根本不会把它送进 NRVO 候选，直接把原本零指令的 NRVO 降级成一次实打实的移动构造调用（触发 `-Wpessimizing-move` 警告）。
2. 多分支返回不同局部变量：`SemaStmt.cpp:4024` 的 `CurScope->updateNRVOCandidate(VD)` 要求同一作用域内所有 `return` 路径要么指向同一个候选局部变量，要么不返回其他候选变量。如果写成 `if (cond) return a; else return b;`，`a` 与 `b` 在构造时不可能同时占据唯一的 `sret` 地址，NRVO 当场作废，双双退化为隐式移动。
3. 局部变量带超对齐 `alignas(64)`：调用方按类型默认 ABI 对齐（例如 8 B）分配 `sret` 栈槽，无法保证 64 B 对齐，因此 `SemaStmt.cpp:3551` 主动把超对齐局部量降级为仅 `MoveEligible`。
4. 返回函数形参、类成员或静态变量：函数形参的地址在调用方栈帧/寄存器里，与 `sret` 是两块独立内存，天生不可 NRVO（只能退化为 C++20/23 隐式移动）。

![Clang Sema::getNamedReturnInfo 判定 return 语句走 NRVO、隐式移动还是拷贝](assets/02-value-categories-move-copy-elision-rvo/fig-03.svg)
*图 02-03：Clang `Sema::getNamedReturnInfo`（`SemaStmt.cpp:3509-3592`）在 `return` 语句上裁决 NRVO、隐式移动与拷贝的分层决策树。*

### 2.3 【公开事故】NRVO 作用域分析盲区与 C 模式误用（LLVM `#53847` & `#100902`）

【公开事故】NRVO 看似只是编译器的局部优化，实则涉及严格的作用域分析与语言语义红线，Clang 上游围绕它出现过两类极具代表性的真实问题：

- 过宽作用域误杀合法 NRVO（`llvm/llvm-project#53847` [[15]](https://github.com/llvm/llvm-project/issues/53847)）：2022 年报告指出，Clang 原先计算 NRVO 候选时扫描了整个外层作用域而非遵循 P2025R2 提出的「潜在作用域（potential scope）」，导致诸如「早退分支返回默认构造临时值，主路径构造具名变量 `res` 并返回」的常见工业写法被误判为多候选冲突而白白丧失 NRVO。
- 把 C++ 的 NRVO 误搬进纯 C 语言模式引发语义错误（`llvm/llvm-project#100902` [[16]](https://github.com/llvm/llvm-project/issues/100902) / `#101038` [[17]](https://github.com/llvm/llvm-project/issues/101038)）：2024 年 7 月开发者提交了一个极简 C 程序——函数内构造局部结构体 `S` 并修改传入指针 `q`（而 `q` 恰好别名指向调用方接收返回值的结构体）。在 ISO C 标准中并不存在 C++ 的拷贝省略例外，局部 `S` 与调用方目标必须是独立对象；Clang 却在 C 模式下套用了 NRVO 将二者合并到同一 `sret` 槽位，导致指针别名覆写，程序本应返回 0 却静默返回 1，最终 Clang 通过 `#101038` 专门在 C 模式下禁用了 NRVO。

---

## 3. `std::move`、移动后状态与 `move_if_noexcept` 异常安全护栏

### 3.1 `std::move` 零指令本质与 Moved-From 契约

在 libc++ `libcxx/include/__utility/move.h` [[8]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/move.h) 与 libstdc++ `libstdc++-v3/include/bits/move.h` [[11]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/move.h) 中，`std::move` 的实现只有一行无条件类型转换：

```cpp
// libcxx/include/__utility/move.h (LLVM 23.1.8, 简化示意)
template <class _Tp>
constexpr remove_reference_t<_Tp>&& move(_Tp&& __t) noexcept {
  return static_cast<remove_reference_t<_Tp>&&>(__t);
}
```

它不拷贝字节、不交换指针、在汇编里不生成哪怕一条机器指令；它的全部作用只是把实参的表达式值类别改标为 `xvalue`（`T&&`），从而在接下来的重载决议中优先匹配移动构造函数 `T(T&&)` 或移动赋值 `operator=(T&&)`。

正因如此，对 `const Widget cw;` 调用 `std::move(cw)` 会得到 `const Widget&&`。由于非常量右值引用 `Widget&&` 无法绑定 `const` 对象，编译器会悄无声息地回退到拷贝构造 `Widget(const Widget&)`——既不报错也没有默认警告，热路径上暗藏全量深拷贝。同理，把函数返回值写成 `const std::vector<int> f()` 会彻底封死调用方的移动构造机会，是现代 C++ 明确禁止的反模式。

对象被移动走之后，进入 ISO C++ 标准规定的「合法但未指定状态（valid but unspecified state）」：你不能假设被移动后的 `std::vector` 一定为空或容量为 0，只能对其执行不依赖前置条件的操作——安全析构、重新赋值复活，或调用 `.clear()` / `.reset()` 把它拉回确定状态。编写自定义资源句柄类时，移动赋值还必须防御自移动（`if (this != &other)` 或 copy/move-and-swap），防止先释放 `this->ptr` 再把悬空指针拷给自己。

![对象被 std::move 后进入「合法但未指定状态」，仅保证析构与重赋值安全](assets/02-value-categories-move-copy-elision-rvo/fig-04.svg)
*图 02-04：资源持有对象经历 `std::move`、`T(T&&)` 窃取指针、Moved-From 态与重赋值/析构的状态机与两条高频踩坑红线。*

### 3.2 引用折叠与 `std::forward` 完美转发

泛型工厂函数（如 `std::make_unique`、`vector::emplace_back`）需要把实参原本的左值/右值属性原封不动透传给底层构造函数。C++11 结合模板参数推导规则与引用折叠（Reference Collapsing）实现了这一点：

- 当形参写成转发引用（Forwarding Reference，形式为模板参数 `T&&` 且无 `const`/`volatile` 修饰）时：传入左值 `Widget w` 推导出 `T = Widget&`，经引用折叠 `Widget& && -> Widget&`；传入右值 `Widget{}` 推导出 `T = Widget`，形参类型为 `Widget&&`。
- 在函数体内，`std::forward<T>(arg)`（`libcxx/include/__utility/forward.h` [[9]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/forward.h)）执行 `static_cast<T&&>(arg)`：当 `T = Widget&` 时还原出 `Widget&`（保持左值，不窃取调用方对象）；当 `T = Widget` 时还原出 `Widget&&`（恢复右值，触发移动构造）。

注意区分转发引用与普通右值引用：在类模板 `template <class T> class Vector { void push_back(T&& x); };` 中，`T` 在类实例化时早已确定，因此 `push_back(T&&)` 中的 `T&&` 是纯右值引用而非转发引用；只有函数模板自带的待推导模板参数 `template <class U> void emplace(U&& u)` 才是转发引用。

### 3.3 为什么漏写 `noexcept` 会让 `std::vector` 退回 256.0 MiB 深拷贝

`std::vector::push_back` 遵循 C++ 标准库的「强异常安全保证（Strong Exception Guarantee）」：如果在扩容搬迁已有元素到新缓冲区的半途中抛出异常，原 `vector` 必须完好无损地回滚到调用前的状态。

如果搬迁过程使用「可能抛异常的移动构造」，搬到第 500 个元素时抛出异常，前 499 个老元素已经被掏空，根本无法无损回滚。而如果使用拷贝构造，老缓冲区纹丝不动，只需销毁新缓冲区里已构造的 499 个副本再释放新内存即可完美回滚。

为此，libc++ 与 libstdc++ 在 `vector` 扩容搬迁源码里（`libcxx/include/__utility/move.h` [[8]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/move.h)）强制使用 `std::move_if_noexcept(x)`：只有当 `std::is_nothrow_move_constructible_v<T>` 为 `true`（或者类型根本不可拷贝）时，才把元素转为 `T&&` 走移动构造；只要移动构造忘了写 `noexcept` 且存在拷贝构造，`vector` 就会静默退回全量深拷贝。

【示意】用 `calc/02.py` 实算向 `std::vector<Item>`（每个 `Item` 持有 256 B 堆载荷）连续 `push_back` 1,048,576 次（2^20，无 `reserve`，按 2 倍扩容）：

- 20 轮扩容累计触发 `1 + 2 + 4 + ... + 524,288 = 1,048,575` 次元素搬迁。
- 若 `Item(Item&&) noexcept` 正确标注 `noexcept`：全程堆深拷贝为 0.0 MiB，每次搬迁仅交换内部指针。
- 若开发者手写移动构造却漏掉 `noexcept`：`move_if_noexcept` 静默回退拷贝构造，全程额外触发 1,048,575 次堆分配与 256.0 MiB 隐性深拷贝，性能断崖式下跌且编译期零告警。

![std::vector 扩容用 move_if_noexcept 守卫强异常安全，漏写 noexcept 退回全量深拷贝](assets/02-value-categories-move-copy-elision-rvo/fig-05.svg)
*图 02-05：`std::vector` 扩容时 `std::move_if_noexcept` 对移动构造 `noexcept` 资质的判定路径与 256.0 MiB 隐性拷贝代价。*

---

## 4. 调用约定边界：SysV AMD64、`sret` 与 `[[clang::trivial_abi]]`

### 4.1 为什么 8 字节 `std::unique_ptr` 无法进寄存器

很多工程师以为：只要一个结构体尺寸不超过 16 字节（例如只包了一个裸指针的 8 字节 `std::unique_ptr<T>`），按值传参或按值返回就一定走 x86-64 寄存器 `rdi` / `rax`，开销和传裸指针 `T*` 一模一样。

事实恰恰相反。翻开 Itanium C++ ABI §3.1.1 [[12]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 与 Clang 源码 `clang/lib/Sema/SemaDeclCXX.cpp` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaDeclCXX.cpp) 行 6975 `canPassInRegisters` 及 `clang/lib/CodeGen/ItaniumCXXABI.cpp` [[7]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp) 行 76, 1390，规则冷酷而清晰：

```cpp
// clang/lib/CodeGen/ItaniumCXXABI.cpp:76, 1390 (LLVM 23.1.8, 节选)
if (!RD->canPassInRegisters()) {
  // 非平凡拷贝/移动或非平凡析构：一律强制走隐藏指针间接传递！
  return RAA_Indirect;
}
```

只要一个类拥有非平凡析构函数，或者其拷贝与移动构造函数全为非平凡/已删除（C++ 中称为「non-trivial for the purposes of calls」），无论它只有 8 字节还是 1 字节，经典 Itanium ABI 都禁止通过寄存器直接传参或返回：

1. 按值传参 `void take(std::unique_ptr<Foo> p)` 时：调用方必须在自己栈上开辟一个 8 B 临时槽位，把 `p` 移动进去，再把栈槽地址 `&slot` 装入 `rdi` 传给 `take`；被调方 `take` 必须再解引用 `mov rax, [rdi]` 取出指针；返回后调用方还得再检查一遍该栈槽是否为空并决定是否调用析构（共 4 次额外栈/内存操作）。
2. 按值返回 `std::unique_ptr<Foo> make()` 时：同样无法放进 `rax`，必须走调用方隐藏 `sret` 指针 `rdi`。

设计这条旧规则的理由在于：对于普通 C++ 类，构造函数和析构函数里可能依赖 `this` 指针在内存地址上的稳定性（例如把 `this` 注册进某个侵入式链表），如果把对象放进寄存器里搬运，`this` 地址就变了；而且调用方负责在全表达式末尾统一析构按值参数，因此参数内存必须驻留在调用方栈帧里。

![经典 Itanium ABI 迫使 8 B unique_ptr 经栈传递，trivial_abi 属性恢复寄存器直传](assets/02-value-categories-move-copy-elision-rvo/fig-06.svg)
*图 02-06：标准 Itanium ABI 与 `[[clang::trivial_abi]]` 传递 8 B `std::unique_ptr<T>` 时的指令流与栈操作对比。*

### 4.2 `[[clang::trivial_abi]]` 的收益、量化实算与 ABI 变更

对于 `std::unique_ptr<T>`、`std::shared_ptr<T>` 或无自引用的句柄类，对象根本不在乎自身内存地址是否改变，析构也只需直接释放寄存器里持有的指针即可。为此 Clang 引入了属性 `[[clang::trivial_abi]]`（详见 Clang Attribute Reference [[14]](https://clang.llvm.org/docs/AttributeReference.html#trivial-abi)，libc++ 提供构建选项 `_LIBCPP_ABI_ENABLE_UNIQUE_PTR_TRIVIAL_ABI`）：

- 标注 `[[clang::trivial_abi]]` 后，`canPassInRegisters` 返回 `true`（`SemaDeclCXX.cpp:7455-7467` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaDeclCXX.cpp)），8 B `unique_ptr` 直接经 `rdi` 传参、经 `rax` 返回，把跨 TU 边界调用的额外栈访存从 4 次清零到 0 次。
- 【示意】按 `calc/02.py` 复算：在 1 亿次跨编译单元（未内联）的 `unique_ptr<T>` 值传递边界上，经典 Itanium ABI 额外产生 4 亿次栈访存与判空析构操作；开启 `[[clang::trivial_abi]]` 后全部消除，预计省下约 180 ms 热点开销，并显著缩小调用方指令体积（实测大型 C++ 代码库中对 `unique_ptr` 启用可缩减数个百分点的 `.text` 代码体积）。

但天下没有免费的午餐：`[[clang::trivial_abi]]` 改变了析构责任归属——参数对象改为由被调方在函数返回前析构，而非由调用方在全表达式结束时析构。这既是硬性的二进制 ABI 变更（调用方与被调方必须用一致的属性编译，否则寄存器与栈指针错位直接崩溃），也会改变依赖析构精确时序的代码行为（如同一表达式内另一参数借用了前一个 `unique_ptr` 里的裸指针）。

![SysV AMD64 返回值寄存器门槛与跨 ABI 属性分叉对照](assets/02-value-categories-move-copy-elision-rvo/fig-07.svg)
*图 02-07：SysV AMD64 ABI 下平凡小结构体、平凡大结构体、标准非平凡 8 B 包装类与 `[[clang::trivial_abi]]` 四种类型的传参/返回通道与边界条件对照。*

### 4.3 【公开事故】`[[clang::trivial_abi]]` 的隐性语义与跨 ABI 缺陷（LLVM `#215142`、`#222294` & `#88857`）

【公开事故】围绕 `[[clang::trivial_abi]]` 的边界判定，Clang 上游近期暴露出多起值得警惕的真实缺陷：

- 含非平凡成员时未按文档忽略属性导致误判（`llvm/llvm-project#215142`，2026-08-09 [[18]](https://github.com/llvm/llvm-project/issues/215142)）：Clang 官方文档写明，当类的某个数据成员本身不是「调用平凡（trivial for purposes of calls）」且未标 `trivial_abi` 时，外层类上的 `[[clang::trivial_abi]]` 应当无效；然而实际复现显示 `struct [[clang::trivial_abi]] A { B b; };`（其中 `B` 含自定义析构 `~B()`）仍令 `__can_pass_in_regs(A)` 返回 `true` 并按寄存器 ABI 生成了调用代码。
- 本应为 no-op 的属性悄悄改变了 `__is_trivially_relocatable`（`llvm/llvm-project#222294`，2026-09-09 [[19]](https://github.com/llvm/llvm-project/issues/222294)）：当一个含非平凡成员的类加上本应失效的 `trivial_abi` 时，Clang 内部类型特征 `__is_trivially_relocatable` 依然受到牵连而被改写，导致依赖该特征直接用 `memcpy` 搬迁元素的容器（如某些高性能 `vector` 优化路径）绕过真实移动构造而破坏对象不变量。
- Windows Microsoft ABI 差异（`llvm/llvm-project#88857`，2024-04-16 [[20]](https://github.com/llvm/llvm-project/issues/88857)）：Microsoft x64 调用约定对所有聚合体与被调方析构的规则原本就不同于 Itanium ABI，Clang 需要专门适配才能避免在 Windows 平台上与 MSVC 生成不兼容的析构与寄存器传参序列。

### 4.4 三种返回路径的量化收益全景

【示意】把拷贝、显式移动与 NRVO/强制拷贝省略放在同一张刻度尺上（`calc/02.py`，1,000 万次返回含 1,024 个 `int` 即 4 KiB 堆缓冲区的 `std::vector<int>`）：

- 传统深拷贝（如误写 `const std::vector<int> f()` 或无移动构造）：搬运 38.15 GiB 堆内存，耗时约 1,800 ms。
- 显式移动（如误写 `return std::move(v);` 破坏 NRVO）：堆拷贝降至 0 B，但仍执行 1,000 万次三指针交换与源对象空析构，耗时约 25.0 ms（比深拷贝快 72 倍）。
- NRVO / C++17 `prvalue` 强制拷贝省略（直接写 `return v;` 或 `return std::vector<int>(1024);`）：0 B 堆拷贝、0 次移动构造，直接落盘调用方 `sret` 槽位，额外返回开销趋近 0.0 ms。

![1,000 万次返回 4 KiB vector：拷贝、移动与 NRVO 的数量级差距](assets/02-value-categories-move-copy-elision-rvo/fig-08.svg)
*图 02-08：1,000 万次返回 4 KiB `std::vector<int>` 在深拷贝、显式移动与 NRVO/C++17 `prvalue` 三种路径下的堆拷贝总量与耗时对比（来源：`calc/02.py`）。*

---

## 5. 演进脉络：从 C++98 出参指针到 C++23/26 隐式移动与平凡重定位

从 1998 年到 2026 年，C++ 标准委员会与编译器团队用了将近三十年，才彻底把「按值编程」从性能禁区变成最优默认：

1. C++98/03（可选 RVO 时代）：语言只提供拷贝语义和作为 `as-if` 例外的可选拷贝省略，不可拷贝类型无法按值返回，大量基础库被迫采用难看且易悬空的出参指针 API。
2. C++11（右值引用与移动语义）：确立五类值类别、`T&&`、引用折叠、`std::move`/`std::forward` 与 `std::move_if_noexcept`，容器扩容与按值传递的资源搬运开销从 O(N) 降为 O(1)。
3. C++17（P0135R1 强制拷贝省略 [[13]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0135r1.html)）：把 `prvalue` 重新定义为未物化的初始化配方，让工厂函数能够零拷贝返回 `std::mutex`、`std::atomic` 等不可移动类型，从语言层面消灭临时对象税。
4. C++20 / C++23 / C++26（P2266R3 简化隐式移动 [[21]](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2266r3.html) 与平凡重定位探索）：C++23 通过 P2266R3 彻底简化了 `return` 与 `throw` 中的隐式移动规则，让右值引用形参和局部对象在 `return x;` 时一律作为 `xvalue` 参与重载决议（不再需要绕两轮先试右值再试左值）；与此同时，Clang/libc++ 持续以 `[[clang::trivial_abi]]` 与平凡重定位（Trivial Relocation，C++26 热点方向）推动消除非平凡小对象的寄存器税与容器扩容析构税。

![值传递与移动语义二十年演进：从 C++98 临时对象税到 C++26 隐式移动与平凡重定位](assets/02-value-categories-move-copy-elision-rvo/fig-09.svg)
*图 02-09：C++98 至 C++26 值类别、移动语义、强制拷贝省略与 ABI 演进的四阶段路线图。*

---

## 6. 排障与调优清单（Runbook）

以下 11 条工程清单帮助你在日常编码、Code Review 与二进制调优中直接堵住值传递、NRVO 与 ABI 隐性性能退化：

- [ ] 打开全套移动告警并设为报错：在 CI 中强制启用 `-Wpessimizing-move -Wredundant-move -Wnrvo`（GCC 14+/16 提供 `-Wnrvo` 可直接定位未能触发 NRVO 的 `return` 语句），第一时间揪出写多余 `return std::move(x);` 或多分支破坏 NRVO 的代码。
- [ ] 绝不给按值返回的函数加顶层 `const`：排查 `const std::string f()` / `const std::vector<T> g()` 这类历史签名，去掉顶层 `const`，避免静默封死调用方移动构造与拷贝省略。
- [ ] 所有自定义移动构造与移动赋值必须标 `noexcept`：并紧跟一句编译期护栏 `static_assert(std::is_nothrow_move_constructible_v<T>);` 与 `static_assert(std::is_nothrow_move_assignable_v<T>);`，确保 `std::vector` 扩容走 O(1) 移动而非 256 MiB 级隐性深拷贝。
- [ ] 遵循 Rule of Zero 优先：自定义业务类尽量只组合 RAII 成员（`std::string`、`std::vector`、`std::unique_ptr`）而不手写析构函数——因为只要你手写了一个空析构 `~Foo() {}`，编译器就会立刻停止隐式生成移动构造与移动赋值，悄然让整个类退回全量拷贝。
- [ ] 重构多分支返回以解锁 NRVO：如果热路径函数存在 `if (cond) return a; else return b;` 两个不同局部变量，优先合并为单一局部变量 `res` 并在分支内填充，或让冷分支返回 `prvalue` 临时构造表达式（验证 GCC `-Wnrvo` 输出）。
- [ ] 用 `-emit-llvm` 实测 `sret` 与寄存器传参：对高频跨 TU 接口运行 `clang++ -O2 -S -emit-llvm foo.cpp -o -`，观察函数签名是否出现 `ptr dead_on_unwind noalias writable sret(...)`；小结构体（≤ 16 B）若意外出现 `sret`，核查是否因非平凡析构/移动导致 `canPassInRegisters` 为 `false`。
- [ ] 谨防对 `const` 对象调用 `std::move`：在代码评审中重点扫查 `const auto x = ...; sink(std::move(x));`，用 clang-tidy `performance-move-const-arg` 自动拦截。
- [ ] 自定义移动赋值必做自移动保护：测试 `x = std::move(x);` 不会造成双重释放或资源置空丢失，尤其在 `std::sort` / `std::swap` 与图算法原地交换场景中极易触发。
- [ ] 严格区分转发引用与右值引用：类模板成员函数 `void push(T&&)` 中的 `T&&` 不是转发引用，不要在里面误调 `std::forward<T>`；需要完美转发时使用独立函数模板参数 `template <class U> void emplace(U&&)` 并配合 `std::forward<U>`。
- [ ] 审慎评估 `[[clang::trivial_abi]]`：仅在全仓统一编译器与标准库（如内部单体服务统一使用 Clang + libc++）时开启 `unique_ptr` 的 `trivial_abi` 优化；绝不将其放进面向外部未控编译器的公开 `.so` 头文件，且每次升级 Clang 须用 `static_assert` 核验含非平凡成员类的 `__is_trivially_relocatable` 表现（规避 LLVM `#215142`/`#222294`）。
- [ ] 用 `clang++ -Xclang -ast-dump` 检查隐式物化与拷贝构造：当怀疑某行初始化多出一次隐性拷贝或临时对象时，导出 AST 查找 `MaterializeTemporaryExpr` 与 `CXXConstructExpr`（留意 `elidable` 标记），一锤定音确认是否真的零拷贝。

---

## 参考文献

[1] cppreference — Value categories (`lvalue`, `xvalue`, `prvalue`, `glvalue`, `rvalue`). [https://en.cppreference.com/w/cpp/language/value_category](https://en.cppreference.com/w/cpp/language/value_category)

[2] LLVM Project (`llvmorg-23.1.8`) — `clang/include/clang/AST/Expr.h` (`isLValue`, `isPRValue`, `isXValue`, `isGLValue`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/Expr.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/Expr.h)

[3] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaStmt.cpp` (`Sema::getNamedReturnInfo`, `NRVOCandidate`, `updateNRVOCandidate`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaStmt.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaStmt.cpp)

[4] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/CGExprAgg.cpp` (`EmitAggExpr`, `AggValueSlot` direct initialization). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGExprAgg.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGExprAgg.cpp)

[5] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/CGCall.cpp` (`sret` hidden return pointer & argument passing). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCall.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGCall.cpp)

[6] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaDeclCXX.cpp` (`canPassInRegisters` & `trivial_abi` validation). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaDeclCXX.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaDeclCXX.cpp)

[7] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/ItaniumCXXABI.cpp` (`getRecordArgABI`, indirect passing for non-trivial records). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp)

[8] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__utility/move.h` (`std::move` & `std::move_if_noexcept`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/move.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/move.h)

[9] LLVM Project (`llvmorg-23.1.8`) — `libcxx/include/__utility/forward.h` (`std::forward` implementation). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/forward.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/libcxx/include/__utility/forward.h)

[10] GCC (`releases/gcc-16.2.0`) — `gcc/cp/tree.cc` (`lvalue_kind` value category classification). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/tree.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/tree.cc)

[11] GCC (`releases/gcc-16.2.0`) — `libstdc++-v3/include/bits/move.h` (`std::move`, `std::forward`, `std::move_if_noexcept`). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/move.h](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/libstdc++-v3/include/bits/move.h)

[12] Itanium C++ ABI Specification — Function Calling Conventions & Non-Trivial Parameter Passing (§3.1.1). [https://itanium-cxx-abi.github.io/cxx-abi/abi.html](https://itanium-cxx-abi.github.io/cxx-abi/abi.html)

[13] ISO C++ Proposal P0135R1 — Wording for Guaranteed Copy Elision through Simplified Value Categories (C++17). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0135r1.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2016/p0135r1.html)

[14] Clang Attribute Reference — `[[clang::trivial_abi]]` Specification & ABI Implications. [https://clang.llvm.org/docs/AttributeReference.html#trivial-abi](https://clang.llvm.org/docs/AttributeReference.html#trivial-abi)

[15] LLVM Issue `#53847` — `[clang] Analyze only potential scopes for NRVO` (2022). [https://github.com/llvm/llvm-project/issues/53847](https://github.com/llvm/llvm-project/issues/53847)

[16] LLVM Issue `#100902` — `[clang] NRVO used in C mode` causing aliasing miscompilation (2024). [https://github.com/llvm/llvm-project/issues/100902](https://github.com/llvm/llvm-project/issues/100902)

[17] LLVM PR `#101038` — `[C] Disable use of NRVO` in C compilation mode (2024). [https://github.com/llvm/llvm-project/issues/101038](https://github.com/llvm/llvm-project/issues/101038)

[18] LLVM Issue `#215142` — `[[clang::trivial_abi]]` on class with non-trivial-for-calls members is not ignored (2026). [https://github.com/llvm/llvm-project/issues/215142](https://github.com/llvm/llvm-project/issues/215142)

[19] LLVM Issue `#222294` — Supposedly no-op `trivial_abi` attribute changes `__is_trivially_relocatable` (2026). [https://github.com/llvm/llvm-project/issues/222294](https://github.com/llvm/llvm-project/issues/222294)

[20] LLVM Issue `#88857` — `[clang] Handle trivial_abi attribute for Microsoft ABI` (2024). [https://github.com/llvm/llvm-project/issues/88857](https://github.com/llvm/llvm-project/issues/88857)

[21] ISO C++ Proposal P2266R3 — Simpler Implicit Move (C++23). [https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2266r3.html](https://www.open-std.org/jtc1/sc22/wg21/docs/papers/2022/p2266r3.html)

[22] cppreference — Copy Elision (Mandatory RVO & Non-Mandatory NRVO). [https://en.cppreference.com/w/cpp/language/copy_elision](https://en.cppreference.com/w/cpp/language/copy_elision)

---

[← 上一篇：CPP-01 对象布局、虚表、虚拟继承与 Itanium C++ ABI](./01-object-model-vtable-itanium-abi.md) · [目录](./README.md) · [下一篇：CPP-03 unique_ptr、shared_ptr 原子控制块、weak_ptr 与零开销析构 →](./03-raii-smart-pointers-control-blocks.md)
