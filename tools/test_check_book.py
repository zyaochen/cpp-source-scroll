"""Tests for check_book.py: python3 -m unittest discover -s tools"""

import tempfile
import unittest
from pathlib import Path

import check_book

CONFIG = {"prefix": "TST", "stages": ["基础", "进阶"]}


def article(**over):
    parts = {
        "head": "# TST-02｜基础｜排队论给控制器的约束：利特尔定律、利用率拐点与滞后信号",
        "callout": "> 🎯 **这篇文档解决什么问题**：示例。\n>\n> 使用方式：示例。",
        "lead": "## 导读 · 先给结论\n\n"
        + "".join(f"- 结论[[{i}]](https://example.org/{i})\n" for i in range(1, 16)),
        "figs": "".join(
            f"![图 {i}](assets/02-queueing/fig-{i:02d}.svg)\n\n" for i in range(1, 9)
        ),
        "pad": "正文。" * 7200,
        "runbook": "## 第 8 章 · Runbook：排查长事务与死锁\n\n"
        + "".join(f"- [ ] 第 {i} 步\n" for i in range(1, 9)),
        "refs": "## 参考文献\n\n"
        + "".join(
            f"[{i}] 作者. 标题 (2024) [https://example.org/{i}](https://example.org/{i})\n\n"
            for i in range(1, 16)
        ),
        "foot": "---\n\n上一篇：[TST-01](./01-feedback-loop-anatomy.md) · [目录](./README.md)",
    }
    parts.update(over)
    order = ("head", "callout", "lead", "figs", "pad", "runbook", "refs", "foot")
    return "\n\n".join(parts[k] for k in order) + "\n"


class CheckBookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        book = Path(self.tmp.name) / "book"
        figs = Path(self.tmp.name) / "figures"
        (book / "assets" / "02-queueing").mkdir(parents=True)
        (figs / "02-queueing").mkdir(parents=True)
        for i in range(1, 9):
            (book / "assets" / "02-queueing" / f"fig-{i:02d}.svg").write_text("<svg/>")
            (figs / "02-queueing" / f"{i:02d}.json").write_text(
                f'{{"title": "图 {i}"}}', encoding="utf-8"
            )
        (book / "01-feedback-loop-anatomy.md").write_text("x")
        (book / "README.md").write_text("x")
        self.book = book
        self.saved_book = check_book.BOOK
        self.saved_figs = check_book.FIGURES
        check_book.BOOK = book
        check_book.FIGURES = figs
        check_book.configure(CONFIG)

    def tearDown(self):
        check_book.BOOK = self.saved_book
        check_book.FIGURES = self.saved_figs
        self.tmp.cleanup()

    def run_check(self, text):
        p = self.book / "02-queueing.md"
        p.write_text(text, encoding="utf-8")
        return check_book.check_article(p)

    def test_valid_article_passes(self):
        errors, _ = self.run_check(article())
        self.assertEqual(errors, [])

    def test_clean_opening_without_template_shell_passes(self):
        errors, _ = self.run_check(
            article(
                callout="> 队列利用率超过拐点后，尾延迟会先于均值恶化。",
                lead="## 核心结论\n\n"
                + "".join(
                    f"- 结论[[{i}]](https://example.org/{i})\n" for i in range(1, 16)
                ),
            )
        )
        self.assertEqual(errors, [])

    def test_missing_opening_lead_or_conclusion_fails(self):
        errors, _ = self.run_check(article(callout="没有引言。", lead="## 正文\n\n"))
        self.assertTrue(any("missing opening blockquote lead" in e for e in errors))
        self.assertTrue(any("missing ## 核心结论" in e for e in errors))

    def test_stages_come_from_config_plus_index(self):
        self.assertEqual(check_book.STAGES, {"基础", "进阶", "索引"})
        for stage in check_book.STAGES:
            errors, _ = self.run_check(article(head=f"# TST-02｜{stage}｜标题"))
            self.assertEqual(errors, [])
        errors, _ = self.run_check(article(head="# TST-02｜别的阶段｜标题"))
        self.assertTrue(any("unknown stage" in e for e in errors))

    def test_prefix_comes_from_config(self):
        errors, _ = self.run_check(article(head="# CTL-02｜基础｜标题"))
        self.assertTrue(any('"# TST-NN｜stage｜title"' in e for e in errors))

    def test_thresholds_come_from_config(self):
        check_book.configure({**CONFIG, "min_refs": 20, "min_figs": 9})
        errors, _ = self.run_check(article())
        self.assertTrue(any("15 references, need at least 20" in e for e in errors))
        self.assertTrue(any("8 figures, need at least 9" in e for e in errors))

    def test_zero_min_runbook_items_skips_runbook_requirement(self):
        check_book.configure({**CONFIG, "min_runbook_items": 0})
        errors, _ = self.run_check(
            article(runbook="## 第 8 章 · 反事实推演\n\n推演正文。")
        )
        self.assertEqual(errors, [])

    def test_config_rejects_unknown_and_missing_keys(self):
        with self.assertRaises(ValueError):
            check_book.configure({**CONFIG, "min_ref": 3})
        with self.assertRaises(ValueError):
            check_book.configure({"stages": ["基础"]})

    def test_unresolved_link_is_warning_for_single_files(self):
        foot = "---\n\n下一篇：[TST-03](./03-later.md) · [目录](./README.md)"
        p = self.book / "02-queueing.md"
        p.write_text(article(foot=foot), encoding="utf-8")
        errors, warns = check_book.check_article(p, strict_links=False)
        self.assertEqual(errors, [])
        self.assertTrue(any("03-later.md does not resolve" in w for w in warns))
        errors, _ = check_book.check_article(p, strict_links=True)
        self.assertTrue(any("03-later.md does not resolve" in e for e in errors))

    def test_index_heading_must_be_00_and_index_stage(self):
        p = self.book / "README.md"
        p.write_text("# TST-01｜基础｜总览\n", encoding="utf-8")
        errors, _ = check_book.check_index(p)
        self.assertTrue(any("TST-00｜索引" in e for e in errors))
        p.write_text("# TST-00｜索引｜总览\n", encoding="utf-8")
        self.assertEqual(check_book.check_index(p), ([], []))

    def test_citation_mismatch_and_uncited_reference(self):
        lead = "## 导读\n\n- 结论[[1]](https://example.org/other)\n"
        errors, _ = self.run_check(article(lead=lead))
        self.assertTrue(any("[[1]] links to" in e for e in errors))
        self.assertTrue(any("reference [2] is never cited" in e for e in errors))

    def test_missing_and_unused_figures_and_caption_mismatch(self):
        figs = "![错误标题](assets/02-queueing/fig-01.svg)\n![图](assets/02-queueing/fig-99.svg)\n"
        errors, _ = self.run_check(article(figs=figs))
        self.assertTrue(any("!= spec title" in e for e in errors))
        self.assertTrue(any("fig-99.svg does not exist" in e for e in errors))
        self.assertTrue(any("fig-02.svg is not used" in e for e in errors))

    def test_banned_terms_ledger_and_stock_phrases(self):
        pad = "正文。" * 7200 + "我们公司的内网文档。回到主线。一本账、算账与记账。"
        errors, _ = self.run_check(article(pad=pad))
        self.assertTrue(any("我们公司" in e for e in errors))
        self.assertTrue(any("内网" in e for e in errors))
        self.assertTrue(any("回到主线" in e for e in errors))
        self.assertEqual(sum("ledger metaphor" in e for e in errors), 3)

    def test_allowed_ledger_words_pass(self):
        pad = (
            "正文。" * 7200
            + "云厂商账单里的实例费，跨机房实时对账、转账事务与核心账务账户账号。"
        )
        errors, _ = self.run_check(article(pad=pad))
        self.assertEqual(errors, [])

    def test_banned_terms_inside_code_are_ignored(self):
        errors, _ = self.run_check(article(pad="正文。" * 7200 + "\n```\n内网\n```\n"))
        self.assertEqual(errors, [])

    def test_runbook_needs_checklist(self):
        errors, _ = self.run_check(
            article(runbook="## 第 8 章 · Runbook\n\n- 只有一条\n")
        )
        self.assertTrue(any("Runbook has 0" in e for e in errors))

    def test_heading_number_must_match_file(self):
        errors, _ = self.run_check(article(head="# TST-03｜基础｜错号"))
        self.assertTrue(any("does not match file name" in e for e in errors))

    def test_inline_math_needs_backticks(self):
        pad = (
            "正文。" * 7200 + "\n\n乘积 $0.999^{10}$ 约 99%。\n\n合法 $`0.99^{100}`$。"
        )
        errors, _ = self.run_check(article(pad=pad))
        self.assertEqual(sum("inline math" in e for e in errors), 1)

    def test_inline_bold_exclamation_and_home_path(self):
        bold = "".join(f"第 {i} 句**强调**。" for i in range(4))
        pad = "正文。" * 7200 + "\n\n" + bold + "\n\n- **条目开头**可以加粗。\n\n真快！"
        pad += "\n\n```\n$ python3 /Users/someone/x/tools/arith.py\n```\n"
        errors, _ = self.run_check(article(pad=pad))
        self.assertTrue(any("4 inline bold spans" in e for e in errors))
        self.assertTrue(any("exclamation mark" in e for e in errors))
        self.assertTrue(any("absolute home path" in e for e in errors))

    def test_three_inline_bold_spans_pass(self):
        pad = (
            "正文。" * 7200 + "\n\n" + "".join(f"第 {i} 句**强调**。" for i in range(3))
        )
        errors, _ = self.run_check(article(pad=pad))
        self.assertEqual(errors, [])

    def test_thin_article(self):
        errors, _ = self.run_check(article(pad="短。"))
        self.assertTrue(any("characters, need at least" in e for e in errors))


if __name__ == "__main__":
    unittest.main()
