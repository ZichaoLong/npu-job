import contextlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import fixture
import interactive_session
import reporting

class Experience(unittest.TestCase):
    def test_wait_reminder_does_not_cancel(self):
        proc=Mock()
        proc.wait.side_effect=[subprocess.TimeoutExpired("srun",600),0]
        job=dict(key="10",uid=1001,interactive=True,state="pending",reason="等待 Device 3")
        output=io.StringIO()
        with patch.object(interactive_session,"existing_job",return_value=None), \
                patch.object(interactive_session.subprocess,"Popen",return_value=proc), \
                patch.object(interactive_session.signal,"signal"), \
                patch.object(interactive_session.os,"getuid",return_value=1001), \
                patch.object(interactive_session,"read_queue",return_value={"jobs":[job]}), \
                contextlib.redirect_stderr(output):
            self.assertEqual(interactive_session.launch(Path("/test/srun"),[],[],{}),0)
        self.assertIn("已等 10 分钟 · Job 10 · 等待 Device 3",output.getvalue())
        proc.terminate.assert_not_called()

    def test_distinguishes_loan_formal_allocation_and_prompt(self):
        db=sqlite3.connect(":memory:")
        db.execute("CREATE TABLE event(seq INTEGER PRIMARY KEY,at REAL,kind TEXT,job TEXT,data TEXT)")
        def event(at,kind,key,**data):
            db.execute("INSERT INTO event(at,kind,job,data) VALUES(?,?,?,?)",(at,kind,key,json.dumps(data)))
        for key in ("1","2","3"):
            event(0,"submit",key,qos="standard",tier=3,n=2,mask=0,interactive=key!="1",submitted=0)
        event(3,"start","1",loan=True,actual_start=3)
        event(250,"start","2",loan=False,actual_start=250)
        event(599,"terminal_ready","2")
        event(250,"interactive_preference","2",actual_start=250,displaced=[{"job":"1","uid":5}])
        event(850,"promote","1")
        result=reporting.summarize(db,0,1000)
        row=result["experience"]["standard/1-2/any"]
        self.assertEqual((row["terminal_within_10m_fraction"],row["no_prompt_observed"]),(.5,1))
        self.assertEqual(row["first_formal_wait"]["p95_s"],850)
        self.assertEqual(result["preference_events"][0]["scripts"],["1"])

if __name__=="__main__":
    unittest.main()
