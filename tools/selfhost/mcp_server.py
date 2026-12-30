"""Bounded local MCP stdio transport and isolated query supervisor."""
import copy
import ctypes
import json
import os
import re
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

PROTOCOL = "2025-11-25"
REQUEST_LIMIT = 1024 * 1024
RESPONSE_LIMIT = 4 * 1024 * 1024
ITEM_LIMIT = 2000
QUERY_SECONDS = 10.0
MEMORY_LIMIT = 1024 * 1024 * 1024
ERROR_MESSAGES = {
    "invalid_argument": "Invalid tool arguments.",
    "out_of_scope": "Path is outside the project source set.",
    "project_invalid": "Project inputs are invalid.",
    "snapshot_changed": "Saved inputs changed; repeat the query.",
    "not_found": "No matching semantic target.",
    "analysis_incomplete": "Analysis could not determine the requested information.",
    "busy": "Another query is in progress.",
    "limit_exceeded": "Query resource limit exceeded.",
    "analysis_failed": "Analysis failed.",
}


def object_schema(properties, required=()):
    result = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        result["required"] = list(required)
    return result


POSITION = object_schema({key: {"type": "integer", "minimum": 0} for key in ("line", "character")}, ("line", "character"))
EMPTY = object_schema({})
POINT = object_schema({"path": {"type": "string", "minLength": 1}, "position": POSITION,
                       "snapshot": {"type": "string", "minLength": 1}}, ("path", "position"))
SCHEMAS = {
    "project.inspect": EMPTY,
    "diagnostic.list": EMPTY,
    "symbol.find": object_schema({"name": {"type": "string", "minLength": 1, "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"}}, ("name",)),
    "symbol.definition": POINT,
    "symbol.references": POINT,
    "type.describe": POINT,
}
DESCRIPTIONS = {
    "project.inspect": "Inspect the pinned project's saved source set.",
    "diagnostic.list": "List static diagnostics for saved project inputs.",
    "symbol.find": "Find declarations by exact identifier name.",
    "symbol.definition": "Find the declaration at a UTF-16 source position.",
    "symbol.references": "Find references to one declaration.",
    "type.describe": "Describe the checked static type at a UTF-16 source position.",
}


def valid_string(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def valid_arguments(name, args):
    schema = SCHEMAS[name]
    if not isinstance(args, dict) or set(args) - set(schema["properties"]):
        return False
    if any(key not in args for key in schema.get("required", ())):
        return False
    for key, value in args.items():
        if key == "position":
            if not isinstance(value, dict) or set(value) != {"line", "character"}:
                return False
            if any(type(number) is not int or number < 0 for number in value.values()):
                return False
        elif not valid_string(value) or not value:
            return False
    if "name" in args and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args["name"]):
        return False
    return True


def path_in_scope(path):
    return (valid_string(path) and path.startswith("src/") and "\x00" not in path
            and all(part not in ("", ".", "..") for part in path.split("/")))


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def failure(code, reason="", target=""):
    code = code if code in ERROR_MESSAGES else "analysis_failed"
    message = ERROR_MESSAGES[code]
    if reason and code == "project_invalid":
        if not valid_string(reason) or len(reason.encode("utf-8")) > 8192 or "\x00" in reason:
            raise ValueError("Invalid input failure reason")
        if target != "mognitio.toml" and target != "src" and not path_in_scope(target):
            raise ValueError("Invalid input failure target")
        message += " " + target + ": " + reason
    return {"isError": True, "content": [{"type": "text", "text": encode({"code": code, "message": message}).decode("utf-8")}]}


def success(value):
    return {"isError": False, "structuredContent": value,
            "content": [{"type": "text", "text": encode(value).decode("utf-8")}]}


def response(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def valid_position(value):
    return (isinstance(value, dict) and set(value) == {"line", "character"}
            and all(type(number) is int and number >= 0 for number in value.values()))


def location(value):
    if not isinstance(value, dict) or set(value) != {"path", "range"}:
        raise ValueError("invalid location")
    if not valid_string(value["path"]) or not path_in_scope(value["path"]):
        raise ValueError("invalid path")
    span = value["range"]
    if not isinstance(span, dict) or set(span) != {"start", "end"} or not all(valid_position(p) for p in span.values()):
        raise ValueError("invalid range")
    if (span["start"]["line"], span["start"]["character"]) > (span["end"]["line"], span["end"]["character"]):
        raise ValueError("reversed range")
    return value


def declaration(value):
    if not isinstance(value, dict) or set(value) != {"name", "kind", "location"}:
        raise ValueError("invalid declaration")
    if not all(valid_string(value[key]) and value[key] for key in ("name", "kind")):
        raise ValueError("invalid declaration strings")
    location(value["location"])
    return value


def output_value(name, value):
    """Whitelist all externally visible fields before encoding either representation."""
    if not isinstance(value, dict) or set(value) != {"snapshot", "complete", "truncated", "data"}:
        raise ValueError("invalid envelope")
    if not valid_string(value["snapshot"]) or not value["snapshot"]:
        raise ValueError("invalid snapshot")
    if type(value["complete"]) is not bool or type(value["truncated"]) is not bool:
        raise ValueError("invalid completion state")
    data = value["data"]
    fields = {"project.inspect": {"name", "rootNamespace", "files"}, "diagnostic.list": {"diagnostics"},
              "symbol.find": {"symbols"}, "symbol.definition": {"symbol"},
              "symbol.references": {"references"}, "type.describe": {"type"}}
    if not isinstance(data, dict) or set(data) != fields[name]:
        raise ValueError("invalid tool data")
    if name == "project.inspect":
        if not all(valid_string(data[key]) for key in ("name", "rootNamespace")):
            raise ValueError("invalid project")
        if not isinstance(data["files"], list) or any(not valid_string(p) or not path_in_scope(p) for p in data["files"]):
            raise ValueError("invalid files")
    elif name == "diagnostic.list":
        if not isinstance(data["diagnostics"], list):
            raise ValueError("invalid diagnostics")
        for item in data["diagnostics"]:
            if not isinstance(item, dict) or set(item) != {"phase", "message", "location"}:
                raise ValueError("invalid diagnostic")
            if not all(valid_string(item[key]) for key in ("phase", "message")):
                raise ValueError("invalid diagnostic strings")
            if item["location"] is not None:
                location(item["location"])
    elif name == "symbol.find":
        if not isinstance(data["symbols"], list):
            raise ValueError("invalid symbols")
        for item in data["symbols"]:
            declaration(item)
    elif name == "symbol.definition":
        declaration(data["symbol"])
    elif name == "symbol.references":
        if not isinstance(data["references"], list):
            raise ValueError("invalid references")
        for item in data["references"]:
            location(item)
    elif not valid_string(data["type"]) or not data["type"]:
        raise ValueError("invalid type")
    result = copy.deepcopy(value)
    if result["truncated"]:
        result["complete"] = False
    return result


def bounded_result(request_id, name, value):
    value = output_value(name, value)
    list_key = next((key for key, item in value["data"].items() if isinstance(item, list)), None)
    if list_key:
        items = value["data"][list_key]
        if len(items) > ITEM_LIMIT:
            del items[ITEM_LIMIT:]
            value.update(complete=False, truncated=True)
        candidate = response(request_id, success(value))
        if len(encode(candidate)) <= RESPONSE_LIMIT:
            return candidate
        # Binary search the largest deterministic prefix accounting for both encodings.
        value.update(complete=False, truncated=True)
        low, high = 0, len(items)
        while low < high:
            middle = (low + high + 1) // 2
            value["data"][list_key] = items[:middle]
            if len(encode(response(request_id, success(value)))) <= RESPONSE_LIMIT:
                low = middle
            else:
                high = middle - 1
        value["data"][list_key] = items[:low]
        candidate = response(request_id, success(value))
        if len(encode(candidate)) <= RESPONSE_LIMIT and (low or not items):
            return candidate
    else:
        candidate = response(request_id, success(value))
        if len(encode(candidate)) <= RESPONSE_LIMIT:
            return candidate
    return response(request_id, failure("limit_exceeded"))


def open_project(argv):
    if len(argv) != 1 or not argv[0] or argv[0].startswith("-"):
        raise ValueError("expected one explicit manifest")
    target = os.path.abspath(argv[0])
    if os.path.basename(target) != "mognitio.toml":
        raise ValueError("expected mognitio.toml")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in os.path.dirname(target).split("/"):
            if component:
                next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_fd
        manifest = os.open("mognitio.toml", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
        try:
            if not stat.S_ISREG(os.fstat(manifest).st_mode):
                raise ValueError("manifest is not regular")
        finally:
            os.close(manifest)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def kill_worker(worker):
    try:
        os.killpg(worker.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    worker.wait()
    # As a subreaper, collect killed grandchildren rather than leaving zombies
    # to the host init. Only this query process group belongs to this cleanup.
    deadline = time.monotonic() + 0.9
    while True:
        try:
            child, _ = os.waitpid(-worker.pid, os.WNOHANG)
        except ChildProcessError:
            break
        if child == 0:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.005)
    for stream in (worker.stdin, worker.stdout):
        if stream:
            stream.close()



class Server:
    def __init__(self, root_fd, compiler, identity, worker_script=None, *, scratch):
        # Linux PR_SET_CHILD_SUBREAPER: query descendants are ours to reap.
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
            raise OSError("cannot own query descendants")
        self.root_fd = root_fd
        self.scratch = scratch
        self.compiler = compiler
        self.worker_script = Path(worker_script) if worker_script is not None else Path(__file__).resolve()
        self.identity = identity
        self.state = "new"
        self.job = None
        self.selector = selectors.SelectSelector()
        from tools.lsp.budget import MemoryBudget
        self.memory = MemoryBudget()

    def send(self, value):
        wire = encode(value)
        if len(wire) > RESPONSE_LIMIT:
            wire = encode(response(value.get("id"), failure("limit_exceeded")))
        sys.stdout.buffer.write(wire + b"\n")
        sys.stdout.buffer.flush()

    def error(self, request_id, code, message):
        self.send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    def stop_job(self):
        if self.job:
            self.selector.unregister(self.job["process"].stdout)
            kill_worker(self.job["process"])
            self.job["scratch"].cleanup()
            self.job = None

    def start_job(self, request_id, name, arguments):
        command = [sys.executable, "-I", "-B", str(self.worker_script), "--worker", str(self.root_fd),
                   str(self.compiler), self.identity["build"]]
        scratch = tempfile.TemporaryDirectory(prefix="mgn-mcp-", dir=self.scratch)
        environment = dict(os.environ, TMPDIR=scratch.name, TEMP=scratch.name, TMP=scratch.name)
        try:
            worker = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                      close_fds=True, pass_fds=(self.root_fd,), start_new_session=True,
                                      cwd=scratch.name, env=environment)
        except BaseException:
            scratch.cleanup()
            raise
        try:
            worker.stdin.write(encode({"name": name, "arguments": arguments}))
            worker.stdin.close()
            worker.stdin = None
        except BaseException:
            kill_worker(worker)
            scratch.cleanup()
            raise
        self.job = {"process": worker, "scratch": scratch, "id": request_id, "name": name, "bytes": bytearray(),
                    "deadline": time.monotonic() + QUERY_SECONDS}
        self.selector.register(worker.stdout, selectors.EVENT_READ, "worker")

    def handle(self, raw):
        try:
            value = json.loads(raw.decode("utf-8"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (UnicodeError, ValueError, RecursionError):
            self.error(None, -32700, "Parse error")
            return
        if (not isinstance(value, dict) or value.get("jsonrpc") != "2.0" or not isinstance(value.get("method"), str)
                or ("id" in value and (type(value["id"]) not in (int, str)
                    or (isinstance(value["id"], str) and not valid_string(value["id"]))))):
            self.error(None, -32600, "Invalid request")
            return
        request_id = value.get("id")
        if "id" in value and self.job and type(request_id) is type(self.job["id"]) and request_id == self.job["id"]:
            self.error(None, -32600, "Request ID is already in progress")
            return
        method, params = value["method"], value.get("params", {})
        if "id" not in value:
            if method == "notifications/initialized" and self.state == "initializing" and isinstance(params, dict):
                self.state = "ready"
            elif method == "notifications/cancelled" and isinstance(params, dict) and self.job:
                cancelled = params.get("requestId")
                if type(cancelled) is type(self.job["id"]) and cancelled == self.job["id"]:
                    self.stop_job()
            return
        if not valid_string(method) or not isinstance(params, dict):
            self.error(request_id, -32602, "Invalid params")
        elif method == "ping":
            self.send(response(request_id, {}))
        elif method == "initialize":
            if self.state != "new" or not valid_string(params.get("protocolVersion")):
                self.error(request_id, -32602, "Invalid initialization")
                return
            self.state = "initializing"
            self.send(response(request_id, {"protocolVersion": PROTOCOL, "serverInfo": {"name": "mognitio", "version": self.identity["version"]},
                                           "capabilities": {"tools": {"listChanged": False}}}))
        elif method in ("tools/list", "tools/call"):
            if self.state != "ready":
                self.error(request_id, -32002, "Server not initialized")
                return
            if method == "tools/list":
                self.send(response(request_id, {"tools": [{"name": name, "description": DESCRIPTIONS[name], "inputSchema": schema}
                                                          for name, schema in SCHEMAS.items()]}))
                return
            name = params.get("name")
            if set(params) - {"name", "arguments", "_meta"} or not isinstance(name, str) or name not in SCHEMAS:
                self.error(request_id, -32602, "Invalid tool call")
                return
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                self.error(request_id, -32602, "Invalid tool call")
            elif not valid_arguments(name, arguments):
                self.send(response(request_id, failure("invalid_argument")))
            elif "path" in arguments and not path_in_scope(arguments["path"]):
                self.send(response(request_id, failure("out_of_scope")))
            elif self.job:
                self.send(response(request_id, failure("busy")))
            else:
                try:
                    self.start_job(request_id, name, arguments)
                except (OSError, ValueError):
                    self.send(response(request_id, failure("analysis_failed")))
        else:
            self.error(request_id, -32601, "Method not found")

    def poll_job(self):
        if not self.job:
            return
        try:
            self.memory.check()
            exceeded = False
        except RuntimeError:
            exceeded = True
        if time.monotonic() >= self.job["deadline"] or exceeded:
            request_id = self.job["id"]
            self.stop_job()
            self.send(response(request_id, failure("limit_exceeded")))

    def receive_worker(self):
        job = self.job
        block = os.read(job["process"].stdout.fileno(), 65536)
        if block:
            job["bytes"].extend(block)
            if len(job["bytes"]) > RESPONSE_LIMIT:
                self.stop_job()
                self.send(response(job["id"], failure("limit_exceeded")))
            return
        self.stop_job()
        try:
            value = json.loads(job["bytes"])
            if "error" in value and set(value).issubset({"error", "reason", "target"}):
                result = response(job["id"], failure(value["error"], value.get("reason", ""), value.get("target", "")))
            else:
                result = bounded_result(job["id"], job["name"], value)
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            result = response(job["id"], failure("analysis_failed"))
        self.send(result)

    def run(self):
        pending = bytearray()
        oversized = False
        self.selector.register(sys.stdin.buffer, selectors.EVENT_READ, "input")
        try:
            while True:
                events = self.selector.select(0.05)
                # Input wins ties: accepted cancellation/EOF must precede publication.
                events.sort(key=lambda event: event[0].data != "input")
                for key, _ in events:
                    if key.data == "worker":
                        self.poll_job()
                        if self.job and key.fileobj is self.job["process"].stdout:
                            self.receive_worker()
                        continue
                    block = os.read(sys.stdin.fileno(), 65536)
                    if not block:
                        if pending and not oversized:
                            self.handle(bytes(pending))
                        elif oversized:
                            self.error(None, -32600, "Request exceeds size limit")
                        return 0
                    cursor = 0
                    while cursor < len(block):
                        newline = block.find(b"\n", cursor)
                        end = len(block) if newline < 0 else newline
                        fragment = block[cursor:end]
                        if not oversized:
                            if len(pending) + len(fragment) > REQUEST_LIMIT:
                                pending.clear()
                                oversized = True
                            else:
                                pending.extend(fragment)
                        if newline < 0:
                            break
                        if oversized:
                            self.error(None, -32600, "Request exceeds size limit")
                        else:
                            self.handle(bytes(pending))
                        pending.clear()
                        oversized = False
                        cursor = newline + 1
                self.poll_job()
        finally:
            self.stop_job()
            self.selector.close()
            self.memory.close()


def worker_main(argv):
    # The sole inherited project descriptor is explicit; compiler children do not inherit it.
    root_fd, compiler, build = int(argv[0]), Path(argv[1]), argv[2]
    os.set_inheritable(root_fd, False)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    request = json.loads(sys.stdin.buffer.read(REQUEST_LIMIT + 1))
    original = os.dup(sys.stdout.fileno())
    with open(os.devnull, "wb") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
    try:
        from tools.selfhost.mcp_query import query, ToolError
        try:
            value = query(root_fd, compiler, build, request["name"], request["arguments"])
            value = output_value(request["name"], value)
            # Bound the worker channel too, while allowing up to the public list maximum.
            value = bounded_result(0, request["name"], value)["result"]
            if value["isError"]:
                value = {"error": json.loads(value["content"][0]["text"])["code"]}
            else:
                value = value["structuredContent"]
        except ToolError as error:
            value = {"error": error.code if error.code in ERROR_MESSAGES else "analysis_failed"}
            if value["error"] == "project_invalid" and getattr(error, "target", ""):
                value.update(reason=error.message, target=error.target)
    except BaseException:
        value = {"error": "analysis_failed"}
    wire = encode(value)
    with os.fdopen(original, "wb") as output:
        output.write(wire)
    return 0


def run_project(argv, serve):
    try:
        root_fd = open_project(argv)
    except (OSError, ValueError, TypeError):
        print("mgn mcp: expected one readable regular mognitio.toml manifest", file=sys.stderr)
        return 2
    try:
        from tools.lsp.budget import scratch_root
        return serve(root_fd, scratch_root(os.fstat(root_fd)))
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        print("mgn mcp: unrecoverable protocol supervisor failure", file=sys.stderr)
        return 3
    finally:
        os.close(root_fd)


def main(argv, compiler, identity, *, worker_script=None):
    def serve(root_fd, scratch):
        return Server(root_fd, Path(compiler), identity, worker_script, scratch=scratch).run()

    return run_project(argv, serve)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--worker":
        sys.exit(worker_main(sys.argv[2:]))
    sys.exit(2)
