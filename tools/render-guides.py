#!/usr/bin/env python3
"""Render the user manual, the dashboard QoS descriptions and the detailed rules."""
import argparse
from html import escape
from itertools import groupby
from pathlib import Path
import re
import sys

from markdown_it import MarkdownIt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "source"))
from guide import OUTCOMES, QOS_DESCRIPTIONS, expand_examples
import settings

# Documentation describes the full supported range, including an uninstalled checkout.
settings.SITE = dict(settings.defaults(), devices=settings.MAX_DEVICES)
from policy import QOS, public_rules


def outcomes():
    rows = ["| 作业停止原因 | 接下来会怎样 |", "|---|---|"]
    return "\n".join(rows + [f"| {cause} | {action} |" for cause, action in OUTCOMES.values()])


def manual():
    rules = public_rules()
    labels, durations = [], []
    for seconds, group in groupby(enumerate(rules["guarantees"], 1), key=lambda row: row[1]):
        sizes = [size for size, _ in group]
        label = str(sizes[0]) if len(sizes) == 1 else f"{sizes[0]}–{sizes[-1]}"
        if sizes[-1] == settings.MAX_DEVICES:
            label = f"{sizes[0]} 及以上"
        labels.append(label)
        durations.append(f"{seconds//3600}h" if seconds % 3600 == 0 else f"{seconds//60}m")
    table = "\n".join("| " + " | ".join(row) + " |" for row in (
        ["申请的逻辑 Device 数", *labels], ["---", *(["---:"] * len(labels))],
        ["`standard` 和 `priority` 各自的每轮同档保障", *durations]))
    rows = "\n".join(f"| `{name}` | {description} |" for name, description in QOS_DESCRIPTIONS.items())
    values = dict(rules, outcomes=outcomes(), guarantee_table=table, qos_rows=rows, target_minutes=rules["terminal_target"]//60,
                  interactive_minutes=rules["interactive_seconds"]//60, window_hours=rules["deferral_window"]//3600)
    template = (ROOT / "manuals/user.md.in").read_text()
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values[m[1]]), expand_examples(template))


def guide_page():
    page = (ROOT / "source/web/guide.html").read_text()
    rows = "\n".join(f"          <dt><code>{escape(name)}</code></dt><dd>{escape(description)}</dd>"
                     for name, description in QOS_DESCRIPTIONS.items())
    page, count = re.subn(r'(?<=<dl class="guide-choices">)\n.*?(?=\n        </dl>)',
                          lambda _: "\n" + rows, page, flags=re.S)
    if count != 1:
        raise ValueError("expected one QoS list on the dashboard")
    table = MarkdownIt("commonmark").enable("table").render(outcomes())
    page, count = re.subn(r"<!--outcomes-->.*?<!--/outcomes-->",
                          lambda _: "<!--outcomes-->" + table + "<!--/outcomes-->", page, flags=re.S)
    if count != 1:
        raise ValueError("expected one job outcome table")
    return page


def images_page():
    text = expand_examples((ROOT / "manuals/images.md.in").read_text())
    sections = re.split(r"^## (.+)$", text.replace("](user.md)", "](/guide.html)").replace("](/guide.html)中的", "](/guide.html#guide-recovery)中的"), flags=re.M)
    doc = MarkdownIt("commonmark", {"html": False}).enable("table")
    def chapter(section):
        main, *notes = re.split(r"^### (.+)$", section, flags=re.M)
        return doc.render(main) + "".join(
            f"<details><summary>{escape(summary)}</summary>{doc.render(note)}</details>"
            for summary, note in zip(notes[::2], notes[1::2]))
    if len(sections) != 13:
        raise ValueError("update the stable anchors for image manual sections")
    intro = doc.render(sections[0].split("\n", 1)[1])
    nav, body = [], []
    for key, title, section in zip(("run","mount","connect","save","resume","export"),
                                   sections[1::2], sections[2::2]):
        nav.append(f'<a href="#{key}">{escape(title)}</a>')
        body.append(f'<article id="{key}"><h2>{escape(title)}</h2>{chapter(section)}</article>')
    return f"""<h1>镜像手册</h1>
<div class="guide rules"><aside aria-label="手册目录">{''.join(nav)}</aside>
<div><div class="intro">{intro}</div>{''.join(body)}</div></div>
"""


def rules_page():
    text = (ROOT / "manuals/design.md").read_text()
    text = text.split("\n### 8. ", 1)[0].split("\n", 1)[1]
    sections = re.split(r"^### (.+)$", text, flags=re.M)
    doc = MarkdownIt("commonmark", {"html": False}).enable("table")
    menu, body = [], []
    short = ["账户权限与 QoS", "作业申请与设备分配", "保障、交互和重排", "公平排队与个人限额",
             "回填与多卡作业留位", "抢占与作业回收", "调度信息与统计依据"]
    if len(sections) != 1 + (2 + len(short)) * 2:
        raise ValueError("review detailed scheduling topics")
    for i in range(1, len(sections), 2):
        title, section = sections[i:i+2]
        anchor = f"topic-{(i+1)//2}"
        number = (i + 1) // 2
        if number > 2:
            title = short[number - 3]
        menu.append(f'<a href="#{anchor}">{escape(title)}</a>')
        section = section.split("\n## ", 1)[0]
        env = {}
        tokens = doc.parse(section, env)
        for token in tokens:
            if token.type in ("th_open", "td_open") and token.attrGet("style") == "text-align:right":
                del token.attrs["style"]
                token.attrSet("class", "numeric")
        html = doc.renderer.render(tokens, doc.options, env)
        if number <= 2:
            body.append(f'<article id="{anchor}"><h2>{escape(title)}</h2>{html}</article>')
        else:
            if number == 3:
                body.append('<div id="topics"><h2>详细规则与示例</h2>'
                            '<button type="button" id="toggle-topics" hidden>全部展开</button></div>')
            body.append(f'<article class="topic"><details id="{anchor}">'
                        f'<summary>{escape(title)}</summary>{html}</details></article>')
    return f"""<h1>NPU 作业调度规则与示例</h1><div class="guide rules"><aside aria-label="目录">
{''.join(menu)}</aside><div>{''.join(body)}</div></div>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if QOS_DESCRIPTIONS.keys() != QOS.keys():
        raise SystemExit("document every selectable QoS in source/guide.py")
    for name, result in (("manuals/user.md", manual()), ("source/web/guide.html", guide_page()),
                         ("manuals/npu-job-images.md", expand_examples((ROOT / "manuals/images.md.in").read_text())),
                         ("source/web/images.html", images_page()), ("source/web/rules.html", rules_page())):
        path = ROOT / name
        if args.check:
            if path.read_text() != result:
                raise SystemExit(f"Regenerate {name} with tools/render-guides.py")
        else:
            path.write_text(result)
