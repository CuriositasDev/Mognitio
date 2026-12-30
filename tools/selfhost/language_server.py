"""Run the LSP coordinator with one pinned native compiler and owned snapshot directories."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.lsp.budget import scratch_root
from tools.lsp.server import Server


class NativeServer(Server):
    editor_profiles = (1,)

    def __init__(self, payload, identity, compiler, release_session, *, open_session=None):
        super().__init__(payload, identity)
        self.compiler = compiler
        self.release_session = release_session
        self.open_session = open_session
        self.scratch = None

    def prepare_workspace(self, root):
        parent = scratch_root(os.stat(root) if root is not None else None)
        if self.open_session is not None:
            self.payload, self.compiler = self.open_session(parent)
            parent = self.payload.parent
        self.scratch = tempfile.TemporaryDirectory(prefix="mgn-lsp-jobs-", dir=parent)

    def start_worker(self, generation):
        tools = self.payload / "tools"
        directory = tempfile.TemporaryDirectory(prefix=f"{generation}-", dir=self.scratch.name)
        command = [sys.executable, "-I", "-B", str(tools / "lsp/worker_exec.py"), str(os.getpid()),
                   sys.executable, "-I", "-B", str(tools / "selfhost/analysis.py"), str(self.compiler),
                   self.identity["build"], str(generation), directory.name, str(time.monotonic() + 10)]
        try:
            env = dict(os.environ, TMPDIR=directory.name, TEMP=directory.name, TMP=directory.name)
            worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      cwd=directory.name, env=env)
        except BaseException:
            directory.cleanup()
            raise
        return worker, directory.cleanup

    def finish_analysis(self):
        super().finish_analysis()
        if self.release_session is not None:
            if self.scratch is not None:
                self.scratch.cleanup()
            self.release_session()
            self.release_session = None
