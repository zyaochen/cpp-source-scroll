#!/usr/bin/env python3
"""Check the articles in book/ against the series rules.

  python3 tools/check_book.py --all                    # every article and the overview
  python3 tools/check_book.py book/01-some-article.md  # one article

The book-specific settings (chapter prefix, stage names, size thresholds) live in book.json at
the repository root; this file is the same in every book of the series.

ERROR lines fail the run (exit 1); WARN lines are printed for review. The rules:
heading "# PREFIX-NN｜stage｜title", the opening callout, a 导读 section, numbered citations
that match the reference list one to one, figures that exist and are all used (with captions
matching their figure spec title), a Runbook checklist, links that resolve, size thresholds,
and word lists (no internal/employer terms, no ledger metaphors, no AI stock phrases).
Checking single files reports unresolved links as WARN, since later chapters may not exist yet;
--all reports them as ERROR.
"""

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BOOK = ROOT / "book"
FIGURES = ROOT / "figures"
CONFIG = ROOT / "book.json"
DEFAULTS = {
    "min_chars": 20000,
    "max_chars": 48000,
    "min_figs": 8,
    "min_refs": 15,
    "min_runbook_items": 8,
    "max_inline_bold": 3,
    "max_contrast": 2,
}
# Read by init_book.py and the briefs, ignored by the checks.
META_KEYS = {"title", "repo", "github_user", "author", "description"}

# Set by configure(): the chapter prefix, stage names and thresholds of this book.
PREFIX = ""
STAGES = set()
LIMITS = dict(DEFAULTS)
HEADING = re.compile(r"^$")

CITE = re.compile(r"\[\[(\d+)\]\]\((\S+?)\)")
REF_LINE = re.compile(r"^\[(\d+)\]\s+.*\((https?://[^)\s]+)\)\s*$")
FIG = re.compile(r"!\[([^\]]*)\]\((assets/[^)\s]+)\)")
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s#]+\.md)(?:#[^)]*)?\)")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")

BANNED = [r"公司内部", r"我们公司", r"我司", r"内网"]
BANNED_FILE = Path(
    os.environ.get(
        "CHECK_BOOK_BANNED", Path.home() / ".config" / "check-book" / "banned.txt"
    )
)

TONE_ERRORS = [
    r"回到主线",
    r"第[一二三四五六七八九十\d]+幕",
    r"小结[：:]",
    r"本章将",
    r"下面我们",
    r"业界领先",
    r"遥遥领先",
    r"十有八九",
    r"死活",
    r"抽丝剥茧",
    r"spec/calc/",
    r"共震",
    r"狗粮",
    r"死人开关",
    r"猎雷",
    r"渡劫",
    r"陪葬",
    r"拍死",
    r"碾碎",
    r"穿帮",
    r"绝命",
    r"活体沙盘",
    r"活体卫士",
    r"样板章",
    r"单飞锁",
    r"失租",
    r"请仔细观察",
    r"值得停下来审视",
    r"值得用放大镜审视",
    r"读者可能会追问",
    r"本章接下来要做的是",
]
TONE_WARNS = [r"赋能", r"抓手", r"闭环打通", r"降本增效", r"颠覆"]
# Inline bold is kept for list-item leads, whole-line labels and the opening callouts; elsewhere
# the prose stays plain. Exclamation marks and absolute home paths never belong in the book.
BOLD = re.compile(r"\*\*[^*\n]+?\*\*")
BOLD_LEAD = re.compile(
    r"^\s*(?:[-*+]\s+(?:\[[ x]\]\s+)?|\d+\.\s+|>\s*(?:🎯\s*)?(?:[-*]\s+)?)\*\*[^*\n]+?\*\*"
)
HOME_PATH = re.compile(r"/Users/[^/\s]+/|/home/[a-z][^/\s]*/")
LEDGER = re.compile(r"账(?!单|户|号)")
LEDGER_OK = re.compile(r"对账|转账|账务")
NUMERIC_CODE_SPAN = re.compile(
    r"`([0-9][0-9,\._]*(?:\s*(?:ms/token|tokens/s|tok/s|tokens?|req/s|ms|s|min|h|d|k|M|G|T|%|pp|x|×|bps|Kbps|Mbps|Gbps|Tbps|RPS|rps|QPS|qps|TPS|IOPS|KB|KiB|MB|MiB|GB|GiB|TB|TiB|PB|W|kW|MW|℃|°C|Hz|MHz|GHz|UTC|μs|us|ns|pods?|倍|次|跳|个|台|人|层|组|轮|步|天|小时|分钟|秒|年|月|周|美元|万|亿))?)`"
)


def configure(cfg):
    """Apply a book.json dict: prefix and stages are required, thresholds default."""
    global PREFIX, STAGES, LIMITS, HEADING
    missing = [k for k in ("prefix", "stages") if not cfg.get(k)]
    if missing:
        raise ValueError(f"book.json is missing {missing}")
    unknown = set(cfg) - set(DEFAULTS) - META_KEYS - {"prefix", "stages"}
    if unknown:
        raise ValueError(f"book.json has unknown keys {sorted(unknown)}")
    PREFIX = cfg["prefix"]
    STAGES = set(cfg["stages"]) | {"索引"}
    LIMITS = {**DEFAULTS, **{k: cfg[k] for k in DEFAULTS if k in cfg}}
    HEADING = re.compile(rf"^# {re.escape(PREFIX)}-(\d{{2}})｜([^｜]+)｜(.+)$")


def banned_terms():
    extra = []
    if BANNED_FILE.is_file():
        lines = BANNED_FILE.read_text(encoding="utf-8").splitlines()
        extra = [
            ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")
        ]
    return BANNED + extra


def strip_code(text):
    """Text with fenced code blocks blanked out (line count kept)."""
    out, fenced = [], None
    for line in text.splitlines():
        m = FENCE.match(line)
        if fenced:
            if m and m.group(1)[0] == fenced[0] and len(m.group(1)) >= len(fenced):
                fenced = None
            out.append("")
            continue
        if m:
            fenced = m.group(1)
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


def figure_checks(prose):
    """Every figure exists and its alt text equals the title of figures/<article>/NN.json."""
    errors, used = [], []
    for alt, src in FIG.findall(prose):
        used.append(src)
        if not (BOOK / src).is_file():
            errors.append(f"figure {src} does not exist")
        if not alt.strip():
            errors.append(f"figure {src} has no alt text")
        fm = re.match(r"^assets/([^/]+)/fig-(\d+)\.svg$", src)
        if fm and FIGURES.is_dir():
            spec = FIGURES / fm.group(1) / f"{fm.group(2)}.json"
            if spec.is_file():
                data = json.loads(spec.read_text(encoding="utf-8"))
                if data.get("title") and data["title"] != alt:
                    errors.append(
                        f"figure {src} alt {alt!r} != spec title {data['title']!r}"
                    )
    return errors, used


def check_article(path, strict_links=True):
    errors, warns = [], []
    text = path.read_text(encoding="utf-8")
    prose = strip_code(text)
    lines = text.splitlines()

    m = HEADING.match(lines[0]) if lines else None
    if not m:
        errors.append(f'first line must be "# {PREFIX}-NN｜stage｜title"')
    else:
        if m.group(1) != path.name[:2]:
            errors.append(
                f"heading number {PREFIX}-{m.group(1)} does not match file name"
            )
        if m.group(2) not in STAGES:
            errors.append(f"unknown stage {m.group(2)!r}; one of {sorted(STAGES)}")
    if not re.search(r"^> \S", text[:2000], re.MULTILINE):
        errors.append("missing opening blockquote lead")
    if not re.search(r"^## (?:核心结论|导读)", text, re.MULTILINE):
        errors.append("missing ## 核心结论 (or ## 导读) section")

    # citations: inline [[n]](url) against the reference list under "## 参考文献"
    parts = re.split(r"^## 参考文献\s*$", text, maxsplit=1, flags=re.MULTILINE)
    body, refs_text = parts[0], parts[1] if len(parts) > 1 else ""
    if not refs_text:
        errors.append("missing ## 参考文献 section")
    refs = {}
    for line in refs_text.splitlines():
        r = REF_LINE.match(line.strip())
        if r:
            n = int(r.group(1))
            if n in refs:
                errors.append(f"reference [{n}] listed twice")
            refs[n] = r.group(2)
    cited = {}
    for c in CITE.finditer(strip_code(body)):
        n, url = int(c.group(1)), c.group(2)
        cited.setdefault(n, set()).add(url)
    if refs and sorted(refs) != list(range(1, len(refs) + 1)):
        errors.append(f"reference numbers are not 1..{len(refs)}")
    for n, urls in sorted(cited.items()):
        if n not in refs:
            errors.append(f"[[{n}]] cited but not in the reference list")
        elif urls != {refs[n]}:
            errors.append(
                f"[[{n}]] links to {sorted(urls)} but the list says {refs[n]}"
            )
    for n in sorted(set(refs) - set(cited)):
        errors.append(f"reference [{n}] is never cited")
    if len(refs) < LIMITS["min_refs"]:
        errors.append(f"{len(refs)} references, need at least {LIMITS['min_refs']}")

    # figures
    fig_errors, used = figure_checks(prose)
    errors += fig_errors
    folder = BOOK / "assets" / path.stem
    for f in sorted(folder.glob("*")) if folder.is_dir() else []:
        if f"assets/{path.stem}/{f.name}" not in used:
            errors.append(f"assets/{path.stem}/{f.name} is not used")
    if len(used) < LIMITS["min_figs"]:
        errors.append(f"{len(used)} figures, need at least {LIMITS['min_figs']}")

    # runbook checklist: the last ## heading naming Runbook (optional when min_runbook_items == 0)
    need = LIMITS["min_runbook_items"]
    if need > 0:
        heads = list(re.finditer(r"^## [^\n]*Runbook[^\n]*$", body, flags=re.MULTILINE))
        if not heads:
            errors.append("missing a ## …Runbook… section")
        else:
            section = re.split(
                r"^## ", body[heads[-1].end() :], maxsplit=1, flags=re.MULTILINE
            )[0]
            items = len(re.findall(r"^\s*- \[ \] ", section, re.MULTILINE))
            if items < need:
                errors.append(
                    f"Runbook has {items} checklist items, need at least {need}"
                )

    # links to other articles must resolve; the footer links the index
    sink = errors if strict_links else warns
    for target in LINK.findall(prose):
        if not target.startswith(("http", "../")) and not (BOOK / target).is_file():
            sink.append(f"link to {target} does not resolve")
    if not re.search(r"\[目录\]\((\./)?README\.md\)", "\n".join(lines[-5:])):
        errors.append("footer must link [目录](./README.md)")

    n_chars = len(text)
    if n_chars < LIMITS["min_chars"]:
        errors.append(f"{n_chars} characters, need at least {LIMITS['min_chars']}")
    elif n_chars > LIMITS["max_chars"]:
        warns.append(f"{n_chars} characters, above {LIMITS['max_chars']}")

    body_prose = strip_code(body)
    errors += word_checks(body_prose, warns)
    errors += [f"absolute home path {m.group(0)!r}" for m in HOME_PATH.finditer(text)]
    errors += math_checks(prose)
    return errors, warns


def math_checks(prose):
    """The site renders inline math only as $`...`$ (hooks.py) and display math as $$...$$ blocks."""
    errors = []
    for n, line in enumerate(prose.splitlines(), 1):
        if line.lstrip().startswith("$$"):
            if "$$`" in line:
                errors.append(
                    f"line {n}: display math must be $$...$$ without backticks"
                )
            continue
        rest = re.sub(r"\$`[^`]*`\$", "", line)
        rest = re.sub(r"`[^`]*`", "", rest)
        if re.search(r"\$[^$\s][^$]*\$", rest):
            errors.append(f"line {n}: inline math must be written $`...`$")
    return errors


def word_checks(prose, warns):
    errors = []
    low = prose.lower()
    for pat in banned_terms():
        for hit in re.finditer(pat, low):
            ctx = prose[max(0, hit.start() - 15) : hit.end() + 15]
            errors.append(f"banned term {hit.group(0)!r} near: {ctx!r}")
    for pat in TONE_ERRORS:
        for hit in re.finditer(pat, prose):
            errors.append(f"stock phrase {hit.group(0)!r}")
    for pat in TONE_WARNS:
        for hit in re.finditer(pat, prose):
            warns.append(f"stock phrase {hit.group(0)!r}")
    for line in prose.splitlines():
        if line.startswith(("- 📎", "📎")):
            continue
        clean = LEDGER_OK.sub("", line)
        for hit in LEDGER.finditer(clean):
            ctx = clean[max(0, hit.start() - 15) : hit.end() + 15]
            errors.append(f"ledger metaphor {hit.group(0)!r} near: {ctx!r}")
    for hit in re.finditer("！", prose):
        ctx = prose[max(0, hit.start() - 15) : hit.end()]
        errors.append(f"exclamation mark near: {ctx!r}")
    inline = 0
    for line in prose.splitlines():
        if re.fullmatch(r"\s*\*\*[^*]+\*\*\s*", line):
            continue
        lead = BOLD_LEAD.match(line)
        inline += len(BOLD.findall(line[lead.end() if lead else 0 :]))
    if inline > LIMITS["max_inline_bold"]:
        errors.append(
            f"{inline} inline bold spans in prose, keep at most {LIMITS['max_inline_bold']}"
        )
    contrast = len(
        re.findall(r"(?:不是|并非|从未是|从不是)[^。！？\n]{0,40}而是", prose)
    )
    if contrast > LIMITS["max_contrast"]:
        errors.append(
            f"{contrast} 不是/并非…而是 sentences, keep at most {LIMITS['max_contrast']}"
        )
    prose_no_math = re.sub(r"\$`[^`]*`\$", "", prose)
    num_codes = NUMERIC_CODE_SPAN.findall(prose_no_math)
    if len(num_codes) > 15:
        errors.append(
            f"{len(num_codes)} plain numeric/unit inline backticks in prose, keep at most 15"
        )
    return errors


def check_index(path, strict_links=True):
    """The overview: heading, every listed article exists, figure captions match specs, word lists."""
    errors, warns = [], []
    text = path.read_text(encoding="utf-8")
    prose = strip_code(text)
    lines = text.splitlines()
    m = HEADING.match(lines[0]) if lines else None
    if not m or m.group(1) != "00" or m.group(2) != "索引":
        errors.append(f'first line must be "# {PREFIX}-00｜索引｜title"')
    errors += figure_checks(prose)[0]
    sink = errors if strict_links else warns
    for target in LINK.findall(prose):
        if not target.startswith("http") and not (BOOK / target).is_file():
            sink.append(f"link to {target} does not resolve")
    errors += word_checks(prose, warns)
    errors += math_checks(prose)
    return errors, warns


def main(argv):
    if not CONFIG.is_file():
        print(f"missing {CONFIG}: it sets the chapter prefix, stages and thresholds")
        return 2
    configure(json.loads(CONFIG.read_text(encoding="utf-8")))
    all_mode = "--all" in argv
    paths = (
        sorted(BOOK.glob("[0-9][0-9]-*.md")) + [BOOK / "README.md"]
        if all_mode
        else [Path(a).resolve() for a in argv if not a.startswith("--")]
    )
    if not paths:
        print(__doc__)
        return 2
    bad = 0
    for p in paths:
        fn = check_index if p.name == "README.md" else check_article
        errors, warns = fn(p, strict_links=all_mode)
        status = "FAIL" if errors else "OK  "
        try:
            rel = p.relative_to(ROOT)
        except ValueError:
            rel = p
        print(f"{status} {rel}")
        for e in errors:
            print(f"  ERROR {e}")
        for w in warns:
            print(f"  WARN  {w}")
        bad += bool(errors)
    print(f"{len(paths) - bad}/{len(paths)} files pass")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
