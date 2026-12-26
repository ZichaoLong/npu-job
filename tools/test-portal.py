import os,sys,time,json
from pathlib import Path
src=Path.cwd()/"source"
import tempfile
workspace=tempfile.TemporaryDirectory()
work=Path(workspace.name)
sys.path[:0]=[str(src/"web"),str(src)]
import settings
settings.SITE.update(settings.validate_site(dict(node="lab",devices=16)))
import server, service, node
from policy import Job, Policy
s=service.Service.__new__(service.Service)
s.p=Policy(time.time())
s.history=lambda key:dict(runs=[])
s.epoch="initial"
s.sharing_blocks={12:"unknown"}
s.p.offline=1<<12
node.NODE=work/"fake-node"
service.RUN=work
for i in [1,2]:
    j=Job(str(i),os.getuid(),1,1,s.p.now,mode="wait",hard=7200 if i==2 else -1,interactive=(i==1))
    s.p.submit(j)
    s.p.allocate(j,1<<(i-1))
s.queue()
q=json.loads((work/"queue.json").read_text())
for j in q["jobs"]:j["user"]="demo"
(work/"web.d").mkdir(exist_ok=True)
(work/"portal.json").write_text(json.dumps(dict(images=True,resources="/run/fixture.sock")))
server.PAGES=server.Pages(work/"web.d",Path.read_text)
server.read_queue=lambda:dict(q,at=time.time())
server.read_status=lambda:dict(queue=server.read_queue(),hardware=None,web_port=18736,ssh_alias="lab",queue_stale=False,hardware_stale=True,at=time.time())
server.resource_snapshot=lambda *args:dict(pending=True)
(work/"portal.pid").write_text(str(os.getpid()))
with server.ThreadingHTTPServer(("127.0.0.1",18736),server.Handler) as http:http.serve_forever()
