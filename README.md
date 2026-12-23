# C++ 源码长卷

写作中。按「机制 → 源码 → 演进」讲清 Clang/LLVM/libc++ 23.1.8 与 GCC/libstdc++ 16.2.0 一手源码

正文在 [`book/`](book/README.md)，从总览 CPP-00 读起。在线阅读：<https://zyaochen.github.io/cpp-source-scroll/>，推送到 `main` 后自动发布；本地预览：`pip install -r docs-site/requirements.txt && mkdocs serve`。

## 目录结构

| 路径 | 内容 |
|---|---|
| `book/README.md` | CPP-00 总览 |
| `book/NN-slug.md` | 第 NN 篇正文，文件名编号与标题里的 `CPP-NN` 一致 |
| `book/assets/NN-slug/fig-KK.svg` | 配图 SVG，提交在仓库中，直接可用 |
| `figures/NN-slug/KK.json` | 配图 spec：一句判断标题、要素、数字与来源，版式由排版引擎生成 |
| `book.json` | 篇号前缀、阶段名与门禁阈值 |
| `tools/check_book.py` | 全书门禁：标题格式、引用与参考文献一一对应、配图标题对账、Runbook 清单、篇幅与禁用词 |
| `tools/build_figures.py` | 从 spec 生成 SVG；`--check` 校验已提交的 SVG 是否与 spec 一致 |
| `mkdocs.yml`、`docs-site/` | 在线阅读站配置、构建钩子与锁定依赖 |

## 怎么检查

```bash
python3 -m unittest discover -s tools     # check_book 单测
python3 -m unittest discover -s docs-site # MkDocs 构建钩子单测
python3 tools/check_book.py --all         # 全部 Markdown 门禁检查
```

## 限制

- 事实只用公开来源；案例章节标明哪些是公开事故、哪些是按机制构造的示意。
- 算例是理论模型与示意参数，不替代真实负载压测。
- 配图排版引擎不在本仓库里，渲染好的 SVG 已全部提交。

## 许可

[MIT](LICENSE)。正文引用的标准文档、论文与公开技术报告，版权归原作者所有。
