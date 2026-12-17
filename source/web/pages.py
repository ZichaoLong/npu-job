"""Optional administrator-authored static HTML fragments, loaded at startup."""
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import stat
import sys


class Fragment(HTMLParser):
    tags = set(("h1 h2 h3 h4 article section aside div span p pre code kbd br "
                "a ul li ol dl dt dd strong b i em small table thead tbody tr th td "
                "details summary blockquote").split())

    def __init__(self):
        super().__init__()
        self.parts = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.tags:
            raise ValueError("unsupported tag " + tag)
        fields = []
        for key, value in attrs:
            if key == "href" and tag == "a":
                allowed = re.fullmatch(r"(?:/index\.html|/rules\.html|/[a-z][a-z0-9-]*/)?#[a-zA-Z0-9_-]+", value or "")
            elif key in ("id", "class"):
                allowed = re.fullmatch("[a-zA-Z][a-zA-Z0-9_ -]*", value or "")
            else:
                allowed = False
            if not allowed:
                raise ValueError("unsupported attribute " + key)
            fields.append(f' {key}="{escape(value)}"')
        self.parts.append(f"<{tag}{''.join(fields)}>")
        if tag != "br":
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            raise ValueError("unbalanced HTML fragment")
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(escape(data, quote=False))

    def render(self, html):
        self.feed(html)
        self.close()
        if self.stack:
            raise ValueError("unclosed HTML tag")
        return "".join(self.parts)


def trusted_text(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("use a canonical absolute path, without symlinks")
    for item in (path, *path.parents):
        info = item.lstat()
        if info.st_uid or info.st_mode & 0o022:
            raise ValueError("only administrator-owned files and directories are supported")
    if not stat.S_ISREG(path.stat().st_mode) or path.stat().st_size > 512 * 1024:
        raise ValueError("expected a regular file up to 512 KiB")
    return path.read_text(encoding="utf-8")


class Pages:
    def __init__(self, directory=Path("/etc/npu-job/web.d"), read=trusted_text):
        self.entries = {}
        self.home = None
        for file in sorted(directory.glob("*.json")):
            try:
                entry = json.loads(read(file))
                if not isinstance(entry, dict) or set(entry) - {"title", "path", "directory", "position", "homepage"}:
                    raise ValueError("invalid page settings")
                title, url = entry["title"], entry["path"]
                pos, home = entry.get("position", 3), entry.get("homepage", False)
                if (not re.fullmatch(r"/[a-z][a-z0-9-]{0,40}/", url) or url in self.entries or url == "/api/"
                        or not isinstance(title, str) or not 1 <= len(title.strip()) <= 32
                        or type(pos) is not int or not 0 <= pos <= 3 or type(home) is not bool or home and self.home):
                    raise ValueError("duplicate or invalid page")
                body = Fragment().render(read(Path(entry["directory"]) / "index.html"))
                self.entries[url] = (pos, escape(title), body)
                if home:
                    self.home = url
            except (OSError, KeyError, TypeError, ValueError, RuntimeError) as err:
                print(f"Skipping {file.name}: {err}", file=sys.stderr)

    def nav(self, current):
        items = []
        tabs = [("/index.html#overview", "集群概览", "overview"),
                ("/index.html#guide", "作业手册", "guide"), ("/rules.html", "规则与示例", "")]
        for n in range(4):
            for url, (pos, title, _) in self.entries.items():
                if pos == n:
                    items.append((url, title, ""))
            if n < len(tabs):
                items.append(tabs[n])
        links = []
        for url, title, key in items:
            attrs = ' aria-current="page"' if current == url else ""
            if key and current == "/index.html":
                attrs += f' id="tab-{key}"'
                url = "#" + key
            links.append(f'<a href="{url}"{attrs}>{title}</a>')
        return '<nav aria-label="页面">' + "".join(links) + "</nav>"

    def builtin(self, name, text):
        if not self.entries:
            return text
        return re.sub(r'<nav aria-label="页面">.*?</nav>', lambda _: self.nav("/" + name),
                      text, count=1, flags=re.S).replace('href="./#overview"', 'href="/index.html#overview"')

    def page(self, url):
        _, title, body = self.entries[url]
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><link rel="icon" href="data:,"><link rel="stylesheet" href="/style.css"></head>
<body><header><div class="top"><a class="brand" href="/index.html#overview">NPU 作业</a>
{self.nav(url)}</div></header><main>{body}</main></body></html>"""
