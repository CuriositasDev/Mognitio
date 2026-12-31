"""Validate the closed native payload and the build identity embedded before bootstrap."""
import hashlib
import json
from pathlib import Path
import stat

from .client import request

COMPONENTS = ("compiler", "frontend", "stdlib", "runner", "lsp", "cli")
SOURCES = {
    "bin/mgn": "packaging/native/mgn",
    "bin/mognitio-lsp": "packaging/native/mognitio-lsp",
    "ASMJIT-LICENSE.txt": "packaging/native/ASMJIT-LICENSE.txt",
    "host-lock.json": "packaging/native-host-lock.json",
    "NOTICES.txt": "packaging/native/NOTICES.txt",
    "catalog/catalog-inputs.json": "compiler/mgnc/catalog-inputs.json",
    "catalog/catalog.mgn": "compiler/mgnc/src/Catalog/catalog.mgn",
}
for group, modules in {
    "selfhost": ("analysis", "client", "command", "entry", "language_server", "payload", "publication", "resident", "testplan"),
    "runner": ("events", "suite", "supervisor"),
    "lsp": ("budget", "framing", "projection", "server", "snapshot", "worker_exec"),
}.items():
    for name in modules:
        path = f"tools/{group}/{name}.py"
        SOURCES[path] = path
SEED_SOURCES = SOURCES.copy()
for module in ("mcp_server", "mcp_query"):
    path = f"tools/selfhost/{module}.py"
    SOURCES[path] = path
# The producer format is selected by the caller, never by probing for
# missing files in an installation.
RC_SOURCES = SOURCES.copy()
SOURCES["LICENSE"] = "LICENSE"
COMPILER = "runtime/compiler"
HOST = "tools/selfhost/_application.abi3.so"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def _file_info(path, *, retain=False):
    attributes = path.lstat()
    mode = attributes.st_mode
    if not stat.S_ISREG(mode):
        raise ValueError("Expected a regular payload file")
    data = None
    if retain or attributes.st_size < 1024 * 1024:
        data = path.read_bytes()
        size, digest = len(data), sha(data)
    else:
        # Hash the entire compiler without holding another image in memory.
        with path.open("rb") as stream:
            checksum = hashlib.sha256()
            size = 0
            # Reuse a cache-sized buffer for each pass over the compiler.
            buffer = bytearray(min(attributes.st_size, 256 * 1024))
            view = memoryview(buffer)
            while count := stream.readinto(buffer):
                checksum.update(view[:count])
                size += count
            digest = checksum.hexdigest()
    return {"size":size, "sha256":digest, "mode":stat.S_IMODE(mode)}, data


def file_info(path):
    return _file_info(path)[0]


def payload_identity(root, *, bootstrap_seed=False, rc_seed=False, expected_build=None):
    if bootstrap_seed and rc_seed:
        raise ValueError("Ambiguous producer format")
    sources_expected = SEED_SOURCES if bootstrap_seed else RC_SOURCES if rc_seed else SOURCES
    members = set(sources_expected) | {COMPILER, HOST, "identity.json", "inventory.json"}
    paths = list(root.rglob("*"))
    expected_dirs = {p.as_posix() for name in members for p in Path(name).parents if p != Path(".")}
    if {p.relative_to(root).as_posix() for p in paths} != members | expected_dirs | {"payload.json"}:
        raise ValueError("Native payload file closure mismatch")
    for subdir in expected_dirs:
        mode = (root / subdir).lstat().st_mode
        if not stat.S_ISDIR(mode):
            raise ValueError("Expected native payload directory")
    metadata, raw = _file_info(root / "payload.json", retain=True)
    if metadata["mode"] != 0o644:
        raise ValueError("Invalid payload manifest mode")
    manifest = json.loads(raw)
    files = manifest["files"]
    if manifest.get("schema") != 2 or set(files) != members:
        raise ValueError("Invalid native payload manifest")
    documents = {}
    for name in members:
        parse = name in ("identity.json", "inventory.json", "host-lock.json")
        info, raw = _file_info(root / name, retain=parse)
        bits = 0o755 if name in (COMPILER, "bin/mgn", "bin/mognitio-lsp") else 0o644
        if info != files[name] or info["mode"] != bits:
            raise ValueError("Payload component mismatch: " + name)
        if parse:
            documents[name] = raw
    ident = json.loads(documents["identity.json"])
    inputs = ident["inputs"]
    build = ident["build"]
    if (ident.get("schema") != 2 or inputs["format"] != 2 or inputs["target"] != "linux-amd64" or
            manifest["identity"] != ident or sha(canonical(inputs)) != build or
            ident["components"] != dict.fromkeys(COMPONENTS, build)):
        raise ValueError("Native build identity mismatch")
    if ident["version"] in ("2.0.0", "2.0.1", "2.1.0") and (bootstrap_seed or rc_seed or inputs["mode"] != "release"
            or inputs["baseVersion"] != ident["version"] or inputs["dirty"] is not False):
        raise ValueError("Invalid release identity")
    if ident["version"] in ("2.0.0", "2.0.1", "2.1.0"):
        for name in ("LICENSE", "NOTICES.txt", "ASMJIT-LICENSE.txt"):
            if not (root / name).read_bytes().strip():
                raise ValueError("Empty formal release notice: " + name)
    inventory = json.loads(documents["inventory.json"])
    if sha(canonical(inventory)) != inputs["source"]:
        raise ValueError("Source inventory identity mismatch")
    sources = {row["path"]: row for row in inventory}
    if len(sources) != len(inventory):
        raise ValueError("Duplicate source inventory entry")
    for path, original in sources_expected.items():
        row = sources[original]
        if files[path]["sha256"] != row["sha256"] or files[path]["size"] != row["bytes"]:
            raise ValueError("Payload helper belongs to a different build: " + path)
    host_lock = json.loads(documents["host-lock.json"])
    if files["ASMJIT-LICENSE.txt"]["sha256"] != host_lock["asmjit"]["noticeSha256"]:
        raise ValueError("Bundled adapter license differs from its source")
    if files[HOST]["sha256"] != host_lock["adapterSha256"]:
        raise ValueError("Native host adapter differs from its qualified build")
    guard = None
    if expected_build is not None:
        # The original install may no longer exist. Use the private copy's
        # guard only after checking all helper bytes against the pinned build.
        if build != expected_build:
            raise ValueError("Payload generation changed during session setup")
        guard = root / "tools/lsp/worker_exec.py"
    embedded = request(root / COMPILER, build, "identity", timeout=10, guard=guard)
    if embedded.status != "ok" or embedded.fields != (ident["version"], inputs["source"]):
        raise ValueError("Embedded native compiler identity mismatch")
    return ident
