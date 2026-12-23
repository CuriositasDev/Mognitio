"""Installed native command and language-server entries."""
from contextlib import ExitStack, contextmanager
import os
import shutil
import stat
import tempfile
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tools.selfhost.client import WorkerError
from tools.selfhost.command import compile_command, exit_status, report
from tools.selfhost.payload import COMPILER, payload_identity


@contextmanager
def pinned_session(root, identity, *, directory=None, files=None):
    """Own a verified payload copy until every server worker has been reaped."""
    with tempfile.TemporaryDirectory(prefix="mognitio-session-", dir=directory) as tmp:
        session = Path(tmp) / "payload"
        if files is None:
            shutil.copytree(root, session, symlinks=True)
        else:
            for name, fd in files.items():
                path = session / name
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(f"/proc/self/fd/{fd}", path)
        if payload_identity(session, expected_build=identity["build"]) != identity:
            raise ValueError("Payload generation changed during session setup")
        # Both servers perform lazy imports. Resolve every helper from the copy,
        # even if command startup has already imported the installed package.
        names = {name for name in sys.modules if name == "tools" or name.startswith("tools.")}
        names.update(("framing", "snapshot", "budget", "projection"))
        previous = {name: sys.modules[name] for name in names if name in sys.modules}
        search = sys.path[:]
        for name in names:
            sys.modules.pop(name, None)
        sys.path[:] = [str(session), *(p for p in search if p != str(root))]
        try:
            from tools.selfhost.client import WorkerError as SessionWorkerError
            try:
                yield session
            except SessionWorkerError as error:
                raise RuntimeError(str(error)) from error
        finally:
            for name in list(sys.modules):
                if name == "tools" or name.startswith("tools.") or name in names:
                    sys.modules.pop(name, None)
            sys.modules.update(previous)
            sys.path[:] = search


def run_mcp(argv, identity):
    from tools.selfhost.mcp_server import run_project

    def serve(root_fd, scratch):
        with pinned_session(ROOT, identity, directory=scratch) as session:
            # Load the supervisor and its worker script from the pinned copy.
            from tools.selfhost.mcp_server import Server
            return Server(root_fd, session / COMPILER, identity, scratch=session.parent).run()

    return run_project(argv, serve)


def run_lsp(identity):
    # The coordinator imports its protocol code at startup. Hold the verified
    # generation open across updates until initialize supplies the workspace.
    from tools.selfhost.language_server import NativeServer
    from framing import FrameError

    with ExitStack() as handles, ExitStack() as lease:
        files = {}
        for path in ROOT.rglob("*"):
            mode = path.lstat().st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise ValueError("Unexpected LSP payload member")
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            handles.callback(os.close, fd)
            files[path.relative_to(ROOT)] = fd

        def open_session(directory):
            session = lease.enter_context(pinned_session(ROOT, identity, directory=directory, files=files))
            handles.close()
            return session, session / COMPILER

        try:
            return NativeServer(None, identity, None, lease.close, open_session=open_session).run()
        except FrameError as error:
            print("mognitio-lsp: " + str(error), file=sys.stderr)
            return 3


def main(tool, argv):
    try:
        ident = payload_identity(ROOT)
        if argv == ["--version"]:
            print(("Mognitio" if tool == "mgn" else "mognitio-lsp") + " " + ident["version"])
            return 0
        if tool == "mgn":
            if argv[:1] == ["mcp"]:
                return run_mcp(argv[1:], ident)
            return compile_command(ROOT / COMPILER, ident["build"], [os.fsencode(a) for a in argv])
        if tool != "mognitio-lsp" or argv != ["--stdio"]:
            print("usage: mognitio-lsp --stdio | --version", file=sys.stderr)
            return 2
        if os.getpgrp() != os.getpid():
            os.setsid()
        return run_lsp(ident)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, WorkerError, subprocess.SubprocessError) as error:
        if tool == "mgn":
            return report(3, str(error))
        print("mognitio-lsp: " + str(error), file=sys.stderr)
        return 3


def _run_cli(tool, argv):
    status = exit_status(main(tool, argv))
    if status == 0 and tool == "mognitio-lsp" and argv == ["--stdio"] and sys.flags.isolated:
        # Only the isolated stdio launcher owns this interpreter. Server.run and
        # the session stack have already reaped workers, joined readers, closed
        # descriptors and removed both private trees. Keep all cleanup explicit
        # there so a successful exit need not traverse the Python heap again.
        import threading
        if threading.active_count() == 1:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)
    return status


if __name__ == "__main__":
    sys.exit(_run_cli(sys.argv[1], sys.argv[2:]))
