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
from guide import QOS_DESCRIPTIONS, expand_examples
import settings

# Documentation describes the full supported range, including an uninstalled checkout.
settings.SITE = dict(settings.defaults(), devices=settings.MAX_DEVICES)
from policy import QOS, public_rules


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
    values = dict(rules, guarantee_table=table, qos_rows=rows, target_minutes=rules["terminal_target"]//60,
                  interactive_minutes=rules["interactive_seconds"]//60, window_hours=rules["deferral_window"]//3600)
    template = (ROOT / "manuals/user.md.in").read_text()
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values[m[1]]), expand_examples(template))


def overview_page():
    page = (ROOT / "source/web/index.html").read_text()
    rows = "\n".join(f"          <dt><code>{escape(name)}</code></dt><dd>{escape(description)}</dd>"
                     for name, description in QOS_DESCRIPTIONS.items())
    page, count = re.subn(r'(?<=<dl class="guide-choices">)\n.*?(?=\n        </dl>)',
                          lambda _: "\n" + rows, page, flags=re.S)
    if count != 1:
        raise ValueError("expected one QoS list on the dashboard")
    section = manual().split("## 使用 Podman 镜像\n", 1)[1].split("\n## ", 1)[0]
    html = MarkdownIt("commonmark", {"html": False}).enable("table").render(section)
    start, detail = html.split("<table>", 1)
    article = ('<article id="guide-image"><h2>使用 Podman 镜像</h2>\n' + start +
               '<details><summary>进入、重排与保存</summary><div class="scroll"><table>' +
               detail.replace("</table>", "</table></div>") + '</details></article>')
    page,count = re.subn(r'<article id="guide-image">.*?</article>', lambda _: article, page, flags=re.S)
    if count != 1:
        raise ValueError("expected one container section")
    return page


def rules_page():
    text = (ROOT / "manuals/design.md").read_text()
    text = text.split("\n### 8. ", 1)[0].split("\n", 1)[1]
    sections = re.split(r"^### (.+)$", text, flags=re.M)
    doc = MarkdownIt("commonmark", {"html": False}).enable("table")
    menu, body = [], []
    for i in range(1, len(sections), 2):
        title, section = sections[i:i+2]
        anchor = f"topic-{(i+1)//2}"
        menu.append(f'<a href="#{anchor}">{escape(title)}</a>')
        section = section.split("\n## ", 1)[0]
        env = {}
        tokens = doc.parse(section, env)
        for token in tokens:
            if token.type in ("th_open", "td_open") and token.attrGet("style") == "text-align:right":
                del token.attrs["style"]
                token.attrSet("class", "numeric")
        html = doc.renderer.render(tokens, doc.options, env)
        body.append(f'<article id="{anchor}"><h2>{escape(title)}</h2>{html}</article>')
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>规则与示例 · NPU 作业</title><link rel="icon" href="data:,"><link rel="stylesheet" href="style.css"></head>
<body><header><div class="top"><a class="brand" href="./#overview">NPU 作业</a><nav aria-label="页面">
<a href="./#overview">集群概览</a><a href="./#guide">作业手册</a><a href="rules.html" aria-current="page">规则与示例</a>
</nav></div></header><main><h1>规则与示例</h1><div class="guide rules"><aside aria-label="目录">
{''.join(menu)}</aside><div>{''.join(body)}</div></div></main></body></html>
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if QOS_DESCRIPTIONS.keys() != QOS.keys():
        raise SystemExit("document every selectable QoS in source/guide.py")
    for name, result in (("manuals/user.md", manual()), ("source/web/index.html", overview_page()),
                         ("source/web/rules.html", rules_page())):
        path = ROOT / name
        if args.check:
            if path.read_text() != result:
                raise SystemExit(f"Regenerate {name} with tools/render-guides.py")
        else:
            path.write_text(result)
