import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import app
import workspaces


class WorkspaceModuleTests(unittest.TestCase):
    def test_default_root_is_outside_forge_and_overridable(self):
        with patch.dict(os.environ, {"FORGE_WORKSPACES": ""}):
            self.assertEqual(workspaces.workspaces_root(), Path.home() / "ForgeWorkspaces")
            self.assertFalse(workspaces.is_forge_folder(workspaces.workspaces_root()))
        with patch.dict(os.environ, {"FORGE_WORKSPACES": "/tmp/somewhere"}):
            self.assertEqual(workspaces.workspaces_root(), Path("/tmp/somewhere"))

    def test_new_workspace_is_created_named_after_task_and_unique(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = workspaces.new_workspace("Build a web with scrolling animation!", Path(tmp))
            b = workspaces.new_workspace("Build a web with scrolling animation!", Path(tmp))
            self.assertTrue(a.is_dir() and b.is_dir())
            self.assertNotEqual(a, b)
            self.assertTrue(a.name.startswith("build-a-web-with-scrolling-"), a.name)
            self.assertEqual(a.parent, Path(tmp).resolve())

    def test_empty_task_still_gets_a_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(workspaces.new_workspace("", Path(tmp)).name.startswith("chat-"))

    def test_forge_own_folder_is_detected(self):
        forge = Path(app.__file__).resolve().parents[1]
        self.assertTrue(workspaces.is_forge_folder(forge))
        self.assertTrue(workspaces.is_forge_folder(forge / "src"))
        self.assertFalse(workspaces.is_forge_folder(tempfile.gettempdir()))
        self.assertFalse(workspaces.is_forge_folder(forge.parent / "somewhere-else"))


class AppWorkspaceChoiceTests(unittest.TestCase):
    def stub(self):
        calls = SimpleNamespace(saved=0, shown=[])
        stub = SimpleNamespace(
            _save_conversations=lambda: setattr(calls, "saved", calls.saved + 1),
            _set_workspace=lambda p: calls.shown.append(p))
        return stub, calls

    def test_first_task_creates_a_folder_outside_forge_and_remembers_it(self):
        stub, calls = self.stub()
        conv = {"title": "New chat"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FORGE_WORKSPACES": tmp}):
            first = app.App._workspace_for_task(stub, conv, "build a todo app")
            self.assertTrue(first.is_dir())
            self.assertFalse(workspaces.is_forge_folder(first))
            self.assertEqual(conv["workspace"], str(first))
            again = app.App._workspace_for_task(stub, conv, "now add a login page")
            self.assertEqual(again, first)                       # same chat, same folder
            other = app.App._workspace_for_task(stub, {"title": "x"}, "build a todo app")
            self.assertNotEqual(other, first)                    # another chat, its own folder

    def test_a_saved_workspace_inside_forge_is_replaced(self):
        stub, _ = self.stub()
        forge = str(Path(app.__file__).resolve().parents[1])
        conv = {"workspace": forge}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"FORGE_WORKSPACES": tmp}):
            path = app.App._workspace_for_task(stub, conv, "anything")
            self.assertFalse(workspaces.is_forge_folder(path))
            self.assertNotEqual(conv["workspace"], forge)


if __name__ == "__main__":
    unittest.main()
