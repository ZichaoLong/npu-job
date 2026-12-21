"""Optional administrator-authored static HTML fragments, loaded at startup."""

from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import stat
import sys


class Fragment(HTMLParser):
    tags = set(
        (
            "h1 h2 h3 h4 article section aside div span p pre code kbd br "
            "a ul li ol dl dt dd strong b i em small table thead tbody tr th td "
            "details summary blockquote"
        ).split()
    )

    def __init__(self, hosts=()):
        self.hosts = hosts
        super().__init__()
        self.parts = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.tags:
            raise ValueError("unsupported tag " + tag)
        fields = []
        for key, value in attrs:
            if key == "href" and tag == "a":
                url = value or ""
                allowed = re.fullmatch(
                    r"(?:/(?:index|guide|images|rules)\.html|/[a-z][a-z0-9-]*/|/)(?:#[A-Za-z0-9_-]+)?|#[A-Za-z0-9_-]+",
                    url,
                )
                https = re.fullmatch(r"https://([a-z0-9.-]+)(?:/[a-zA-Z0-9._/-]*)?", url)
                if https and https[1] in self.hosts:
                    allowed = True
                    fields.append(' rel="noreferrer noopener"')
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


def resource_columns(raw):
    """Bounded, numeric usage/limit pairs. No templates, paths or HTML."""
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("invalid resource columns")
    columns = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("invalid column")
        c = dict(unit="", scale=1, precision=0, hint="", pool=False, warn=None, source="scratch")
        c.update(item)
        if (set(c) != {"key","slot","label","unit","scale","precision","hint","pool","warn","source"}
                or not isinstance(c["key"], str) or not re.fullmatch("[a-z][a-z0-9_]{0,30}", c["key"])
                or c["key"] in {x["key"] for x in columns}
                or c["slot"] not in ("storage","cpu")
                or (c["slot"] == "cpu" and any(x["slot"] == "cpu" for x in columns))
                or c["source"] not in ("scratch","threads")
                or type(c["pool"]) is not bool
                or type(c["precision"]) is not int or not 0 <= c["precision"] <= 3
                or type(c["scale"]) not in (int,float) or not 0 < c["scale"] <= 2**30
                or (c["warn"] is not None and
                    (type(c["warn"]) not in (int,float) or not 0 < c["warn"] <= 1))):
            raise ValueError("invalid column options")
        for key, limit in (("unit",12),("label",20),("hint",128)):
            v = c[key]
            if not isinstance(v,str) or len(v)>limit or not v.isprintable() or "<" in v or ">" in v:
                raise ValueError("invalid column text")
        if not c["label"].strip():
            raise ValueError("empty column name")
        columns.append(c)
    return columns


class Pages:
    def __init__(self, directory=Path("/etc/npu-job/web.d"), read=trusted_text):
        config = directory.parent / "portal.json"
        self.title = "NPU 作业"
        self.images = (directory.parent / "containers.json").is_file()
        self.metrics = None
        self.display_name_label = None
        self.columns = []
        self.accounts_first = self.show_node = False
        self.hosts = []
        if config.exists():
            try:
                opts = json.loads(read(config))
                title, hosts = opts.get("title", self.title), opts.get("links", [])
                images, metrics = opts.get("images", self.images), opts.get("resources")
                label = opts.get("display_name_label")
                if (
                    set(opts) - {"title", "links", "images", "resources", "display_name_label", "resource_columns", "accounts_first", "show_node"}
                    or not isinstance(title, str)
                    or not 1 <= len(title.strip()) <= 40
                    or type(images) is not bool
                    or not isinstance(hosts, list)
                    or not all(re.fullmatch("[a-z0-9.-]+", h) for h in hosts)
                    or metrics is not None
                    and not re.fullmatch("/run/[A-Za-z0-9_-]+[.]sock", metrics)
                    or label is not None
                    and (not isinstance(label, str) or not label.isprintable() or not 1 <= len(label.strip()) <= 24)
                ):
                    raise ValueError("invalid options")
                if any(type(opts.get(k, False)) is not bool for k in ("accounts_first", "show_node")):
                    raise ValueError("invalid monitor display settings")
                self.accounts_first = bool(metrics) and opts.get("accounts_first", False)
                self.show_node = opts.get("show_node", False)
                self.title, self.hosts = escape(title), hosts
                self.images, self.metrics = images, metrics
                self.display_name_label = label.strip() if label and metrics else None
                if metrics:
                    self.columns = resource_columns(opts.get("resource_columns", []))
            except (OSError, ValueError, TypeError, AttributeError, RuntimeError) as err:
                print(f"Ignoring invalid portal settings: {err}", file=sys.stderr)
        self.entries = {}
        self.home = None
        for file in sorted(directory.glob("*.json")):
            try:
                entry = json.loads(read(file))
                if not isinstance(entry, dict) or set(entry) - {
                    "title",
                    "path",
                    "directory",
                    "position",
                    "homepage",
                }:
                    raise ValueError("invalid page settings")
                title, url = entry["title"], entry["path"]
                pos, home = entry.get("position", 4), entry.get("homepage", False)
                if (
                    not re.fullmatch(r"/[a-z][a-z0-9-]{0,40}/", url)
                    or url in self.entries
                    or url == "/api/"
                    or not isinstance(title, str)
                    or not 1 <= len(title.strip()) <= 32
                    or type(pos) is not int
                    or not 0 <= pos <= 4
                    or type(home) is not bool
                    or home
                    and self.home
                ):
                    raise ValueError("duplicate or invalid page")
                body = Fragment(self.hosts).render(read(Path(entry["directory"]) / "index.html"))
                self.entries[url] = (pos, escape(title), body)
                if home:
                    self.home = url
            except (OSError, KeyError, TypeError, ValueError, RuntimeError) as err:
                print(f"Skipping {file.name}: {err}", file=sys.stderr)

    def tabs(self):
        # Positions refer to slots, so disabling an optional manual leaves
        # site pages on their chosen side of the remaining entries.
        core = [
            ("/index.html", "集群概览"),
            ("/guide.html", "作业手册"),
            ("/images.html", "镜像手册") if self.images else None,
            ("/rules.html", "NPU 调度规则"),
        ]
        for pos, tab in enumerate(core + [None]):
            for url, (slot, title, _) in self.entries.items():
                if pos == slot:
                    yield url, title
            if tab:
                yield tab

    def page(self, url, body=None):
        if body is None:
            body = self.entries[url][2]
        tabs = dict(self.tabs())
        nav = []
        for path, name in tabs.items():
            current = ' aria-current="page"' if path == url else ""
            nav.append(f'<a href="{path}"{current}>{name}</a>')
        app = ""
        if url in ("/index.html", "/guide.html"):
            app = '<script defer src="/web.js"></script>'
        if url == "/index.html":
            if self.accounts_first:
                tab = '<a href="#accounts">账户资源</a>'
                body = body.replace(tab, "").replace('aria-label="监控面板">', 'aria-label="监控面板">' + tab)
            if self.show_node:
                body = body.replace('id="node" hidden', 'id="node"')
            app += '<script defer src="/monitor.js"></script>'
        return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{tabs[url]} · {self.title}</title><link rel="icon" href="data:,"><link rel="stylesheet" href="/style.css">
<script defer src="/portal.js"></script>{app}</head>
<body><header><div class="top"><a class="brand" href="/">{self.title}</a>
<nav aria-label="页面">{"".join(nav)}</nav></div></header>
<main>{body}</main></body></html>"""
