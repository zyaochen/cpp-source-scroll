# CPP-01｜对象模型、Itanium ABI 与类型系统｜对象布局、虚表、虚拟继承与 Itanium C++ ABI

> **一句话**：C++ 的「零开销抽象」并非魔法，而是编译器在编译期严格依照 Itanium C++ ABI 把字段对齐、`DataSize` 尾部填充复用、空基类优化（EBO / `[[no_unique_address]]`）、虚表指针（`vptr`）、非虚拟 Thunk 调整、虚继承构造虚表（VTT）与 Key Function 符号归属静态翻译成确定性内存偏移与间接跳转的结果；踩中字段乱序、POD 与非 POD 尾部填充边界、跨 ABI 空成员偏移分叉、隐藏可见性丢失虚表符号或 32 位相对虚表负偏移假设，就会在吞吐、RSS、链接或运行期直接引爆隐蔽故障。
>
> 🎯 **适用读者**：熟悉 C++ 类与多态语法，却在高频数据结构内存暴涨、多继承 `this` 偏移错乱、开启 `-fvisibility=hidden` 后报 `undefined reference to vtable`、跨平台使用 `[[no_unique_address]]` 出现静默结构体错位，或评估 `-fexperimental-relative-c++-abi-vtables` 与 LTO 全程序去虚化时，想知道 Clang/LLVM 23.1.8（`8bd1f7f0e7`）与 GCC 16.2.0（`78d4ac73dd`）源码里究竟如何落子布局与发射虚表的系统工程师。

## 导读

在 C 语言里，`struct` 的内存布局几乎所见即所得：按声明顺序逐个自然对齐，末尾补齐到最大成员对齐值的整数倍。进入 C++ 之后，继承、多态、空类、虚继承与跨动态库（DSO）符号链接把这套模型彻底变成了精密的编译器工程。一个看似只有十来行定义的类，在 64 位 Linux / macOS 平台（LP64，遵循 Itanium C++ ABI）上，可能因为多了个虚函数、把 `public` 改成 `private`、或者给某个成员加了 `[[no_unique_address]]`，而在 `sizeof`、`alignof`、子对象偏移、`.data.rel.ro` 启动期脏页和动态链接符号上发生剧变。

本篇作为《C++ 源码长卷》的开篇，直接锚定 Clang/LLVM `llvmorg-23.1.8`（`clang/lib/AST/RecordLayoutBuilder.cpp`、`VTableBuilder.cpp`、`VTTBuilder.cpp`、`clang/lib/CodeGen/ItaniumCXXABI.cpp`）与 GCC `releases/gcc-16.2.0`（`gcc/cp/class.cc`、`gcc/cp/mangle.cc`），按「机制 → 源码 → 演进」三步拆穿对象布局与虚表机制的全部底层细节：

1. 字段对齐、Padding 膨胀与 `DataSize` vs `Size`：为什么 Itanium ABI 敢对非 POD 复用尾部填充，而对 C++03 POD 严禁踩踏。
2. EBO 与 C++20 `[[no_unique_address]]`：`EmptySubobjectMap` 如何守住「同类型不同对象地址必须相异」的铁律，以及跨 Itanium / MSVC ABI 时的偏移分叉坑。
3. 单继承、多继承与菱形虚继承：`vptr` 为何指向虚表 Address Point 而非起点、Non-virtual Thunk 如何用一条 `sub + jmp` 零栈帧回调 `this`、VTT 如何在构造与析构期切换过渡虚表防止踩到未初始化派生类。
4. Key Function、弱虚表与 32 位 Relative VTables：为什么一个缺少 out-of-line 虚方法锚点的基类会把整仓 `.o` 体积撑爆，而相对虚表又如何把 10,000 个多态类的二进制体积压降 86.8% 并彻底清零 `.data.rel.ro` 启动脏页。

---

## 1. 对象内存布局：自然对齐、`DataSize` 与尾部填充复用

### 1.1 字段自然对齐与 53.1% 填充浪费

现代 64 位处理器（x86-64 / ARM64）以缓存行（64 B）与对齐字（8 B / 16 B）为粒度存取内存。Itanium C++ ABI §2.4 [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 规定，任何非空完整对象的每个标量成员都必须放在其自身对齐要求 `alignof(T)` 的整数倍偏移处，且整个类的 `sizeof(C)` 必须是所有非静态成员与基类最大对齐值 `max_align` 的整数倍，以确保 `C arr[N]` 中每个元素同样满足自然对齐。

在 Clang 的 `ItaniumRecordLayoutBuilder`（`clang/lib/AST/RecordLayoutBuilder.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp)）里，布局器将结果缓存进 `ASTContext`（`clang/lib/AST/ASTContext.cpp` [[8]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ASTContext.cpp)）的 `ASTRecordLayout` 结构（`clang/include/clang/AST/RecordLayout.h` [[9]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/RecordLayout.h)），并在计算过程维护三个核心尺寸标量（行 628–631）：

- `DataSize`（`dsize`）：当前已分配有效字段与子对象实际占据的字节边界，不含末尾整体对齐填充。
- `Size`（`sizeof`）：向上对齐到 `Alignment` 后的完整对象大小。
- `NonVirtualSize`（`nvsize`）：排除虚基类之后的非虚子对象大小，用于派生类确定后续成员起点。

【示意】假设在 x86-64 LP64 上定义包含 5 个字段（有效载荷合计 `1 + 8 + 1 + 4 + 1 = 15 B`）的业务结构体，分别按乱序声明与按对齐值降序声明，通过纯标准库脚本 `calc/01.py` 复算结果如下：

```cpp
// 乱序：DataSize = 25 B，Size = 32 B，Padding = 17 B（占比 53.1%）
struct Unordered {
    char a;      // offset 0  (1 B) + 7 B pad
    int64_t b;   // offset 8  (8 B)
    char c;      // offset 16 (1 B) + 3 B pad
    int32_t d;   // offset 20 (4 B)
    char e;      // offset 24 (1 B) + 7 B tail pad
};

// 降序：DataSize = 15 B，Size = 16 B，Padding = 1 B（占比 6.2%）
struct Ordered {
    int64_t b;   // offset 0  (8 B)
    int32_t d;   // offset 8  (4 B)
    char a;      // offset 12 (1 B)
    char c;      // offset 13 (1 B)
    char e;      // offset 14 (1 B) + 1 B tail pad
};
```

当内存里驻留 1,000 万个该结构体（例如索引节点、路由表项或时间序列元数据）时，`Unordered` 消耗 320 MiB，而 `Ordered` 仅占 160 MiB，仅靠字段重排就凭空省下 152.6 MiB 物理内存，同时单条 64 B 缓存行可容纳的元素数量从 2 个翻倍至 4 个，L1/L2 Cache 命中率同步抬升。

![字段乱序排布让 15 B 有效载荷膨胀成 32 B，降序重排省下 152.6 MiB](assets/01-object-model-vtable-itanium-abi/fig-01.svg)
*图 01-01：x86-64 LP64 下的字段自然对齐与填充剖面。有效载荷同为 15 B，乱序声明导致 17 B 内部与尾部空洞（53.1%），降序重排将结构体压缩至 16 B。*

### 1.2 尾部填充复用：POD 与非 POD 的生死界线

C++ 继承允许派生类复用基类末尾为了对齐而补出来的「尾部填充（tail padding）」，但并非所有基类都能复用。Itanium C++ ABI §2.4 [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 明确划了一条硬红线：如果基类是「C++03 定义的 POD 类型」（无私有/保护非静态成员、无用户声明构造函数、无虚函数、无基类等，Clang 中称 `isPODForPurposeOfLayout`），派生类不得把自己的字段塞进基类的尾部填充，而必须从 `sizeof(Base)` 处开始放置；只有当基类是非 POD 类时，派生类才能从 `dsize(Base)`（即 `Base` 的 `DataSize`）处紧挨着摆放自己的成员。

背后的原因极其朴素：在 C 和 C++03 遗留代码里，工程师习惯对 POD 对象执行 `std::memcpy(base_ptr, &other_base, sizeof(Base))` 或 `std::memset(base_ptr, 0, sizeof(Base))`。如果允许派生类把自己的字段塞进 `[dsize(Base), sizeof(Base))`，那么经由 `Base*` 指针执行一次合法的 `memcpy(..., sizeof(Base))` 就会把派生类的新增字段静默擦除。而非 POD 类型本来就不保证 `memcpy` 语义安全，因此 Itanium ABI 放开尾部填充复用以压缩内存。

在 Clang `clang/lib/AST/RecordLayoutBuilder.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp) 行 1275–1297 的 `ItaniumRecordLayoutBuilder::LayoutBase` 中，可以看到这一决策的直接落地：

```cpp
// clang/lib/AST/RecordLayoutBuilder.cpp (LLVM 23.1.8, 节选)
CharUnits Offset = getDataSize().alignTo(AlignTo);
...
setDataSize(Offset + Layout.getNonVirtualSize());
setSize(std::max(getSize(), getDataSize()));
```

其中当基类属于「POD for the purpose of layout」时，其 `NonVirtualSize` 与 `DataSize` 都被提前拉齐到完整的 `Size`（即 16 B），于是派生类被迫从偏移 16 开始，新增 3 个 `char` 后对齐为 24 B；而一旦给基类加上一个默认构造或把某个字段设为 `private` 使其脱离 C++03 POD，基类的 `DataSize` 停在 13 B，派生类的 3 个 `char` 正好塞满 [13..15]，总大小直接从 24 B 缩水至 16 B（省下 8 B）。GCC 的 `gcc/cp/class.cc` [[11]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/class.cc) 行 7065 `layout_class_type` 实现了完全对称的 `CLASSTYPE_SIZE` 与 `TYPE_SIZE_UNIT` 分离逻辑。

![Itanium ABI 只对非 POD 复用尾部填充，POD 与 C 结构体严禁踩踏](assets/01-object-model-vtable-itanium-abi/fig-02.svg)
*图 01-02：Base{i64, i32, char}（DataSize=13 B, Size=16 B）被继承并追加 3 个 char 字段时，POD、非 POD 与 `[[no_unique_address]]` 三种形态的偏移与 `memcpy` 安全边界对照。*

这也解释了一个经常令资深开发者困惑的「诡异现象」：仅仅把某个基类成员从 `public` 改成 `private`，或者给基类加了一个空析构函数，`sizeof(Derived)` 竟然变小了 8 字节。如果此时上游旧代码仍在对 `Base*` 做 `memcpy`，就会在没有任何编译警告的情况下触发数据踩踏。

---

## 2. EBO、`[[no_unique_address]]` 与跨 ABI 布局分叉

### 2.1 空类为何占 1 字节：`EmptySubobjectMap` 守卫地址唯一性

C++ 标准要求任意两个不同的完整对象（以及同一类型的两个不同子对象）必须拥有互不相同的内存地址。因此一个没有任何非静态成员的空类 `struct Empty {};` 在 `sizeof(Empty)` 上必须返回 1 而非 0——否则 `Empty arr[10]` 中所有元素的地址都会重叠，`&arr[0] == &arr[1]` 将直接打破指针算术与迭代器遍历模型 [[21]](https://en.cppreference.com/w/cpp/language/ebo)。

但在标准库和泛型容器里，无状态策略类（如 `std::allocator<T>`、`std::default_delete<T>`、`std::less<T>`、`std::hash<K>`）无处不在。如果把 `EmptyAlloc` 作为普通成员和 `uint64_t* ptr` 放进一个结构体，1 字节空成员加 7 字节对齐填充会把原本 8 字节的智能指针活活撑成 16 字节（直接翻倍）。

C++98 以来，标准库普遍通过「空基类优化（Empty Base Optimization, EBO）」规避这一开销：让包装类私密继承空策略类（如 libc++ 长期使用的 `__compressed_pair`），基类子对象允许与首个非静态数据成员共享偏移 0，从而让 `Pair<EmptyAlloc, uint64_t*>` 保持精确的 8 B。C++20 进一步引入标准属性 `[[no_unique_address]]` [[22]](https://en.cppreference.com/w/cpp/language/attributes/no_unique_address)，允许数据成员直接享受与空基类同等的零字节重叠及尾部填充复用，彻底告别晦涩的 EBO 模板样板代码（LLVM 23.1.8 的 libc++ 也已大量迁移至 `_LIBCPP_NO_UNIQUE_ADDRESS`）。

然而「零字节重叠」并非无条件放行。如果一个类里包含两个同类型的空基类或空成员（包括经嵌套间接包含），它们绝对不能落在同一偏移处。为此，Clang 在 `RecordLayoutBuilder.cpp` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp) 中维护了一张 `EmptySubobjectMap` 位图，专门追踪每一个偏移位置上已经安放了哪些空子对象类型：

1. 当尝试把一个空基类或 `[[no_unique_address]]` 成员放在偏移 0 时，先查 `EmptySubobjectMap::CanPlaceSubobjectAtOffset`。
2. 若偏移 0 上不存在同类型的空子对象（哪怕已有 3 个互不相同的空标签 `T1, T2, T3`），全部合法共享偏移 0，3 个空标签加一个 `uint64_t` 依然仅占 8 B（传统普通成员占 16 B）。
3. 一旦检测到同类型冲突，布局器立刻把该空子对象推到下一个无冲突偏移，宁可增加对象尺寸也绝不破坏地址唯一性。

![EmptySubobjectMap 守住同类型空子对象地址唯一性，跨 ABI 易在此分叉](assets/01-object-model-vtable-itanium-abi/fig-03.svg)
*图 01-03：Clang `ItaniumRecordLayoutBuilder` 对普通空成员、EBO 与 `[[no_unique_address]]` 的偏移决策树，以及同类型冲突时的退让机制。*

### 2.2 【公开事故】`[[no_unique_address]]` 的跨 ABI 静默分叉（LLVM `#49358` & `#136685`）

【公开事故】在实际跨平台 C++ 工程中，`[[no_unique_address]]` 曾连续暴露出两类极具杀伤力的 ABI 错位问题：

- 第一类是 Windows/MSVC ABI 的历史静默忽略：早在 2021 年（`llvm/llvm-project#49358` [[16]](https://github.com/llvm/llvm-project/issues/49358)），Clang 在 Windows MSVC 目标上尚未对齐 MSVC 的空成员布局规则，而 MSVC 自身为了维持二进制兼容，拒绝让标准语法 `[[no_unique_address]]` 改变结构体尺寸，转而要求开发者改写专有属性 `[[msvc::no_unique_address]]`。如果头文件里只写了标准 `[[no_unique_address]]`，同一份代码在 Linux Itanium ABI 下为 8 B，在 Windows MSVC 下却悄悄变成 16 B，极易导致跨平台网络协议或 FFI 共享内存结构错位。
- 第二类则更为隐蔽：即便在 2025 年同时标注了 `[[no_unique_address]] [[msvc::no_unique_address]]`，`llvm/llvm-project#136685` [[17]](https://github.com/llvm/llvm-project/issues/136685) 披露了一组极简复现：当 `struct S3 { [[no_unique_address]] [[msvc::no_unique_address]] S1 s1; };` 嵌套了空类型 `S1`，而外层 `ST1` 同时拥有 `S3 s1` 与普通成员 `S1 s2`（或同为 `no_unique_address` 的 `S1 s2`）时，Clang 与 MSVC 编译器对 `S1` 冲突偏移的判定结果竟然不一致。同一份带双属性的头文件分别用 `clang-cl` 和 `cl.exe` 编译后链接，不会报任何编译或链接错误，但在运行期按不同偏移读写字段就会直接内存踩踏。

这两起事故给出了清晰的工程红线：面向外部二进制接口（跨编译器 DSO、IPC 共享内存、FFI 边界）的公开结构体，必须用 `static_assert(sizeof(T) == ...)` 与 `static_assert(offsetof(T, field) == ...)` 锁死布局，且避免在跨 ABI 边界上叠加嵌套空类型与 `[[no_unique_address]]`。

---

## 3. 虚表内存布局、Address Point 与多继承 Thunk

### 3.1 为什么 `vptr` 不指向虚表的第 0 字节

只要一个类声明了至少一个虚函数或继承了动态类（Clang 中由 `RD->isDynamicClass()` 判定，`RecordLayoutBuilder.cpp:854,1052` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp)），Itanium ABI 就在对象偏移 0 处安插一个隐藏指针 `vptr`（64 位下占 8 B，若主基类已带 `vptr` 则直接复用，不再重复增加）：

```cpp
// clang/lib/AST/RecordLayoutBuilder.cpp:1052-1053 (LLVM 23.1.8)
} else if (RD->isDynamicClass()) {
  assert(DataSize == 0 && "Vtable pointer must be at offset zero!");
```

很多人误以为 `vptr` 指向虚表数组 `_ZTV...` 的起始地址。结合 `VTableComponent` 与 `VTableLayout` 定义（`clang/include/clang/AST/VTableBuilder.h` [[10]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/VTableBuilder.h)），翻开 `clang/lib/AST/VTableBuilder.cpp` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTableBuilder.cpp) 行 1685–1725 的 `ItaniumVTableBuilder::LayoutPrimaryAndSecondaryVTables` 源码，真相一目了然：

```cpp
// clang/lib/AST/VTableBuilder.cpp:1705-1725 (LLVM 23.1.8, 节选)
// 1. 先放 vcall / vbase 偏移（仅虚继承存在）
Components.append(Builder.components_begin(), Builder.components_end());
// 2. 再放 offset-to-top（从当前子对象到完整对象起始地址的偏移）
CharUnits OffsetToTop = MostDerivedClassOffset - OffsetInLayoutClass;
Components.push_back(VTableComponent::MakeOffsetToTop(OffsetToTop));
// 3. 再放 RTTI type_info 指针（除非 -fno-rtti）
if (!Context.getLangOpts().OmitVTableRTTI)
  Components.push_back(VTableComponent::MakeRTTI(MostDerivedClass));
// 4. Address Point 落在第一个虚函数槽位。
uint64_t AddressPoint = Components.size();
// 5. 随后依次填入虚函数指针（含 D1 完整析构、D0 删除析构等）
AddMethods(Base, OffsetInLayoutClass, ...);
```

也就是说，`vptr` 指向的是虚表内部的 Address Point（经典单继承下是 `&_ZTV7Derived[2]`）。热路径虚函数调用 `p->f()` 只需直接从 `vptr + slot_offset` 读取函数地址（对于第 0 个虚函数甚至零偏移 `*(vptr)`），完全省去跳过元数据的加法；而低频操作如 `dynamic_cast`、`typeid` 或 `::delete` 调整完整对象地址时，再向负方向读取 `vptr - 8`（RTTI `type_info*`）和 `vptr - 16`（`offset_to_top`）。

此外，Itanium ABI 为每个虚析构函数生成两个虚表槽位（`clang/lib/CodeGen/ItaniumCXXABI.cpp` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp)）：

- `D1`（Complete Object Destructor）：销毁对象本身及所有非虚与虚基类，不释放堆内存，供栈对象离开作用域或 `p->~Base()` 显式析构使用。
- `D0`（Deleting Destructor）：先完成完整析构，再调用对应的 `operator delete` 释放堆内存，供 `delete base_ptr` 在运行期通过虚分发找到真实动态类型的自定义 `operator delete` 与真实完整对象大小（C++14 sized deallocation）。
- 另有 `D2`（Base Object Destructor，不进虚表，供派生类析构链静态调用，跳过虚基类以免重复析构）。同理，构造函数分为 `C1`（完整对象构造）与 `C2`（基类子对象构造）。

![Itanium vptr 指向虚表 Address Point，负偏移存 RTTI 与 offset-to-top](assets/01-object-model-vtable-itanium-abi/fig-04.svg)
*图 01-04：经典 64 位 Itanium 虚表（`.data.rel.ro`）与 32 位相对虚表（`.rodata`）的内存布局对照，注意负偏移 `offset_to_top` 从 `vptr - 16`（i64）变为 `vptr - 8`（i32）。*

### 3.2 多继承、次虚表与 Non-virtual Thunk

单继承只需 1 个 `vptr`（如 `Base A{vptr, int64} = 16 B`，`Derived B : A {int64} = 24 B`，主基类 `A` 与 `B` 共享偏移 0 的 `vptr`）。但一旦发生多继承：

```cpp
struct A1 { virtual ~A1(); virtual void f(); int64_t a1; }; // 16 B
struct A2 { virtual ~A2(); virtual void g(); int64_t a2; }; // 16 B
struct M : A1, A2 {
    void f() override;
    void g() override;
    int64_t m;
}; // 40 B: A1@0 (含主 vptr), A2@16 (含次 vptr), m@32
```

当调用方持有次基类指针 `A2* p = &m;` 时，编译器做静态指针调整，令 `p` 指向 `&m + 16`。如果此时调用 `p->g()`，目标函数 `M::g(M* this)` 期望收到的 `this` 却是完整对象首地址 `&m`（而不是 `&m + 16`），否则 `M::g` 访问 `this->m` 就会越界 16 字节。

Itanium ABI 的解法极其优雅：在 `M` 的整张虚表组（VTable Group）里，紧跟主虚表（`M-in-A1`，`offset_to_top = 0`）之后拼接一张次虚表（`M-in-A2`，`offset_to_top = -16`），让 `M` 对象内偏移 +16 处的第二个 `vptr` 指向次虚表的 Address Point。次虚表里 `g()` 槽位填的不是 `M::g` 本体，而是一段由 `ItaniumVTableBuilder::AddThunk`（`VTableBuilder.cpp:1068,1288` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTableBuilder.cpp)）生成的微型桩函数——Non-virtual Thunk（Itanium 修饰名规则见 GCC `gcc/cp/mangle.cc` [[12]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/mangle.cc)，此处为 `_ZThn16_N1M1gEv`，其中 `Thn16` 意为 Non-virtual Thunk，负偏移 16）。在 x86-64 上，这段 Thunk 只有两条指令：

```asm
_ZThn16_N1M1gEv:
    sub    rdi, 16       ; 把 this 从 A2* 回调 16 字节至 M*
    jmp    _ZN1M1gEv     ; 零栈帧尾跳转至 M::g 本体
```

既不压栈也不破坏返回地址，多一次无条件直跳对现代分支预测器几乎透明。若方法还带有协变返回类型（Covariant Return Type），编译器还会生成返回调整 Thunk（`ComputeReturnAdjustment`，`VTableBuilder.cpp:1219`），对返回值指针同样做一次静态或虚基偏移校正。

![多继承经次虚表与非虚拟 Thunk 用单条 sub 指令修正 this 指针](assets/01-object-model-vtable-itanium-abi/fig-05.svg)
*图 01-05：经次基类指针 `A2*` 调用覆写虚函数 `M::g()` 时，次虚表、Non-virtual Thunk（`_ZThn16_N1M1gEv`）与目标函数之间的调用控制流。*

---

## 4. 菱形虚继承：`vbase_offset`、`vcall_offset` 与 VTT 构造虚表

当两个中间基类虚继承自同一个公共基类时（经典的菱形继承，如 `std::iostream` 同时继承 `std::istream` 与 `std::ostream`，二者均虚继承 `std::ios`），完整对象里只能存在唯一一份共享虚基类子对象 `A`：

```cpp
struct A { virtual ~A(); virtual void h(); int64_t a; };         // 16 B
struct Left  : virtual A { virtual void lfn(); int64_t l; };     // 非虚部分 16 B
struct Right : virtual A { virtual void rfn(); int64_t r; };     // 非虚部分 16 B
struct Bottom : Left, Right { void h() override; int64_t d; };   // 总计 56 B
```

根据 `calc/01.py` 与 Itanium ABI 布局规则，`Bottom` 的 56 字节排布如下：

- `+0..+15`：`Left` 非虚子对象（含主 `vptr` 与 `Left::l`）
- `+16..+31`：`Right` 非虚子对象（含次 `vptr` 与 `Right::r`）
- `+32..+39`：`Bottom::d`
- `+40..+55`：共享虚基类 `A`（含第 3 个 `vptr` 与 `A::a`）

这里立刻冒出两个编译期无法静态固定的难题：

1. 运行期定位虚基类：在单独编译 `Left::lfn()` 时，编译器根本不知道当前 `Left*` 是独立对象（此时 `A` 在 +16），还是镶嵌在 `Bottom` 里（此时 `A` 在 +40）。解决办法是在虚表 Address Point 之前插入负偏移槽位 `vbase_offset`（`VTableBuilder.cpp:2001` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTableBuilder.cpp)）：访问虚基类成员时，先从 `*vptr` 向上查出 `vbase_offset`（在 `Bottom` 里为 +40），再加到 `this` 上，多出一次指针解引用开销。
2. 虚调用的动态 `this` 调整：如果经由 `A*` 调用被 `Bottom` 覆写的 `h()`，由于 `A` 到不同最终派生类的距离在编译期不定，虚基类的虚表前还要安放 `vcall_offset`（`VTableBuilder.cpp:1995`），由 Virtual Thunk（修饰名 `_ZTv0_n...`）在运行期从虚表负偏移读出调整量再修正 `this`。

更精巧的问题发生在构造与析构期间。C++ 标准规定：在执行 `Left` 的构造函数体时，当前对象的动态类型必须是 `Left`（而非尚未构造的 `Bottom`），此时若 `Left` 构造函数内调用虚函数 `h()`，绝不能派发到 `Bottom::h()`（否则会访问未初始化的 `Bottom::d`）；但同时，`Left` 构造函数里访问虚基类 `A` 的偏移却又必须是 `Bottom` 中的实际偏移 +40（而非独立 `Left` 对象中的 +16）。

为了同时满足「虚函数派发像 `Left`，虚基偏移却像 `Bottom`」，Itanium ABI 发明了 VTT（Virtual Table Table，构造虚表表） 与「施工虚表（Construction VTable）」，完整实现在 `clang/lib/AST/VTTBuilder.cpp` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTTBuilder.cpp) 行 30–174（`LayoutVTT`、`LayoutSecondaryVTTs`、`LayoutSecondaryVirtualPointers`、`LayoutVirtualVTTs`）：

1. 完整对象构造函数 `Bottom::Bottom`（`C1`）首先调用共享虚基类 `A` 的基类构造（`C2`）。
2. 接着调用 `Left::Left`（`C2`）并把指向 `Bottom` VTT 中 `Left` 子条目的隐式指针作为隐藏参数传进去；`Left(C2)` 用该 VTT 里的施工虚表（`Left-in-Bottom` Construction VTable）初始化 `Left` 与 `A` 的 `vptr`——其虚函数表项指向 `Left`，但 `vbase_offset` 却写死为 +40。
3. 同理调用 `Right::Right`（`C2`）并传入 `Right` 子 VTT（构造与析构期的 `vptr` 覆写及 VTT 传参由 `clang/lib/CodeGen/CGClass.cpp` [[7]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGClass.cpp) 统一发射）。
4. 最后回到 `Bottom(C1)` 函数体，把全部 3 个 `vptr` 正式覆写为 `Bottom` 的最终主虚表、次虚表与虚基虚表。析构期间则按严格逆序重放 VTT 切换。

![菱形虚继承插入 3 个 vptr，构造期按 VTT 依次切换过渡虚表](assets/01-object-model-vtable-itanium-abi/fig-06.svg)
*图 01-06：菱形虚继承 `Bottom` 的 56 B 对象内存布局（3 个 `vptr`）与 `VTTBuilder` 生成的四类 VTT 构造虚表索引。*

工程启示非常明确：虚继承不仅把对象尺寸从 24 B/40 B 膨胀到 56 B 并引入每次访问虚基类必经的内存间接寻址，还会成倍放大二进制中的施工虚表与 VTT 体积；除非真的需要 `iostream` 这类历史菱形接口共享状态，现代 C++ 应优先采用纯抽象接口（无数据成员多继承）或组合替代虚继承。

---

## 5. Key Function、弱虚表与 32 位 Relative VTables

### 5.1 Key Function 如何决定 `_ZTV` 归属哪个 `.o`

多态类通常定义在头文件中，被成百上千个 `.cpp` 编译单元（TU）包含。编译器面临一个经典链接难题：虚表 `_ZTV...` 和 RTTI `_ZTI...` 到底该在哪个 `.o` 文件里发射？

Itanium C++ ABI §5.2.3 [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 引入了 Key Function（关键函数） 规则：一个多态类的 Key Function，是其类定义中声明的第一个非纯虚、非内联的虚成员函数（Clang 实现在 `clang/lib/AST/RecordLayoutBuilder.cpp:3478` 的 `ASTContext::getCurrentKeyFunction` [[2]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp)，GCC 则由 `gcc/cp/class.cc` `determine_key_method` [[11]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/class.cc) 实现）。

- 存在 Key Function：编译器只在定义该 Key Function 的那唯一一个 `.o` 文件中发射强符号虚表与 RTTI，其他所有包含头文件的 TU 只发射外部引用。这不仅大幅缩小 `.o` 体积，也省去链接器海量的 COMDAT 合并耗时——这正是 LLVM 编码规范 [[24]](https://llvm.org/docs/CodingStandards.html) 强制要求「为头文件中的多态基类在 `.cpp` 里放置一个 out-of-line 虚方法锚点（Virtual Method Anchor）」并配合 `-Wweak-vtables` 检查的根本原因。
- 没有 Key Function（例如所有虚函数都内联在头文件里、全是纯虚函数、或者是类模板）：编译器被迫退回到 GCC 文档所称的「模糊链接（Vague Linkage）」[[20]](https://gcc.gnu.org/onlinedocs/gcc/Vague-Linkage.html)，在每一个实例化或引用该类的 `.o` 里都生成一份带 COMDAT 组的弱符号虚表，最后留给链接器去重丢弃。

![Key Function 决定虚表归属哪个目标文件，隐藏可见性极易触发链接失败](assets/01-object-model-vtable-itanium-abi/fig-07.svg)
*图 01-07：`ASTContext::getCurrentKeyFunction` 在编译期决定虚表发射位置与符号可见性的决策路径。*

### 5.2 【公开事故】`-fvisibility=hidden` 叠加 Key Function 触发的跨 DSO 虚表丢失（LLVM `#74721`）

【公开事故】在实际发布共享库（`.so` / `.dylib`）时，工程团队为了缩减动态符号表并加速符号解析，普遍在编译参数里开启 `-fvisibility=hidden`，再对需要导出的 API 标注 `__attribute__((visibility("default")))`。

`llvm/llvm-project#74721` [[18]](https://github.com/llvm/llvm-project/issues/74721) 记录了一个极其典型的真实踩坑现场：开发者在 `liba.h` 里定义了 `Derived : public Base`，其中只有覆写的 Key Function `EXPORT void bsf() override;` 标注了 `visibility("default")`，而 `class Derived` 本身未加 `EXPORT`，`liba.cpp` 实现了 `Derived::bsf()`。按直觉来看，唯一需要的符号明明已经导出了，但外部 `main.cpp` 在构造 `Derived` 并链接 `liba.so` 时，链接器直接报错 `undefined reference to 'vtable for Derived'`。

根因就在 Key Function 与符号可见性的耦合：由于 `Derived::bsf()` 是 Key Function，`_ZTV7Derived` 只在 `liba.cpp` 里发射；但虚表的符号可见性继承自类声明 `class Derived`（此时受 `-fvisibility=hidden` 控制为 `hidden`），而不是继承自 Key Function 的可见性。结果 `liba.so` 的动态符号表里导出了 `_ZN7Derived3bsfEv`，却把 `_ZTV7Derived` 藏在了库内，调用方一旦尝试构造或派生 `Derived` 立刻链接失败。正确解法是把 `EXPORT`（`visibility("default")`）标在类声明本身上，或在只需要导出个别函数且不暴露跨库构造时，使用工厂函数返回 `Base*` 接口指针。

### 5.3 经典 64 位虚表的 RELRO 脏页痛点与 32 位 Relative VTables

在现代带 ASLR 的位置无关代码（PIC / PIE）可执行文件与共享库里，经典 64 位 Itanium 虚表藏着一笔常被忽视的内存税：虚表里的每一项（RTTI 指针、以及每个虚函数槽位）都是 64 位绝对虚拟地址。加载器在启动进程时无法预先知道共享库的基址，因此：

1. 经典虚表无法放入只读的 `.rodata` 段，只能放入 `.data.rel.ro` 段（启动期可写，完成动态重定位后再由 `ld.so` 调 `mprotect` 锁为只读）。
2. 每张虚表的每个指针槽位都必须在 `.rela.dyn` 里配一条 24 字节的 `Elf64_Rela` 重定位记录。
3. 进程启动时 `ld.so` 逐条改写 `.data.rel.ro`，导致这些物理页全部触发写时复制（Copy-on-Write）变成各进程私有的脏页（Dirty Pages），既拖慢冷启动，又无法在多进程（如浏览器渲染进程、微服务多 Worker）之间共享物理内存。

为了根治这笔开销，Clang 引入了实验性 32 位相对虚表 ABI（`-fexperimental-relative-c++-abi-vtables`，由 Fuchsia 与 LLVM 社区共同推进，代码散布于 `clang/lib/CodeGen/CGVTables.cpp` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGVTables.cpp) 与 `ItaniumCXXABI.cpp` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp)）：把虚表里的 `offset_to_top`、RTTI 代理和所有虚函数项全部改存为相对于虚表 Address Point 自身的 32 位有符号 PC 相对偏移（`i32`），调用时做一次 `vptr + *(int32_t*)(vptr + slot)` 即可还原目标函数地址。

【示意】按一个中等规模 C++ 客户端或微服务二进制含 10,000 个多态类、平均每类 12 个虚函数槽（加 2 个头槽共 14 槽）用 `calc/01.py` 实算对比：

- 经典 64 位 Itanium ABI：每类虚表 `14 × 8 = 112 B`（进 `.data.rel.ro`），配 13 条动态重定位 `13 × 24 = 312 B`（进 `.rela.dyn`），合计 4,140.6 KiB 二进制空间，且单进程启动即产生 1,093.8 KiB 不可跨进程共享的 RELRO 脏页。
- 相对 32 位 Relative VTables：每类虚表仅 `14 × 4 = 56 B`（直接进纯只读 `.rodata`），动态重定位 0 条，总磁盘占用锐减至 546.9 KiB（直降 86.8%），启动期 CoW 脏页彻底清零为 0 KiB。

![相对 32 位虚表减少 86.8% 二进制体积并彻底清零 RELRO 脏页](assets/01-object-model-vtable-itanium-abi/fig-08.svg)
*图 01-08：10,000 个多态类（均 12 虚槽）在经典 64 位 Itanium ABI 与 32 位 Relative VTables 下的二进制体积、`.rela.dyn` 与启动期脏页实算对比。*

### 5.4 【公开事故】Relative VTables 的负偏移步长错读缺陷（LLVM `#241261` & `#235376`）

【公开事故】把虚表槽宽从 64 位腰斩成 32 位，改变了整个代码生成后端对负偏移的隐含假设——这在 2026 年底依然在 Clang 上游暴露了真实的误编译缺陷：

- `llvm/llvm-project#241261`（2026-11-11 [[19]](https://github.com/llvm/llvm-project/issues/241261)）披露：启用 `-fexperimental-relative-c++-abi-vtables` 后，对多态对象执行全局 `::delete p`（按 C++ 标准 `[expr.delete]/7` 需先读 `offset-to-top` 算出完整对象首地址再传给 `operator delete`）时，CodeGen 仍按经典 64 位布局去读 `vptr - 16` 处的 `i64`——但在相对虚表布局里，`offset-to-top` 实际上是位于 `vptr - 8` 的 `i32`。结果 `-O0` 下 `::delete` 拿到垃圾偏移把错误地址传给 `operator delete` 直接破坏堆，而 `-O3` 又因越界加载被优化折叠出完全不同的行为。
- 几乎同期，`llvm/llvm-project#235376`（2026-10-25 [[23]](https://github.com/llvm/llvm-project/issues/235376)）报告在相对虚表叠加虚拟函数消除（VFE）时，经成员函数指针发起虚调用也会触发误编译。

这两起上游缺陷提醒我们：开启任何非默认 C++ ABI 选项（如相对虚表）时，不仅必须保证整个依赖树（含标准库 `libc++`/`libc++abi`）全链同编、且单个 ELF 镜像代码段跨度不超过 ±2 GiB，更必须在目标优化级别（`-O0` 与 `-O2/-O3`）下跑通完整的全局 `::delete`、多继承指针转换与成员函数指针回归测试。

---

## 6. 演进全景：从 Cfront 虚表到 `final` 与全程序去虚化

把四十年拉成一条轴线，C++ 对象模型与 ABI 的每一次演进，本质上都是在「严守二进制兼容」与「压缩空间/间接跳转开销」之间走钢丝：

1. 1983–1998（Cfront → C++98）：Bjarne Stroustrup 在 Cfront 里确立了「每对象单 `vptr` + 每类虚表 + 静态偏移多继承」模型，让 C++ 在没有运行期反射字典的情况下实现了接近 C 函数指针的多态性能；代价是早期各编译器 ABI 割裂。
2. 2001（Itanium C++ ABI 定型）：最初为 Intel Itanium 制定的规范 [[1]](https://itanium-cxx-abi.github.io/cxx-abi/abi.html) 凭借极其严谨的 `dsize` 尾填复用、Key Function、VTT 与 `_Z` 修饰名设计，意外成为 Linux/macOS/BSD 跨 x86-64、ARM64、RISC-V 的事实标准，锁定了二十五年的二进制底座。
3. 2011–2020（`final` 与 `[[no_unique_address]]`）：C++11 引入 `final` 关键字，让编译器在单 TU 内即可把标记 `final` 的类或虚方法直接静态去虚化并内联；C++20 则用 `[[no_unique_address]]` 把 EBO 从继承技巧提升为语言级成员布局能力。
4. 2020–2026（Relative VTables、WPD 与 SampleFDO 虚表画像）：面向云原生与移动端超大单体二进制，LLVM 引入了 Type Metadata [[15]](https://llvm.org/docs/TypeMetadata.html) 驱动的 LTO 全程序去虚化（`-fwhole-program-vtables` + `-fvirtual-function-elimination`）、32 位相对虚表 ABI，以及 LLVM 23 中持续完善的基于真实线上采样的虚表类型画像（SampleFDO vtable profiling），在不打破源码抽象的前提下把热路径虚调用转化为条件直调甚至彻底内联。

![C++ 对象模型四十年演进：从 Cfront 虚表到相对虚表与全程序去虚化](assets/01-object-model-vtable-itanium-abi/fig-09.svg)
*图 01-09：1983 至 2026 年 C++ 对象模型与虚表机制的四阶段演进脉络与每一代的新增痛点。*

---

## 7. 排障与调优清单（Runbook）

以下 12 条操作清单覆盖对象布局审计、ABI 兼容性锁死、虚表符号排障与去虚化调优，全部可直接在 Clang 23 / GCC 16 工具链下执行：

- [ ] 导出一手对象布局：使用 `clang++ -cc1 -fdump-record-layouts foo.cpp`（或 `-Xclang -fdump-record-layouts`）直接打印 Clang 计算出的每个类的 `Size`、`DataSize`、`Alignment`、所有字段与基类字节偏移及空洞位置。
- [ ] 导出完整虚表与 VTT 布局：使用 `clang++ -Xclang -fdump-vtable-layouts -emit-llvm -c foo.cpp`（GCC 可用 `-fdump-lang-class`）核查主虚表、次虚表、`offset_to_top`、`vbase_offset`、`vcall_offset` 与 VTT 条目，一眼定位多继承与虚继承隐性开销。
- [ ] 批量扫描结构体 Padding 浪费：在 CI 中对核心数据面头文件开启 `-Wpadded` 或使用 `pahole`（来自 `dwarves` 工具集）解析带 DWARF 信息的 `.o`/可执行文件，按总浪费字节排序高频结构体并按对齐值降序重排字段。
- [ ] 锁死跨边界结构体 ABI：凡涉及跨 DSO、IPC 共享内存、磁盘持久化或 C FFI 的结构体，强制补充 `static_assert(sizeof(T) == ...)`、`static_assert(alignof(T) == ...)` 与逐字段 `static_assert(offsetof(T, f) == ...)`，并在 x86-64/ARM64/Windows CI 矩阵上同步校验。
- [ ] 严禁对非 POD 基类指针做 `memcpy` / `memset`：通过 `static_assert(std::is_trivially_copyable_v<T> && std::is_standard_layout_v<T>)` 守护所有底层字节拷贝工具函数，防止触碰 Itanium ABI 尾部填充复用区而静默覆写派生类成员。
- [ ] 跨平台谨慎叠加 `[[no_unique_address]]`：涉及 Windows MSVC ABI 与 Linux Itanium ABI 互通的公开结构体，避免嵌套同类型空成员并同时使用双属性（防范 LLVM `#136685`）；在单 ABI 内部则优先用 `[[no_unique_address]]` 替代晦涩的手写 EBO。
- [ ] 消除头文件弱虚表膨胀：在大型工程中启用 `-Wweak-vtables`（Clang），遵循 LLVM Coding Standards [[24]](https://llvm.org/docs/CodingStandards.html) 为每个非模板多态基类在对应的 `.cpp` 文件里提供至少一个 out-of-line 虚方法锚点（Key Function），避免所有 TU 重复发射 COMDAT 虚表。
- [ ] 修复 `-fvisibility=hidden` 下的 `undefined reference to vtable`：遇到跨共享库丢失 `_ZTV` / `_ZTI` 符号时，立刻用 `nm -CD libfoo.so | grep 'vtable for'` 与 `readelf -Ws` 核查符号可见性，把 `visibility("default")` 标在类声明本身而非仅标在 Key Function 上（避免踩中 LLVM `#74721`）。
- [ ] 杜绝不必要的多重虚继承：审查 `fdump-record-layouts` 输出中含 3 个以上 `vptr` 或出现 `VTT` 符号的热路径类；除必须共享基类状态的特殊层次外，优先改用无状态纯虚接口或组合模式消除 `vbase_offset` 间接寻址。
- [ ] 用 `final` 与 `-fwhole-program-vtables` 解锁去虚化：对不再被继承的叶子实现类或热路径覆写方法标注 `final`；全仓开启 ThinLTO 时评估叠加 `-fwhole-program-vtables`（配合 `-fvisibility=hidden`，详见 Clang 用户手册 [[13]](https://clang.llvm.org/docs/UsersManual.html) 与命令行参考 [[14]](https://clang.llvm.org/docs/ClangCommandLineReference.html)）与 PGO/SampleFDO，让 LLVM 自动把单目标虚调用降级为直接调用并内联。
- [ ] 量化二进制 `.data.rel.ro` 启动脏页税：用 `readelf -S binary` 查看 `.data.rel.ro` 与 `.rela.dyn` 大小，结合 `smaps_rollup` 观察多进程 `Private_Dirty` 页占比；若服务属于高频多进程拉起架构且可控全工具链同编，再按严格回归门禁评估 `-fexperimental-relative-c++-abi-vtables`（重点覆盖 `-O0`/`-O3` 下的 `::delete` 与成员函数指针测试，规避 LLVM `#241261`/`#235376`）。
- [ ] 反修饰与符号溯源：日常排查链接与崩溃堆栈中的 Itanium ABI 符号（如 `_ZTV` 虚表、`_ZTI` typeinfo、`_ZTT` VTT、`_ZThn16_` 非虚 Thunk、`_ZTv` 虚 Thunk、`C1/C2/D0/D1/D2` 构造析构变体）时，统一使用 `llvm-cxxfilt` 或 `c++filt -n` 还原完整签名并核对目标 `.o` 归属。

---

## 参考文献

[1] Itanium C++ ABI Specification — Data Layout (§2.4), Virtual Table Layout (§2.5), VTT (§2.6) & Key Function (§5.2.3). [https://itanium-cxx-abi.github.io/cxx-abi/abi.html](https://itanium-cxx-abi.github.io/cxx-abi/abi.html)

[2] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/RecordLayoutBuilder.cpp` (`ItaniumRecordLayoutBuilder`, `DataSize`, `EmptySubobjectMap`, `getCurrentKeyFunction`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/RecordLayoutBuilder.cpp)

[3] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/VTableBuilder.cpp` (`ItaniumVTableBuilder`, `AddThunk`, `ComputeThisAdjustment`, `LayoutPrimaryAndSecondaryVTables`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTableBuilder.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTableBuilder.cpp)

[4] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/VTTBuilder.cpp` (`VTTBuilder`, `LayoutSecondaryVTTs`, `LayoutVirtualVTTs`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTTBuilder.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/VTTBuilder.cpp)

[5] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/ItaniumCXXABI.cpp` (Destructor variants `D0/D1/D2`, Key Function & ABI CodeGen). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/ItaniumCXXABI.cpp)

[6] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/CGVTables.cpp` (VTable emission, Relative VTables & Thunk CodeGen). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGVTables.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGVTables.cpp)

[7] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/CodeGen/CGClass.cpp` (Constructor/Destructor VTable pointer initialization & VTT passing). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGClass.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/CodeGen/CGClass.cpp)

[8] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/AST/ASTContext.cpp` (Record layout caching & ABI query hooks). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ASTContext.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/AST/ASTContext.cpp)

[9] LLVM Project (`llvmorg-23.1.8`) — `clang/include/clang/AST/RecordLayout.h` (`ASTRecordLayout` structure & accessors). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/RecordLayout.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/RecordLayout.h)

[10] LLVM Project (`llvmorg-23.1.8`) — `clang/include/clang/AST/VTableBuilder.h` (`VTableComponent`, `VTableLayout` definitions). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/VTableBuilder.h](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/include/clang/AST/VTableBuilder.h)

[11] GCC (`releases/gcc-16.2.0`) — `gcc/cp/class.cc` (`layout_class_type`, `finish_vtbls`, `build_vtbl_initializer`). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/class.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/class.cc)

[12] GCC (`releases/gcc-16.2.0`) — `gcc/cp/mangle.cc` (Itanium ABI symbol mangling for `_ZTV`/`_ZTT`/`_ZTh`/`_ZTv`). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/mangle.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/mangle.cc)

[13] Clang Compiler User's Manual — Whole-Program Devirtualization & Visibility Controls. [https://clang.llvm.org/docs/UsersManual.html](https://clang.llvm.org/docs/UsersManual.html)

[14] Clang Command Line Reference — `-fexperimental-relative-c++-abi-vtables`, `-Wweak-vtables`, `-Wpadded`. [https://clang.llvm.org/docs/ClangCommandLineReference.html](https://clang.llvm.org/docs/ClangCommandLineReference.html)

[15] LLVM Language & IR Documentation — Type Metadata for Whole-Program Devirtualization & VFE. [https://llvm.org/docs/TypeMetadata.html](https://llvm.org/docs/TypeMetadata.html)

[16] LLVM Issue `#49358` — Missing `[[no_unique_address]]` support on Windows (2021). [https://github.com/llvm/llvm-project/issues/49358](https://github.com/llvm/llvm-project/issues/49358)

[17] LLVM Issue `#136685` — `[[msvc::no_unique_address]]` differs in layout from MSVC ABI (2025). [https://github.com/llvm/llvm-project/issues/136685](https://github.com/llvm/llvm-project/issues/136685)

[18] LLVM Issue `#74721` — `undefined reference to 'vtable for Derived'` for exported key function under hidden visibility (2023). [https://github.com/llvm/llvm-project/issues/74721](https://github.com/llvm/llvm-project/issues/74721)

[19] LLVM Issue `#241261` — `[clang][CodeGen] Relative vtables: ::delete reads offset-to-top with the classic layout` (2026). [https://github.com/llvm/llvm-project/issues/241261](https://github.com/llvm/llvm-project/issues/241261)

[20] GCC Online Documentation — Vague Linkage & COMDAT VTable Emission. [https://gcc.gnu.org/onlinedocs/gcc/Vague-Linkage.html](https://gcc.gnu.org/onlinedocs/gcc/Vague-Linkage.html)

[21] cppreference — Empty Base Optimization (EBO). [https://en.cppreference.com/w/cpp/language/ebo](https://en.cppreference.com/w/cpp/language/ebo)

[22] cppreference — C++20 Attribute `[[no_unique_address]]`. [https://en.cppreference.com/w/cpp/language/attributes/no_unique_address](https://en.cppreference.com/w/cpp/language/attributes/no_unique_address)

[23] LLVM Issue `#235376` — `[Clang][CodeGen] VFE miscompiles virtual member-function pointer calls with relative vtables` (2026). [https://github.com/llvm/llvm-project/issues/235376](https://github.com/llvm/llvm-project/issues/235376)

[24] LLVM Coding Standards — Provide a Virtual Method Anchor for Classes in Headers. [https://llvm.org/docs/CodingStandards.html](https://llvm.org/docs/CodingStandards.html)

---

[目录](./README.md) · [下一篇：CPP-02 值类别、移动语义、NRVO 与强制拷贝省略 →](./02-value-categories-move-copy-elision-rvo.md)
