#!/usr/bin/python3 -EsB
"""Read-only HTTP interface to the same snapshot used by npu-job."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import argparse
import ipaddress
import json
from pathlib import Path
import socket
import sys

ASSETS=Path(__file__).resolve().parent
sys.path.insert(0,str(ASSETS.parent))
from pages import Pages
from guide import expand_examples
from settings import SITE, read_site
from status_data import read_queue, read_status

FILES={"/":("index.html","text/html; charset=utf-8"),"/index.html":("index.html","text/html; charset=utf-8"),
       "/rules.html":("rules.html","text/html; charset=utf-8"),
       "/web.js":("web.js","text/javascript; charset=utf-8"),"/style.css":("style.css","text/css; charset=utf-8")}
PAGES = Pages()


class Handler(BaseHTTPRequestHandler):
    server_version="NPU-job"
    def respond(self,code,kind,body):
        self.send_response(code)
        self.send_header("Content-Type",kind)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'self'; img-src 'self' data:; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        if self.command!="HEAD":
            self.wfile.write(body)
    def do_GET(self):
        path=self.path.partition("?")[0]
        if path == "/" and PAGES.home:
            path = PAGES.home
        if path in PAGES.entries:
            self.respond(200,"text/html; charset=utf-8",PAGES.page(path).encode())
            return
        if path in FILES:
            name,kind=FILES[path]
            body = (ASSETS / name).read_bytes()
            if name == "index.html":
                body = expand_examples(body.decode()).encode()
            if name.endswith(".html"):
                body = PAGES.builtin(name, body.decode()).encode()
            self.respond(200,kind,body)
        elif path in ("/api/queue","/api/status"):
            try:
                payload=read_queue() if path=="/api/queue" else read_status()
            except (OSError,ValueError,KeyError):
                self.respond(503,"application/json",b'{"error":"scheduler snapshot unavailable"}')
                return
            self.respond(200,"application/json; charset=utf-8",json.dumps(payload,ensure_ascii=False,allow_nan=False).encode())
        else:
            self.respond(404,"text/plain; charset=utf-8",b"Not found\n")
    do_HEAD=do_GET
    def log_request(self,code="-",size="-"):
        # Polls are frequent; report only failed requests without logging query strings.
        if int(code)>=400:
            self.log_error("HTTP %s %s",self.command,code)
if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site",type=Path,help="read a different site profile")
    args=parser.parse_args()
    if args.site:
        SITE.update(read_site(args.site.resolve(strict=True)))
    listen=ipaddress.ip_address(SITE["web_bind"])
    class Server(ThreadingHTTPServer):
        address_family=socket.AF_INET6 if listen.version==6 else socket.AF_INET
    with Server((str(listen),SITE["web_port"]),Handler) as server:
        server.serve_forever()
