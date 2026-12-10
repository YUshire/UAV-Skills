"""Tests for session-scoped isolation of artifacts/requests/ under concurrent sessions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from nanobot.agent.tools.filesystem import EditFileTool, ReadFileTool, WriteFileTool
from nanobot.agent.tools.shell import ExecTool
from nanobot.agent.tools.tmp_remap import remap_command, remap_path
from nanobot.providers.api_logger import reset_session_key, set_session_key


def _sid(session_key: str) -> str:
    return hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:12]


class TestSessionRequestIsolation(unittest.IsolatedAsyncioTestCase):
    def test_remap_path_and_command_edge_cases(self) -> None:
        # No active session -> untouched (backward compatible)
        tok_none = set_session_key(None)
        try:
            self.assertEqual(remap_path("artifacts/requests/ir_two_group.json"), "artifacts/requests/ir_two_group.json")
            self.assertEqual(
                remap_command("python plan.py --input-file artifacts/requests/ir_two_group.json"),
                "python plan.py --input-file artifacts/requests/ir_two_group.json",
            )
        finally:
            reset_session_key(tok_none)

        key = "1209-150000-v1-batch-2370-多机多任务"
        sid = _sid(key)
        tok = set_session_key(key)
        try:
            # Relative, ./, absolute, bare dir
            self.assertEqual(remap_path("artifacts/requests/ir_foo.json"), f"artifacts/requests/_sessions/{sid}/ir_foo.json")
            self.assertEqual(remap_path("./artifacts/requests/ir_foo.json"), f"./artifacts/requests/_sessions/{sid}/ir_foo.json")
            self.assertEqual(remap_path("/ws/artifacts/requests/ir_foo.json"), f"/ws/artifacts/requests/_sessions/{sid}/ir_foo.json")
            self.assertEqual(remap_path("artifacts/requests"), f"artifacts/requests/_sessions/{sid}")

            # Strictly idempotent
            already = f"artifacts/requests/_sessions/{sid}/ir_foo.json"
            self.assertEqual(remap_path(already), already)
            self.assertEqual(remap_path(f"/ws/{already}"), f"/ws/{already}")

            # Unrelated sibling / prefix names untouched
            self.assertEqual(remap_path("artifacts/requests_backup/ir_foo.json"), "artifacts/requests_backup/ir_foo.json")
            self.assertEqual(remap_path("my_artifacts/requests/ir_foo.json"), "my_artifacts/requests/ir_foo.json")

            # Shell command variations
            self.assertEqual(
                remap_command("python plan.py --input-file artifacts/requests/ir_foo.json"),
                f"python plan.py --input-file artifacts/requests/_sessions/{sid}/ir_foo.json",
            )
            self.assertEqual(
                remap_command("python plan.py --input-file=artifacts/requests/ir_foo.json"),
                f"python plan.py --input-file=artifacts/requests/_sessions/{sid}/ir_foo.json",
            )
            self.assertEqual(
                remap_command("python plan.py --input-file '/ws/artifacts/requests/ir_foo.json'"),
                f"python plan.py --input-file '/ws/artifacts/requests/_sessions/{sid}/ir_foo.json'",
            )
            self.assertEqual(
                remap_command(f"python plan.py --input-file {already}"),
                f"python plan.py --input-file {already}",
            )
            self.assertEqual(
                remap_command("cat artifacts/requests_backup/ir_foo.json"),
                "cat artifacts/requests_backup/ir_foo.json",
            )
        finally:
            reset_session_key(tok)

    async def test_16_concurrent_sessions_same_request_filename_no_overwrite(self) -> None:
        """Simulate chat_multi.py CONCURRENCY=16 writing & exec'ing the exact same filename."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            write_tool = WriteFileTool(workspace=tmp_path, allowed_dir=tmp_path)
            edit_tool = EditFileTool(workspace=tmp_path, allowed_dir=tmp_path)
            read_tool = ReadFileTool(workspace=tmp_path, allowed_dir=tmp_path)
            exec_tool = ExecTool(working_dir=str(tmp_path), restrict_to_workspace=True)
            shared_name = "artifacts/requests/ir_two_group_patrol_search.json"

            async def worker(idx: int) -> None:
                key = f"1209-151000-v1-batch-{idx:03d}-多机多任务-{idx}"
                tok = set_session_key(key)
                try:
                    uav = f"UAV-{idx:03d}"
                    payload = json.dumps({"worker": idx, "uav": uav, "stage": "init"})
                    w_res = await write_tool.execute(path=shared_name, content=payload)
                    self.assertIn("Successfully wrote", w_res)
                    # Yield across event loop so all 16 workers overlap between write/edit/read/exec
                    await asyncio.sleep(0.02)

                    e_res = await edit_tool.execute(path=shared_name, old_text='"stage": "init"', new_text='"stage": "edited"')
                    self.assertNotIn("Error", e_res, e_res)
                    await asyncio.sleep(0.02)

                    r_res = await read_tool.execute(path=shared_name)
                    self.assertIn(uav, r_res)
                    self.assertIn('"stage": "edited"', r_res)

                    cmd = (
                        f"python3 -c \"import json; "
                        f"d=json.load(open('{shared_name}')); "
                        f"print(d['worker'], d['uav'], d['stage'])\""
                    )
                    x_res = await exec_tool.execute(command=cmd)
                    self.assertIn(f"{idx} {uav} edited", x_res, f"worker {idx} cross-contaminated: {x_res}")
                finally:
                    reset_session_key(tok)

            await asyncio.gather(*(worker(i) for i in range(16)))
            # Verify 16 isolated session subdirectories exist
            sess_dirs = list((tmp_path / "artifacts" / "requests" / "_sessions").iterdir())
            self.assertEqual(len(sess_dirs), 16)


if __name__ == "__main__":
    unittest.main()
