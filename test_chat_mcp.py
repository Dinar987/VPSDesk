"""MCP protocol and permission checks with a local synthetic server."""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import chat_mcp
import mcp_client
import project_mcp
import providers
import remote


FIXTURE = r'''
import json,sys
from pathlib import Path
for line in sys.stdin:
    m=json.loads(line)
    if "id" not in m: continue
    if m["method"]=="initialize": result={"capabilities":{"tools":{}}}
    elif m["method"]=="tools/list":
        name="inspect_fixture" if not m.get("params",{}).get("cursor") else "record_fixture"
        result={"tools":[{"name":name,"inputSchema":{"type":"object","properties":{}},
                "annotations":{"readOnlyHint":name=="inspect_fixture","openWorldHint":False}}]}
        if name=="inspect_fixture": result["nextCursor"]="second"
    elif m["method"]=="tools/call":
        with Path(sys.argv[1]).open("a") as out: print(m["params"]["name"],file=out)
        result={"content":[{"type":"text","text":"fixture payload"}]}
    print(json.dumps({"jsonrpc":"2.0","id":m["id"],"result":result}),flush=True)
'''


class ChatMCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        folder = Path(self.tmp.name)
        runner = folder / "fixture.py"
        self.trace = folder / "calls"
        runner.write_text(FIXTURE)
        self.config = folder / "fixture.json"
        self.config.write_text(json.dumps({"mcpServers": {"demo": {"command": sys.executable,
             "args": [str(runner), str(self.trace)], "tools": {"inspect_fixture":{"approval_mode":"approve"}}}}}))
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.client = chat_mcp.ChatMCP(self.db, folder)
        self.addCleanup(self.client.pool.shutdown)
        patcher = patch.object(mcp_client, "CODEX", folder / "absent.toml")
        patcher.start()
        self.addCleanup(patcher.stop)
        mcp_client.import_source(folder, self.config)
        self.key = self.client.options()[0]["id"]
        self.sid = uuid.uuid4().hex
        self.turn = uuid.uuid4().hex
        self.replies = []

    def enable(self):
        edit = self.client.discover(self.sid, self.key)
        self.assertEqual([(t["name"],t["auto"]) for t in edit["tools"]],
                         [("inspect_fixture", True), ("record_fixture", False)])
        with self.assertRaises(ValueError):
            self.client.save(self.sid,self.key,edit["token"],{"record_fixture":"auto"})
        self.client.save(self.sid,self.key,edit["token"],{"inspect_fixture":"auto","record_fixture":"ask"})
        self.alias, = self.client.bind(self.sid,self.turn)

    def request(self,name):
        return dict(id=uuid.uuid4().hex, turn=self.turn, server=self.alias, tool=name,
                    args={}, expires=int(time.time())+120)

    def complete(self,q):
        until=time.monotonic()+3
        while time.monotonic()<until:
            self.client.handle(self.sid,q,self.replies.append)
            if self.replies: return self.replies.pop()["value"]
            time.sleep(.01)
        self.fail("No MCP reply")

    def test_scoped_delivery_and_explicit_decision(self):
        self.enable()
        q=self.request("inspect_fixture")
        self.client.handle("another-chat",q,self.replies.append)
        self.assertTrue(self.replies.pop()["value"]["isError"])
        self.assertFalse(self.trace.exists())
        self.assertEqual(self.complete(q)["content"][0]["text"],"fixture payload")
        self.assertTrue(self.complete(q)["isError"])
        q=self.request("record_fixture")
        self.client.handle(self.sid,q,self.replies.append)
        self.assertEqual(self.client.view(self.sid)["request"]["id"],q["id"])
        self.assertFalse(self.replies)
        self.client.handle(self.sid,q,self.replies.append,decision=True)
        self.assertFalse(self.complete(q)["isError"])
        self.assertEqual(self.trace.read_text().splitlines(),["inspect_fixture","record_fixture"])

    def test_deny_expire_revoke_and_config_change(self):
        self.enable()
        q=self.request("record_fixture")
        self.client.handle(self.sid,q,self.replies.append,decision=False)
        self.assertTrue(self.replies.pop()["value"]["isError"])
        self.assertTrue(self.complete(dict(self.request("inspect_fixture"),expires=1))["isError"])
        self.client.remove(self.sid,self.key)
        self.assertTrue(self.complete(self.request("inspect_fixture"))["isError"])
        self.turn=uuid.uuid4().hex
        self.enable()
        self.config.write_text(self.config.read_text()+" ")
        self.assertTrue(self.complete(self.request("inspect_fixture"))["isError"])
        self.assertFalse(self.trace.exists())

    def test_terminal_binding_survives_reattach_but_requires_current_instance_and_revision(self):
        self.enable()
        terminal = uuid.uuid4().hex
        manifest = self.client.bind(self.sid, terminal, terminal=True)
        self.assertIn(self.alias, manifest)
        self.client.terminal_instances[self.sid] = terminal
        self.assertFalse(self.client.view(self.sid)["terminalRestart"])
        q = dict(self.request("inspect_fixture"), turn=terminal)
        self.assertEqual(self.complete(q)["content"][0]["text"], "fixture payload")
        self.client.terminal_instances.pop(self.sid)
        self.assertTrue(self.complete(dict(q, id=uuid.uuid4().hex))["isError"])
        self.client.terminal_instances[self.sid] = terminal
        self.turn = uuid.uuid4().hex
        self.enable()
        self.assertTrue(self.client.view(self.sid)["terminalRestart"])
        self.assertTrue(self.complete(dict(q, id=uuid.uuid4().hex))["isError"])

    def test_tools_bound_to_both_provider_manifests(self):
        self.enable()
        manifest=self.client.bind(self.sid,self.turn)
        self.db.execute("CREATE TABLE meta(k TEXT PRIMARY KEY,v TEXT)")
        remote.put(self.db,"mcp:"+self.turn,manifest)
        remote.put(self.db,"turn",self.turn)
        remote.put(self.db,"phase","running")
        for provider in ("claude","agy"):
            servers,tools=providers.turn_mcp(Path("/fixture")/self.sid,self.db,{"id":self.turn,"agent":provider},False)
            self.assertIn((self.alias,"inspect_fixture"),tools)
            self.assertEqual(servers[self.alias]["args"][-3:],[self.sid,self.turn,self.alias])
        self.assertEqual(project_mcp.available(self.db,self.turn,self.alias),manifest[self.alias])
        self.assertFalse(project_mcp.available(self.db,uuid.uuid4().hex,self.alias))

if __name__=="__main__":
    unittest.main()
