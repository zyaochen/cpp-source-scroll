# CPP-05｜模板、元编程、概念与编译期计算｜两阶段查找、ADL、重载决议与隐式实例化膨胀

> **一句话**：C++ 模板并非简单的文本宏替换，而是 Clang 与 GCC 前端按「两阶段名称查找（定义点绑定非依赖名 + 实例化点补做 ADL）」、四步重载决议漏斗与惰性 `PendingInstantiations` 队列精密编排出的图灵完备类型机器；写错依赖基类成员访问、放任无界全局 ADL 污染重载集，或任由重型模板在 500 个编译单元里重复发射 99.8% 被链接器丢弃的 COMDAT 副本，就会把报错放大成数千行天书并把全仓构建与 I-Cache 彻底拖垮。
>
> 🎯 **适用读者**：写过泛型容器与模板库，却在模板派生类里访问基类成员报找不到标识符、被意外的 ADL 重载劫持坑惨、被转发引用构造函数抢走拷贝构造，或面对动辄十数分钟的模板编译耗时与膨胀 `.o` 体积束手无策的 C++ 工程师。

## 导读

在 C++ 的全部语言机制里，模板与名称查找的交互是最容易让开发者产生「编译器和我作对」错觉的模块。明明基类里定义了成员函数 `init()`，写成类模板继承 `Base<T>` 后在派生类里直接调 `init()` 却报未声明；明明只写了一句 `swap(a, b)`，标准库容器却可能意外跳进了某个毫无关系的命名空间；明明同一个 `std::vector<MyStruct>` 只在最终二进制里保留一份代码，编译 500 个 `.cpp` 时却足足重复生成并丢弃了 499 份机器码与 1.3 GiB 调试信息。

本篇锚定 Clang/LLVM 23.1.8（`clang/lib/Sema/SemaLookup.cpp`、`SemaOverload.cpp`、`SemaTemplate.cpp`、`SemaTemplateInstantiateDecl.cpp`）与 GCC 16.2.0（`gcc/cp/name-lookup.cc`、`gcc/cp/pt.cc`），沿着编译前端执行顺序拆解四条硬核脉络：

1. 两阶段名称查找（Two-Phase Name Lookup）：拆解模板定义点（POD）如何锁死非依赖名、实例化点（POI）如何通过 `TreeTransform` 替换模板实参并追加非限定 ADL，以及为何访问依赖基类成员必须加 `this->`。
2. 实参依赖查找（ADL）、Hidden Friend 与 C++20 Niebloid：剖析 `SemaLookup.cpp:3316` `FindAssociatedClassesAndNamespaces` 的关联集合构造，对比全局自由函数（120 个候选）与类内 Hidden Friend（1 个候选），并复盘三起 Clang 23.x 真实上游 ADL 缺陷（LLVM `#242618`、`#248643`、`#255045`）。
3. 重载决议四步漏斗：拆解候选收集、模板实参推导、可行性裁剪与隐式转换序列偏序，解释为何转发引用构造函数 `template<class T> Foo(T&&)` 会频频抢走非 `const` 拷贝构造。
4. 惰性成员实例化、ODR 陷阱与编译膨胀量化治理：追踪 `SemaTemplateInstantiateDecl.cpp:7256` `PerformPendingInstantiations`，实算 500 个 TU 重复发射 175.8 MiB COMDAT `.text` 与 1,367.2 MiB DWARF 的浪费账单，并给出 `extern template`、类型擦除核心拆分与 `if constexpr` 治理决策树。

---

## 1. 两阶段名称查找：定义点与实例化点的职责边界

### 1.1 为什么模板不能等到实例化才查名字

早期 MSVC 曾采用类似「延迟文本展开」的单阶段模板解析，直到实例化时才做完整名称查找与语法检查。这种偷懒做法带来两个严重后果：其一，模板定义本身即便存在低级拼写错误，只要没人实例化就不会报错；其二，调用方在实例化点之前随便声明一个同名函数或全局变量，就会暗中劫持模板内部原本想调用的辅助函数，彻底破坏模块化封装。

ISO C++ 标准因此确立了两阶段名称查找（Two-Phase Name Lookup [[1]](https://en.cppreference.com/w/cpp/language/two-phase_lookup)），Clang 在 `SemaTemplate.cpp` [[4]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplate.cpp) 与 `SemaTemplateInstantiate.cpp` [[5]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiate.cpp) 中将其严格拆分为两个独立阶段：

- 第一阶段（定义点，Point of Definition, POD）：编译器解析模板定义本身时，立刻把模板里出现的所有名字分为「非依赖名（non-dependent name，含义不依赖任何模板参数）」与「依赖名（dependent name，依赖模板参数 `T`）」。所有非依赖名当场完成普通名称查找并锁死目标声明，哪怕实例化点之后出现了更匹配的同名重载也绝不回头重查；同时完成完整语法解析，这也是为何依赖类型名前必须显式标注 `typename T::value_type`、依赖成员模板调用前必须写 `x.template foo<int>()`（消除 `<` 被解析为小于号的语法歧义）。
- 第二阶段（实例化点，Point of Instantiation, POI）：当模板以具体类型参数实例化时，Clang 通过 `TreeTransform` 替换模板形参并重建具体 AST；此时只对非限定的依赖函数调用执行实参依赖查找（ADL），并与第一阶段在定义点看到的普通查找结果合并后进入重载决议。

![模板两阶段查找把非依赖名锁死在定义点，把依赖名推迟到实例化点](assets/05-templates-name-lookup-overload-adl/fig-01.svg)
*图 05-01：模板两阶段查找在定义点（POD）、依赖 AST、实例化点（POI）与 ADL 关联查找之间的控制流时序。*

### 1.2 依赖基类查找陷阱：为何必须写 `this->member`

两阶段查找最常绊倒开发者的经典现象发生在模板继承中：

```cpp
template <class T>
struct Base {
    int count = 0;
    void reset() { count = 0; }
};

template <class T>
struct Derived : Base<T> {
    void clear() {
        // reset();       // 编译错误。Phase 1 不查依赖基类 Base<T>
        this->reset();    // 正确：把 reset 显式变成依赖名，推迟到 Phase 2 解析
        Base<T>::count = 0;
    }
};
```

原因在于：解析 `Derived<T>` 定义体时，由于用户后续可能为某个具体类型（如 `Base<int>`）提供完全不同成员列表的显式全特化，编译器在第一阶段根本不敢假设 `Base<T>` 里一定有 `reset()`，因此标准规定第一阶段直接跳过所有依赖基类。裸写 `reset()` 被当成非依赖名只在全局和外层作用域查找，自然报错；加上 `this->` 或 `using Base<T>::reset;` 才将其标记为依赖名，顺利延后至第二阶段绑定。

---

## 2. ADL 关联集合、Hidden Friend 与 C++20 Niebloid

### 2.1 `FindAssociatedClassesAndNamespaces` 的源码扩散半径

写下 `std::cout << my_obj;` 时，真正调用的其实是 `operator<<(std::cout, my_obj)`——该函数并不在全局作用域，而藏在 `std` 或 `my_obj` 所属的命名空间里。如果没有实参依赖查找（Argument-Dependent Lookup，又称 Koenig Lookup [[2]](https://en.cppreference.com/w/cpp/language/adl)），用户每次打印或相加自定义类型都不得不写丑陋的 `std::operator<<(std::cout, my_obj)`。

Clang 在 `clang/lib/Sema/SemaLookup.cpp:3316` [[3]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaLookup.cpp) 的 `Sema::FindAssociatedClassesAndNamespaces`（GCC 对应 `gcc/cp/name-lookup.cc` [[9]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/name-lookup.cc)）中对每个实参类型递归收集关联类与关联命名空间：

1. 若实参是类类型 `C`，收集 `C` 本身、所有直接与间接基类、以及它们各自所在的内层与外层命名空间。
2. 若实参是类模板特化 `Vec<MyType, MyAlloc>`，不仅收集 `Vec` 所在命名空间（如 `std`），还要递归收集每一个模板类型实参（`MyType`、`MyAlloc`）的关联类和命名空间。
3. 若实参是函数指针或成员指针，连同其返回类型、参数类型与所属类一并纳入关联集合。

这套递归扩散威力极大，却也带来了严重的副作用：一旦你在命名空间里放了大量无约束泛型自由函数（如 `template<class T> void debug(T)`），只要任何一个实参的模板参数链条沾到了该命名空间，这个函数就会被强行拖进毫无关系的重载集里引发二义性或静默劫持。

![ADL 关联命名空间查找与 Hidden Friend 隔离决策树](assets/05-templates-name-lookup-overload-adl/fig-02.svg)
*图 05-02：非限定调用触发 ADL、限定/括起调用关闭 ADL，以及类内 Hidden Friend 与命名空间自由函数的候选集隔离决策。*

### 2.2 Hidden Friend：把 120 个重载候选压到精确 1 个

为了既保留运算符与自定义 `swap` 的 ADL 便利性，又彻底避免污染外层命名空间，现代 C++ 推崇「隐藏友元（Hidden Friend）」模式——把非成员运算符或 `swap` 直接定义在类定义体内部的 `friend` 声明中，且不在类外重复声明：

```cpp
namespace net {
class Endpoint {
    uint32_t ip_;
    uint16_t port_;
public:
    // Hidden Friend：普通名称查找完全看不见它，只有当实参含 Endpoint 时才经 ADL 唤醒。
    friend bool operator==(const Endpoint& a, const Endpoint& b) noexcept = default;
    friend void swap(Endpoint& a, Endpoint& b) noexcept {
        std::swap(a.ip_, b.ip_);
        std::swap(a.port_, b.port_);
    }
};
}
```

根据 `calc/05.py` 对比：当工程里用命名空间自由函数为 120 个业务类型各写一个 `operator<<` 时，任何一次流输出拼写错误都会让编译器在常规查找里把全部 120 个候选逐一尝试隐式转换并打印数百行失败笔记；全部改为 Hidden Friend 后，非相关类型的 `operator<<` 根本不进入普通查找，重载候选集直接从 120 个收敛到精确 1 个（120 倍瘦身），既大幅提速编译，又杜绝了意外的隐式转换劫持。

### 2.3 C++20 Niebloid / CPO：标准库如何反制外部 ADL 劫持

长期以来，C++ 泛型代码里流传着「两步 `swap` 惯用法」：`using std::swap; swap(a, b);`。只要少写 `using` 或实参命名空间里藏着带万能转发引用的 `swap`，调用就可能走偏。

到了 C++20，`<ranges>` 与 `<algorithm>` 彻底抛弃了裸函数模板，改用由 Eric Niebler 命名的定制点对象（Customization Point Object, CPO / Niebloid [[11]](https://en.cppreference.com/w/cpp/ranges#Algorithm_function_objects)）——本质上是在 `std::ranges` 命名空间里声明的 `inline constexpr` 函数对象变量（如 `inline constexpr __swap::__fn swap{};`）。由于在 C++ 语言规则里，通过变量名（函数对象）发起的调用绝不会触发外部 ADL，调用方写 `std::ranges::swap(a, b)` 或哪怕 `using std::ranges::swap; swap(a, b);` 都彻底封死了意外 ADL 劫持，再由函数对象内部按标准规定的受控优先级（先检查用户受限 ADL `swap`，再退回移动交换）精确分发。

![经典 ADL 定制点（using std::swap）与 C++20 Niebloid 机制对照](assets/05-templates-name-lookup-overload-adl/fig-04.svg)
*图 05-04：传统 ADL two-step、类内 Hidden Friend 与 C++20 Niebloid / CPO 三种定制点机制的风险与适用边界对比。*

---

## 3. 重载决议四步漏斗与转发引用抢劫陷阱

### 3.1 `SemaOverload.cpp` 的四阶段筛选流程

每当编译器解析一次函数调用 `foo(arg1, arg2)`，Clang 的 `clang/lib/Sema/SemaOverload.cpp` [[7]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaOverload.cpp)（GCC 见 `gcc/cp/call.cc` [[10]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/call.cc)）按严格四步漏斗决出唯一胜者 [[12]](https://en.cppreference.com/w/cpp/language/overload_resolution)：

1. 候选集收集（Candidate Functions）：合并普通查找与 ADL 返回的同名函数、成员函数及函数模板。
2. 模板实参推导（Template Argument Deduction）：由 `SemaTemplateDeduction.cpp` [[8]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateDeduction.cpp) 推导出每个函数模板的具体特化签名；推导或替换失败的模板候选通过 SFINAE 静默剔除，不触发硬错。
3. 可行性裁剪（Viable Functions）：筛掉参数个数不匹配、不满足 C++20 `requires` 约束或不存在隐式转换序列的候选。
4. 最优转换排序（Best Viable Function）：逐实参比较每个可行候选的隐式转换序列（ICS）等级——精确匹配（Exact Match）> 整型/浮点提升（Promotion）> 标准转换（Standard Conversion）> 用户定义转换（User-Defined）> 省略号（`...`）。如果存在同级别平局，优先选择非模板函数、其次更特化的模板（Partial Ordering）、再其次约束更强的模板（Subsumption，见 [CPP-06](./06-concepts-constraints-sfinae-subsumption.md)）；若仍打平则立刻报 `ambiguous call`。

![重载决议四步漏斗：名称查找 → 模板推导 → 可行性裁剪 → 最优转换排序](assets/05-templates-name-lookup-overload-adl/fig-03.svg)
*图 05-03：Clang `SemaOverload.cpp` 的四阶段重载裁剪流水线与五级隐式转换序列优先级。*

### 3.2 为什么转发引用构造函数会抢走拷贝构造

上述优先级规则直接解释了现代 C++ 最经典的「转发引用构造函数抢劫」事故：

```cpp
class Person {
    std::string name_;
public:
    Person(const Person& other) = default;
    // 陷阱：对非 const 左值 Person p，模板推导 T = Person&，生成 Person(Person&)，
    // 属于「精确匹配」，直接打败需要加 const 限定的拷贝构造 Person(const Person&)。
    template <class T>
    explicit Person(T&& name) : name_(std::forward<T>(name)) {}
};
```

当你写 `Person p1("Alice"); Person p2(p1);` 时，`p1` 是非常量左值 `Person&`。编译器隐式生成的拷贝构造需要一次从 `Person&` 到 `const Person&` 的限定词微调，而万能转发构造函数推导出 `T = Person&` 后直接精准匹配 `Person(Person&)`，于是它反客为主抢走了拷贝构造，继而在初始化成员 `name_(p1)` 时爆出一大堆莫名其妙的无法把 `Person` 转成 `std::string` 的错误。解法是在 C++20 下给转发构造函数加上一行约束 `requires (!std::same_as<std::remove_cvref_t<T>, Person>)`（或限定 `std::constructible_from<std::string, T>`），在第三步可行性裁剪就彻底剔除自我匹配。

---

## 4. 【公开记录】Clang 23.x 三起真实上游 ADL 缺陷复盘

【公开记录】即便是一套定型近三十年的语言规则，ADL 与现代模板、模块和标准库特性的叠加在 2026 年底依然在 Clang 上游暴露了三起极具警示意义的真实缺陷：

1. 递归 ADL 触发编译器栈溢出崩溃（`llvm/llvm-project#242618`，2026-11-14 [[14]](https://github.com/llvm/llvm-project/issues/242618)）：在深度嵌套类模板与 CRTP 参数构成的关联类图上，`FindAssociatedClassesAndNamespaces` 持续递归追溯关联类与外层上下文而未及时剪枝，直接耗尽编译器进程调用栈引发 ICE 崩溃。
2. libc++ `std::vector` 内部指针交换误经 ADL 触发外部劫持（`llvm/llvm-project#248643`，2026-12-03 [[15]](https://github.com/llvm/llvm-project/issues/248643)）：当用户使用自定义分配器提供的奇异指针（fancy pointer）并在指针命名空间里提供了非标准 `swap` 时，libc++ `vector` 内部代码若通过非限定 `swap` 交换内部指针，会意外经 ADL 跳转至用户自定义函数。修复方案非常直接：容器内部交换底层指针句柄一律显式调用限定版 `std::swap`（或 `std::ranges::swap`）关闭非受控 ADL。
3. 非限定查找已命中类成员时 Clang 仍违规对 `template-id` 执行 ADL（`llvm/llvm-project#255045`，2026-12-21 [[16]](https://github.com/llvm/llvm-project/issues/255045)）：按照 ISO C++ 规则，当类内非限定查找已经找到本类成员函数时应停止 ADL；但对于显式带模板实参列表的调用 `foo<T>(x)`，Clang 错误地继续对实参 `x` 执行了 ADL 导致把外部同名函数模板拖进候选集。工程规避方式简单可靠：在类成员函数内调用本类的模板成员函数时，一律显式加 `this->foo<T>(x)`。

![Clang 23.x 围绕 ADL 的三起真实上游缺陷复盘](assets/05-templates-name-lookup-overload-adl/fig-07.svg)
*图 05-07：LLVM 23.x 上游关于递归 ADL 崩溃、libc++ 内部指针 ADL 劫持与 `template-id` 违规 ADL 的三起真实问题对照。*

---

## 5. 惰性实例化、COMDAT 膨胀量化与治理决策

### 5.1 `PerformPendingInstantiations` 与隐蔽的 ODR 违背

类模板的实例化是高度惰性的：当你声明 `std::vector<NonCopyable> v;` 时，编译器只实例化 `vector` 的类布局与成员声明，绝不实例化 `vector::push_back(const T&)` 或任何你没调用的成员函数体。只有当某个成员函数真正被 ODR-used（调用或取地址），Clang 才会把它压入 `PendingInstantiations` 工作队列，待整个编译单元解析完毕后由 `Sema::PerformPendingInstantiations`（`SemaTemplateInstantiateDecl.cpp:5590, 7256` [[6]](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiateDecl.cpp)）统一展开生成 IR，并打上 COMDAT 弱符号标记交给链接器去重。

![类模板惰性成员实例化状态机：未调用的成员函数永不进入代码生成](assets/05-templates-name-lookup-overload-adl/fig-05.svg)
*图 05-05：类模板从声明、类体实例化、ODR-used 入队到 TU 末尾发射 COMDAT 弱符号的状态流转与两类 ODR 红线。*

正是这种「每个 TU 各自独立实例化、最后链接器任选一份留存」的机制，埋下了 C++ 最险恶的静默杀手——IFNDR（Ill-Formed, No Diagnostic Required，免诊断违背 ODR [[13]](https://en.cppreference.com/w/cpp/language/definition)）：如果 `a.cpp` 在 `#include` 模板头之前定义了某个宏或声明了一个更匹配的 ADL 重载，而 `b.cpp` 没有，那么 `a.o` 与 `b.o` 会为同一个修饰名发射两份行为截然不同的 COMDAT 函数体；链接器根本不校验函数体内容是否等价，直接按链接顺序随机保留一份并丢弃另一份，程序表现随着构建顺序摇摆不定。

### 5.2 500 个 TU 重复发射 99.8% 废料：`extern template` 与类型擦除实算

【示意】大型 C++ 后端仓库通常有数百个 `.cpp` 文件都包含 `<string>`、`<vector>`、`<unordered_map>`、日志格式库（如 `fmt`）或内部序列化模板。按 `calc/05.py` 实算：假设 500 个编译单元各隐式实例化 20 个重型模板特化，每个特化平均生成 18 KiB 机器码与 140 KiB DWARF 调试信息：

- 默认隐式实例化：500 个 `.o` 文件合计生成 175.8 MiB COMDAT `.text` 与 1,367.2 MiB 调试信息，而最终链接器一口气把其中 499/500（99.8%）的重复产物原样扔进垃圾桶——白白烧掉数分钟 CPU、海量磁盘 I/O 与链接器内存。
- 对热点高频类型在头文件声明 `extern template class Serializer<OrderMsg>;`、仅在单一 `.cpp` 中放一份显式实例化 `template class Serializer<OrderMsg>;`：总发射量断崖降至 0.35 MiB `.text` 与 2.73 MiB DWARF（整整 500 倍削减）。
- 更深层的代码膨胀来自多维正交模板参数的笛卡尔积（如 `Codec<Format, Compression, Allocator, Type>` 含 `4 × 3 × 2 × 30 = 720` 份完整类特化）：即便用 `extern template` 也无法消除 720 份独立指令体对 CPU L1 Instruction Cache 的撕裂；正确架构是将不依赖具体类型 `T` 的编解码核心抽为接受 `void*` / `std::span<std::byte>` 的非模板基类，外层只留一层内联转发的薄模板壳，直接把 720 份重型实例压成 `4 + 3 + 2 + 30 = 39` 个基础单元（18.5 倍缩减）。

![500 个编译单元隐式实例化膨胀 vs extern template 量化对账](assets/05-templates-name-lookup-overload-adl/fig-06.svg)
*图 05-06：默认隐式实例化、`extern template` 单点发射与类型擦除核心拆分三种治理策略的体积与链接浪费量化对比（来源：`calc/05.py`）。*

![大型工程治理模板编译膨胀与符号冲突的四步决策树](assets/05-templates-name-lookup-overload-adl/fig-08.svg)
*图 05-08：基于 `clang -ftime-trace` 热点分布选择 `extern template`、类型擦除核心或 `if constexpr` 的四步工程治理树。*

---

### 5.3 GCC `gcc/cp/pt.cc` 实例化缓存与 `-ftime-trace` 热点解剖

把视角切到 GCC 16.2.0 的模板引擎 `gcc/cp/pt.cc` [[18]](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/pt.cc)，模板实例化的成本分布与 Clang 高度一致：真正烧掉编译时间的往往不是后端生成汇编码，而是前端反复构造并哈希查重 `decl_specializations` 与 `type_specializations` 哈希表。每一次隐式实例化类模板或函数模板特化，前端都必须递归规范化所有嵌套类型实参、重新求值 `noexcept` 与默认实参表达式、并为每个成员声明生成全新的 AST 节点；即便最终函数体只有寥寥三行代码，实例化过程留下的 AST 内存足迹与符号表条目依然占据数十 KB。

当头文件使用 C++11 显式实例化声明（`extern template` [[19]](https://en.cppreference.com/w/cpp/language/class_template#Explicit_instantiation)）时，Clang 与 GCC 都会跳过该特化所有非内联成员函数的函数体实例化与 IR 发射，只保留外部符号引用；但需特别留意一条常被误解的细则：标了 `inline`（包括直接写在类定义体内部）的成员函数，哪怕加上了 `extern template`，编译器在 `-O2` 下仍被允许为了内联优化而按需实例化其函数体，只是不再向 `.o` 发射带 COMDAT 组的外部定义。要想把大型模板类的编译耗时真正压下去，不仅要加 `extern template`，还要把耗时重、体积大的核心方法写成类外定义（out-of-line definition），并配合 Clang 内置编译时间火焰图工具 `-ftime-trace` [[20]](https://clang.llvm.org/docs/ClangCommandLineReference.html) 持续监测 `InstantiateClass` 与 `InstantiateFunction` 在总前端耗时中的占比。

```cpp
// header.h：仅声明外部特化，禁止 500 个 TU 各自重复实例化函数体
extern template class Serializer<OrderMsg>;

// serializer_inst.cpp：全仓唯一一次显式实例化定义，集中发射全部强符号
template class Serializer<OrderMsg>;
```

实际工程落地时，还需配合链接器层面的检查：在启用 `-ffunction-sections -fdata-sections` 与 `--gc-sections`（或 lld `--icf=safe` 相同代码折叠）后，虽然最终可执行文件体积能被压缩，但编译期 500 个 TU 各自消耗的 CPU 时间和内存峰值完全无法靠链接器挽回——唯有在前端源头通过 `extern template` 与类型擦除核心拆分双管齐下，才能同步斩断编译慢与 `.o` 体积膨胀两根病根。

## 6. 演进全景：从 C++98 递归元编程到 C++26 包索引

模板与查找机制近三十年的演进，核心围绕两条主线推进：一是把繁琐且昂贵的递归模板元编程替换成零递归的一等语言原语，二是不断收窄失控的 ADL 广播半径：

1. C++98/03：确立两阶段查找与 ADL，意外发现模板图灵完备性，催生出用海量特化递归实现的模板元编程（TMP），代价是编译时间与报错可读性双崩。
2. C++11/14：变参模板终结固定个数重载模板，`extern template` 首次赋予工程团队抑制跨 TU COMDAT 重复发射的手段，别名模板（`using`）取代嵌套 `::type`。
3. C++17：`if constexpr` 与折叠表达式（Fold Expressions）彻底扫除了绝大多数标签分发与递归实例化样板，CTAD（类模板实参推导）大幅简化容器构造语法。
4. C++20/23/26：`<ranges>` 全面采用 Niebloid 阻断非受控 ADL；显式模板参数 Lambda（`[]<class T>(T&& x)`）与 C++26 变参包直接索引 `T...[I]` [[17]](https://en.cppreference.com/w/cpp/language/pack_indexing) 进一步消灭 `std::tuple_element` 递归实例化，把编译期计算推进到极致轻量化。

![C++ 模板与名称查找演进：从 C++98 递归元编程到 C++20 Niebloid 与变参折叠](assets/05-templates-name-lookup-overload-adl/fig-09.svg)
*图 05-09：1998 至 2026 年 C++ 模板与名称查找机制的四阶段演进路线图。*

---

## 7. 排障与调优清单（Runbook）

- [ ] 用 `-ftime-trace` 精准揪出编译最慢的模板实例化：对耗时最长的 `.cpp` 运行 `clang++ -ftime-trace -c foo.cpp`，用 `ClangBuildAnalyzer` 或 Perfetto 打开生成的 `.json`，按 `InstantiateClass` / `InstantiateFunction` 累计耗时排序前 10 名热点模板。
- [ ] 为全仓高频模板特化补齐 `extern template`：对出现在上百个 TU 中的固定类型重型特化（如通用日志格式器、RPC 编解码器、常用容器包装类），在头文件加 `extern template class ...;` 并在单一 `.cpp` 中集中显式实例化，注意显式实例化定义会展开全部成员函数（需确保对目标类型全部合法）。
- [ ] 把运算符与自定义 `swap` 一律改为类内 Hidden Friend：减少外层命名空间自由函数数量，把常规查找候选集压低一到两个数量级，并消除隐式转换误伤。
- [ ] 在库内部交换基础句柄或指针时显式写限定 `std::swap`：避免裸写 `swap(p1, p2)` 在遇到用户自定义 fancy pointer 命名空间时被意外 ADL 劫持（规避 LLVM `#248643`）；现代定制点优先采用 C++20 Niebloid（函数对象）封装。
- [ ] 模板派生类与类内模板成员调用一律加 `this->`：访问依赖基类成员写 `this->member`，类成员函数内调用本类模板成员写 `this->foo<T>(x)`（同时规避两阶段查找盲区与 LLVM `#255045` 缺陷）。
- [ ] 约束所有单参万能转发构造函数防止抢走拷贝构造：凡声明 `template<class T> C(T&&)` 必须加 `requires (!std::same_as<std::remove_cvref_t<T>, C>)` 或对应约束，杜绝非 `const` 左值拷贝误入转发构造。
- [ ] 拆解多维正交模板参数的笛卡尔积膨胀：用 `bloaty -d symbols binary` 或 `nm --size-sort -C` 检查二进制 `.text` 中重复出现几十次的同类模板符号，把类型无关的核心逻辑下沉至非模板基类或 `std::span<std::byte>` 接口。
- [ ] 用 `if constexpr` 与折叠表达式取代递归模板元编程：排查历史代码中靠偏特化递归展开参数包的实现，改写为折叠表达式 `(fn(args), ...)` 或 C++26 包索引 `Args...[I]`，把编译期 AST 深度从 O(N) 降为 O(1)。
- [ ] 严防跨 TU 宏差异引发 IFNDR 静默 ODR 违背：禁止用仅在部分 `.cpp` 定义的业务宏（如 `#ifdef ENABLE_EXTRA_FIELD`）去改变头文件模板类的成员布局或函数体逻辑；这类开关必须收口到统一构建系统 `-D` 全局宏。
- [ ] 开启 `-Werror=non-virtual-dtor` 与 `-Woverloaded-virtual` 辅助名称隐藏检测：防止派生类里同名的非虚/不同签名成员函数把基类重载集彻底隐藏（Name Hiding），需要保留基类重载时显式补写 `using Base::func;`。

---

## 参考文献

[1] cppreference — Two-Phase Name Lookup & Dependent Names. [https://en.cppreference.com/w/cpp/language/two-phase_lookup](https://en.cppreference.com/w/cpp/language/two-phase_lookup)

[2] cppreference — Argument-Dependent Lookup (ADL / Koenig Lookup). [https://en.cppreference.com/w/cpp/language/adl](https://en.cppreference.com/w/cpp/language/adl)

[3] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaLookup.cpp` (`FindAssociatedClassesAndNamespaces`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaLookup.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaLookup.cpp)

[4] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaTemplate.cpp` (Template declaration parsing & Phase 1 checks). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplate.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplate.cpp)

[5] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaTemplateInstantiate.cpp` (`TreeTransform` template argument substitution). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiate.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiate.cpp)

[6] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaTemplateInstantiateDecl.cpp` (`InstantiateFunctionDefinition` & `PerformPendingInstantiations`). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiateDecl.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateInstantiateDecl.cpp)

[7] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaOverload.cpp` (Candidate collection & implicit conversion sequence ranking). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaOverload.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaOverload.cpp)

[8] LLVM Project (`llvmorg-23.1.8`) — `clang/lib/Sema/SemaTemplateDeduction.cpp` (Template argument deduction & partial ordering). [https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateDeduction.cpp](https://github.com/llvm/llvm-project/blob/llvmorg-23.1.8/clang/lib/Sema/SemaTemplateDeduction.cpp)

[9] GCC (`releases/gcc-16.2.0`) — `gcc/cp/name-lookup.cc` (GCC ADL & two-phase lookup implementation). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/name-lookup.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/name-lookup.cc)

[10] GCC (`releases/gcc-16.2.0`) — `gcc/cp/call.cc` (GCC overload resolution & ICS comparison). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/call.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/call.cc)

[11] cppreference — Ranges Library & Customization Point Objects (Niebloids). [https://en.cppreference.com/w/cpp/ranges#Algorithm_function_objects](https://en.cppreference.com/w/cpp/ranges#Algorithm_function_objects)

[12] cppreference — Overload Resolution Rules & Conversion Ranking. [https://en.cppreference.com/w/cpp/language/overload_resolution](https://en.cppreference.com/w/cpp/language/overload_resolution)

[13] cppreference — One Definition Rule (ODR) & IFNDR. [https://en.cppreference.com/w/cpp/language/definition](https://en.cppreference.com/w/cpp/language/definition)

[14] LLVM PR `#242618` — `[clang] Prevent stack overflow during recursive ADL` (2026, open). [https://github.com/llvm/llvm-project/issues/242618](https://github.com/llvm/llvm-project/issues/242618)

[15] LLVM PR `#248643` — `[libc++] Don't use ADL to swap vector's internal pointers` (2026, open). [https://github.com/llvm/llvm-project/issues/248643](https://github.com/llvm/llvm-project/issues/248643)

[16] LLVM Issue `#255045` — `[clang] ADL is performed for a template-id call when unqualified lookup finds a class member` (2026). [https://github.com/llvm/llvm-project/issues/255045](https://github.com/llvm/llvm-project/issues/255045)

[17] cppreference — C++26 Pack Indexing (`T...[I]`). [https://en.cppreference.com/w/cpp/language/pack_indexing](https://en.cppreference.com/w/cpp/language/pack_indexing)

[18] GCC (`releases/gcc-16.2.0`) — `gcc/cp/pt.cc` (Template instantiation & `extern template` handling). [https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/pt.cc](https://github.com/gcc-mirror/gcc/blob/releases/gcc-16.2.0/gcc/cp/pt.cc)

[19] cppreference — Class Template Explicit Instantiation (`extern template`). [https://en.cppreference.com/w/cpp/language/class_template#Explicit_instantiation](https://en.cppreference.com/w/cpp/language/class_template#Explicit_instantiation)

[20] Clang Documentation — Time Trace Profiler (`-ftime-trace`). [https://clang.llvm.org/docs/ClangCommandLineReference.html](https://clang.llvm.org/docs/ClangCommandLineReference.html)

---

[← 上一篇：CPP-04 std::string SSO、vector 扩容、deque 与 flat_map](./04-string-sso-vector-deque-containers.md) · [目录](./README.md) · [下一篇：CPP-06 Concepts、requires 约束包含偏序、SFINAE 与诊断演进 →](./06-concepts-constraints-sfinae-subsumption.md)
