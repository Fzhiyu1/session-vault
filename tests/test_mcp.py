import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from session_vault.archive import Archive
from session_vault.search import index


@unittest.skipUnless(
    importlib.util.find_spec("mcp") and shutil.which("restic"), "needs mcp and restic"
)
class LocalServer(unittest.IsolatedAsyncioTestCase):
    async def test_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            p = home / ".claude/projects/demo/example.jsonl"
            p.parent.mkdir(parents=True)
            p.write_text(
                json.dumps({"message": {"role": "user", "content": "orange sample"}}) + "\n"
            )
            vault = Archive(home / "state", home / "key")
            vault.init()
            vault.capture(home, "test")
            list(index(vault))
            # A read-only client needs neither the repository nor its key.
            os.rename(vault.key, home / "offline")
            params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-B",
                    "-m",
                    "session_vault",
                    "--state",
                    str(vault.state),
                    "--key",
                    str(vault.key),
                    "mcp",
                ],
            )
            async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
                await client.initialize()
                tools = (await client.list_tools()).tools
                self.assertEqual(
                    {t.name for t in tools}, {"vault_search", "vault_coverage", "vault_context"}
                )
                self.assertTrue(all(t.annotations.readOnlyHint for t in tools))
                result = await client.call_tool("vault_search", {"query": "orange"})
                self.assertFalse(result.isError)
                ref = result.structuredContent["result"][0]["ref"]
                data = await client.call_tool("vault_context", {"ref": ref})
                self.assertEqual(data.structuredContent["result"][0]["text"], "orange sample")
                summary = await client.call_tool("vault_coverage", {})
                self.assertEqual(summary.structuredContent["result"][0]["messages"], 1)
