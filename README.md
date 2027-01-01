# Mognitio

**A typed language where dependencies, failures, and build artifacts are
explicit — and verifiable.**

Mognitio programs are built from immutable data and persistent lists.
Functions are first-class values that capture snapshots, generic templates
take explicit type arguments, and behaviour is attached to types through
named contracts and witnesses that you import explicitly. Expected failures
— I/O errors, invalid indexing, out-of-range slices — are `Result` values,
not exceptions or hidden exit-status changes.

The toolchain is a native, self-hosted compiler for Linux amd64. It builds
standalone ELF executables that need no compiler, source tree, libc, dynamic
loader, or cache at runtime, and it ships with a test runner and a stdio
language server. Builds publish through a temporary image with atomic
replacement, protect inputs against output replacement (including through
hardlinks and symlinks), and report an uncertain rename outcome instead of
guessing.

Hello, World! in Mognitio:

```mgn
namespace App;

use Std\Io\{IoError, writeStdout};

let main: Function(List<String>): Int = function(args: List<String>): Int {
    branch on writeStdout("Hello, World!\n") {
        Result<Unit, IoError>::Ok => 0,
        Result<Unit, IoError>::Err => 1,
    }
};
```

Even writing to standard output can fail, and that failure is an ordinary
`Result` value: the program chooses its exit status explicitly instead of
discarding the error.

## Design principles

Three principles govern the language's surface syntax and rules. They are
applied together: simplicity never wins by sacrificing explicitness or the
reader's understanding.

- **One canonical surface.** The surface syntax stays as simple as
  possible, with no synonymous spellings for the same feature in the same
  meaning. Whoever writes the code, it converges on the same form; there
  are no alternative syntaxes or abbreviations that exist only for the
  writer's preference. Simplicity must not force the reader to infer hidden
  differences, though: where construction, use, failure, side effects,
  control flow, or sharing differ in meaning, the type, syntax, or contract
  keeps that difference readable.
- **Explicit behavior.** The surface syntax is as explicit as possible and
  carries no implicit behavior. Conversions, implementation choices, state
  changes, failures, and control transfers are shown in the source and in
  explicit contracts, so the reader never has to guess at hidden rules or
  context-dependent meanings to fill in an omission. This does not expose
  internal layout or compiler processing — user-visible meaning and
  implementation detail stay separate.
- **Orthogonal rules.** Exception rules are not added; orthogonality is
  kept wherever possible. Operations with the same meaning share common
  rules, independent concepts are not tied together by ad-hoc combination
  restrictions, and differences are explained by a small number of
  independent axes that remain visible in the source. Reducing the rule
  count is not itself the goal, and different behaviors are never treated
  as the same thing for convenience. Where an individual restriction is
  necessary, its semantic reason, scope, and observable difference are
  stated in the specification.

## A taste of the language

In the [full example](examples/modules/), `src/Domain/page.mgn` defines the
`Printable` contract and its `PagePrintable` witness.

```mgn
namespace App\Domain;

public type Page = product { content: String; };
public contract Printable { text(self: Self): String; }
public witness PagePrintable = Page implements Printable {
    text(self: Self): String { self->content }
}
public let makePage: Function(String): Page = function(content: String): Page {
    Page { content: content }
};
```

`src/modules.mgn` imports the contract and witness and uses them to check the page text.

```mgn
namespace App;
use App\Domain\{Page, Printable, PagePrintable, makePage};

let main: Function(List<String>): Int = function(args: List<String>): Int {
    let page: Page = makePage("Multiple modules");
    let printable: Printable = Printable(page);
    branch when {
        printable->text() == "Multiple modules" => 0,
        else => panic { "Unexpected page text" }
    }
};
```

## Get started

Official Linux packages and installer bundles are published in
[GitHub Releases](https://github.com/CuriositasDev/Mognitio/releases), with
an [APT repository](https://curiositasdev.github.io/apt/) for Ubuntu 24.04
and 26.04 on amd64. The packaged toolchain includes its fixed runtime; a
host SBCL installation is required only for source development. The
[VS Code extension](https://marketplace.visualstudio.com/items?itemName=mognitio.mognitio)
is versioned independently — use a client version whose compatibility
table explicitly includes your installed server version.

From a project directory (a `mognitio.toml` plus `src/`):

```sh
mgn run mognitio.toml
mgn test mognitio.toml
mgn build mognitio.toml -o app
./app
```

Or run an example straight from a compiler checkout:

```sh
./bin/mgn run examples/modules/mognitio.toml
./bin/mgn build examples/modules/mognitio.toml -o example
./example
```

## Current status and limits

- **Platform:** Linux amd64. Debian packages and offline bundles support
  Ubuntu 24.04 and 26.04 on amd64. See
  [host requirements](#requirements-and-commands) for their dependencies.
- **Current release:** [2.1.0](https://github.com/CuriositasDev/Mognitio/releases/tag/v2.1.0)
  adds [local source dependencies](#local-source-dependencies-in-210).
  Applications can share a library without renaming its namespace. Each
  application pins the library version and the SHA-256 of every source file.
  See the [2.1.0 build guide](https://github.com/CuriositasDev/Mognitio/blob/v2.1.0/packaging/README.md#build-210)
  to reproduce the toolchain.
- **Upgrading:** 2.1.0 retains arbitrary-precision ordinary integers, editor
  profile 1, and read-only project tools via `mgn mcp <manifest>`. Review the
  [integer migration guide](COMPATIBILITY.md#ordinary-integers-in-200)
  when moving from 1.x. Restart the language server after upgrading.
- **Previous release:** [2.0.1](https://github.com/CuriositasDev/Mognitio/releases/tag/v2.0.1).
- **Compatibility:** backward source compatibility is guaranteed within
  each major version series from 1.0.0 onward; see the
  [compatibility policy](COMPATIBILITY.md).
- **Out of scope for now:** package registries, transitive dependencies, and
  separate compilation.

## Where to go next

**Using the language**

- [Examples](examples/): executable projects, including
  [multiple modules](examples/modules/),
  [collections](examples/collections/),
  [contracts](examples/data-contract/), and
  [results](examples/results/).
- [File converter](examples/file-converter/README.md): arguments and text I/O.
- [Directory converter](examples/directory-converter/README.md): explicit
  tree traversal.
- [Language tests](examples/testing/README.md): `@test`, `assert`, and
  `mgn test`.
- [Binary emitter](examples/binary-emitter/README.md): fixed-width integers,
  `Bits`, `Bytes`, and transactional binary output.

**Checking the claims**

- [2.1.0 release](https://github.com/CuriositasDev/Mognitio/releases/tag/v2.1.0)
  includes the signed manifest, Debian package, offline bundle, and links to
  the signing and upgrade checks.
- [1.9 verification record](verification/v1.9.0-release.md) covers native
  package qualification and distribution for 1.9.0.
- [1.8 verification record](verification/v1.8.0-release.md): the historical
  bootstrap and distribution baseline for 1.8.
- [Verification commands](verification/README.md): reproduce the checks.
- [Test coverage](tests/README.md): current project cases and internal
  regression oracles.
- [Toolchain distribution](packaging/README.md): pinned builds, APT staging,
  and offline installation.

**Developing the compiler**

- [Contributing](CONTRIBUTING.md): public contribution conventions.
- [Compatibility policy](COMPATIBILITY.md): what may change, and when.

## Release status and verification

<details>
<summary>Version history inherited by the current toolchain</summary>

- **1.9** builds its CLI, test runner, and stdio language server around a
  native self-hosted compiler; Debian packages and offline bundles come
  from the same fixed-point compiler. See the
  [1.9 verification record](verification/v1.9.0-release.md) and the
  [packaging guide](packaging/README.md).
- **1.5** added explicit
  `Std\Io\{inspectPath, FileIdentity, PathInfo, PathInfoError}` imports:
  `inspectPath` returns a path kind and an opaque identity without
  following the final symlink. See the
  [Lisp implementation record](verification/v1.5.0-lisp.md). The
  experimental 1.5 mgnc implementation shares complete project semantics
  between check and build; its
  [replacement seed](verification/v1.5.0-seed2.md) is frozen separately and
  the [compiler record](verification/v1.5.0-compiler.md) fixes the source
  and artifact identities.
- **1.2** added compile-time integer parameters, checked fixed-width
  integers, `Bits`, immutable `Bytes`, explicit endian encoding, and
  transactional binary output. Binary publication attempts unverified
  environments as well; certification refines failed-commit classification
  rather than enabling execution. See the
  [implementation verification](verification/v1.2.0.md) and the
  [portability policy and evidence](verification/v1.2.0-publication-review.md).
- **2.0.0-alpha** (source-built candidate) supports arbitrary-precision
  ordinary integers in the CLI, language server, and test runner. See the
  [integer migration guide](COMPATIBILITY.md#ordinary-integers-in-200-alpha),
  [alpha bootstrap instructions](packaging/README.md#build-the-200-alpha-candidate),
  and [verified candidate results](verification/v2.0.0-alpha.md).

</details>

## Requirements and commands

Packaged toolchains (both Debian packages and offline bundles) require Linux
amd64 with CPython 3.12+, glibc 2.38+, libstdc++, and util-linux. They include
their fixed runtime and do not require a host SBCL installation.

Source development through the checkout launcher requires Linux amd64 with
glibc 2.34+, SBCL, ASDF, UIOP, and SB-POSIX. No Quicklisp, external compiler,
assembler, or linker is required for that launcher. Reproducing the packaged
self-hosted toolchain uses the separate [build requirements](packaging/README.md#build-200).

Add the compiler checkout's real `bin` directory to PATH. From the compiler
repository root, this configures the current shell:

```sh
export PATH="$PWD/bin:$PATH"
```

For persistent setup, add that absolute `bin` path to your shell configuration.
Keep the compiler checkout intact: copying or symlinking only the launcher into
another directory is not a supported installation method.

From your Mognitio project's directory, use the `mgn` command:

```sh
mgn run mognitio.toml
mgn test mognitio.toml
mgn build mognitio.toml -o app
./app
```

Compiler contributors can invoke the launcher directly from its checkout:

```sh
./bin/mgn run examples/modules/mognitio.toml
./bin/mgn build examples/modules/mognitio.toml -o example
./example
```

Normal execution returns the main function's status without printing its result.
Build succeeds silently. Application I/O is explicit.
Test execution prints per-test results and a summary; see the [test guide](examples/testing/README.md).
The generated Linux amd64 ELF needs no compiler, source, libc, dynamic loader,
or cache at runtime. Build checks all sources without executing initializers.

The commands are `run <mognitio.toml> [-- arguments...]`, `test <mognitio.toml>`,
and `build <mognitio.toml> -o <artifact>`.
Relative paths use the caller's directory. The output parent must exist.
All inputs and future `.mgn` sources are protected against output replacement,
including aliases through hardlinks and symlinks. Publication uses a temporary
image and atomic replacement. Precommit failures preserve the old artifact;
an uncertain rename outcome is reported explicitly.

## A project

`mognitio.toml` uses TOML 1.0.0 and requires these two project settings:

```toml
[project]
name = "app"
root_namespace = "App"
```

The entry is `src/app.mgn`. Every source is one module, with a namespace matching
the root namespace plus its directories. Multiple files can share a namespace.
All modules contain declarations only. The entry declares its own immutable
`main` binding of type `Function(List<String>): Int`:

```mgn
namespace App;
use App\Domain\{Page, Printable, PagePrintable, makePage};

let main: Function(List<String>): Int = function(args: List<String>): Int {
    let page: Page = makePage("Multiple modules");
    let printable: Printable = Printable(page);
    branch when {
        printable->text() == "Multiple modules" => 0,
        else => panic { "Unexpected page text" }
    }
};
```

The [domain module](examples/modules/src/Domain/page.mgn) declares the imported
symbols. Every import requires braces, including a single symbol; `as` introduces
an alias. Other files require explicit imports even within the same namespace.
Wildcards and re-exporting with `public use` are not supported.

Declarations are private to the file unless marked `public`. Types, aliases,
contracts, templates, immutable bindings, and named witnesses can be public.
A witness such as `public witness PagePrintable = Page implements Printable`
binds compile-time evidence; importing a type alone does not import its witnesses.
An imported binding retains its original identity and is initialized once.
Dependencies initialize first, with ready modules ordered by relative UTF-8 path.
Unused modules are checked but not initialized.

Bindings and parameters declare their types. Functions capture value snapshots.
`product` and `sum` create nominal types; `alias` preserves identity. Templates
require explicit type arguments. See [collections](examples/collections/),
[contracts](examples/data-contract/), and [results](examples/results/).
All value members use `->`. The identifier `_` is an ordinary name; use
`discard expression;` to discard a non-Unit result.

`List<T>` is persistent. Length is constant time, append performs constant
structural work, indexing is linear, and a complete traversal prepares one
forward buffer in linear time. Allocator, GC, and loop body costs are separate.
Invalid indexing and String slicing return `Result` values.

`String->scalars()` returns a `List<String>` in Unicode scalar order; each
element has length one. It preserves NUL, BOM, combining marks and line endings.
`List<String>->join(separator: String)` returns one String with separators only
between elements. Both use linear structural work; allocator and collector costs
are separate. Aliases preserve these methods, but unconstrained `List<T>` has no
`join`, even if a template is only instantiated with `String`.

## Arguments and I/O

The main function receives arguments after `--` for `run`, or after the executable
name for native programs. Empty strings and a second `--` remain literal data.
Every argument must be valid UTF-8 before any user initializer executes. The
returned Int must be 0 through 255; another value is a runtime failure.

Import ordinary functions explicitly from `Std\Io`: `readTextFile`,
`writeTextFile`, `readStdin`, `writeStdout`, and `writeStderr`. They return
`Result<String, IoError>` for reads or `Result<Unit, IoError>` for writes.
Expected I/O errors are values; discarding an Err does not change exit status.

`IoError` now requires `phase: IoErrorPhase` in addition to operation, kind and
subject. Import `IoErrorPhase` explicitly from `Std\Io`; its variants are `Input`,
`Target`, `Body` and `Cleanup`. Standard stream errors use `Body`, including
private scratch-release failures; borrowed descriptors are never closed.
A missing directory is a creation candidate only for a `ReadDirectory` error
with `Target`, `NotFound`, and the requested subject. `Body` or `Cleanup`
failures must not be treated as an absent or empty directory.
See the [converter guide](examples/file-converter/README.md) for signatures,
error fields, resource behavior, and runnable examples.

The directory functions are ordinary imported Function values too:

| Function | Result |
|---|---|
| `joinPath(base: String, relative: String)` | `Result<String, IoError>` |
| `readDirectory(path: String)` | `Result<List<DirectoryEntry>, IoError>` |
| `createDirectory(path: String)` | `Result<Unit, IoError>` |

`DirectoryEntry` has `name: String` and `kind: DirectoryEntryKind`. The kind is
`File`, `Directory`, `Symlink` or `Other`. Enumeration returns direct children in
Unicode scalar order, with no partial list on failure. Root links are resolved
normally; child links are classified without following them. Creation accepts an
existing directory and creates one missing level, subject to the OS umask/ACL.

`joinPath` is lexical: it preserves dot components, slash spelling and Unicode.
It does not access the filesystem or establish a containment boundary. Directory
operations append `JoinPath`, `ReadDirectory` and `CreateDirectory` to
`IoOperation`; an exhaustive match must include all eight variants.
See the [directory example](examples/directory-converter/README.md) for traversal,
output assumptions and failure behavior.

## Results and failures

| Exit | Meaning |
|---|---|
| 0 | Successful build or test suite (including zero tests) |
| 1 | Source, lexical, parse, name, or type error |
| 2 | Compiler/runner I/O, invocation, manifest, or argument startup error |
| 3 | Internal compiler, execution, or bootstrap failure |
| 4 | Detected runtime failure or panic |
| 5 | Assertion failure |
| 6 | Abnormal termination of a started test |

The table describes compiler/runner and language failure classifications. A
normal application may explicitly return any status from 0 through 255.
Application stdout/stderr emitted before a failure remains visible. Test execution writes
results and summary to stdout; see the [test guide](examples/testing/README.md)
for failure precedence and command interruption. Panic writes `panic: ` followed by the
message bytes and a newline. Other detected failures use `runtime error: ` and
a fixed description. Static diagnostics include source location and UTF-8 byte
ranges. Paths are escaped to distinguish invalid bytes, newlines, and backslashes.
Source paths must be valid UTF-8. Symlinks and duplicate physical inputs are
rejected. Directories are traversed regardless of their suffix. Other `.mgn`
entries must be regular files; FIFOs, sockets, and devices are rejected before
reading. An empty directory named `ignored.mgn` is not a source input. If it
contains a source, its directory name must satisfy the namespace identifier rules.

From 1.0.0 onward, backward source compatibility is guaranteed within each major
version series. Replaced language features remain usable alongside their replacements
for the rest of that series; support for the old forms ends at the next major release.
See the [compatibility policy](COMPATIBILITY.md) for the scope and migration rules.
Before 1.0.0, backward compatibility was not guaranteed. The old Unit main,
single-source CLI, and `bin/mognitio` command are removed. Package registries, transitive
dependencies, and separate compilation are outside this version's scope.

## Local source dependencies in 2.1.0

The native 2.1.0 toolchain accepts libraries copied into the project. For
example, place these two lines in `src/Deps/stamp/value.mgn` using UTF-8,
LF endings and a final LF.

```mgn
namespace Stamp;
public let revision: Int = 1;
```

Use this `mognitio.toml`.

```toml
[project]
name = "app"
root_namespace = "App"

[dependencies.stamp]
version = "1.0.0"
root_namespace = "Stamp"

[dependencies.stamp.files]
"value.mgn" = "140d474bdc8498e04646f8d0f1c399c8fb9534a6e19b3a40d11f3f0b472d3afb"
```

Then use the declaration in `src/app.mgn`.

```mgn
namespace App;
use Stamp\{revision};
let main: Function(List<String>): Int = function(args: List<String>): Int { revision };
@test let pinned: Function(): Unit = function(): Unit { assert revision == 1; };
```

`mgn test mognitio.toml` runs one test. The program returns 1. The repository
bootstrap command `./bin/mgn` still uses the older reference compiler.

- With no `dependencies` table, all of `src/`, including `Deps/`, belongs to
  the application. With the table, every `.mgn` under `src/Deps/` must belong
  to a declared ID. Each ID is a non-keyword matching `[a-z][a-z0-9_]*`.
- Declare a nonempty file table for each ID. Keys are exact paths below
  `src/Deps/<id>/`. Use forward slashes, namespace identifiers for directories
  and a filename ending in `.mgn`. Compare decoded keys without Unicode
  normalization. Links, duplicate physical inputs, missing and extra files
  are rejected.
- Roots must be distinct, outside `Std`, and cannot contain each other.
  A file's parent directories extend its owner's namespace. A library can
  import public declarations from its own files and from the standard library.
  The application can import any directly declared library.
- The version has three decimal components with no leading zeros. For an
  update, check the new contents and record their lowercase SHA-256 values
  (for example, with `sha256sum src/Deps/stamp/value.mgn`). Commit the manifest
  and sources together. Restore both to roll back. A matching hash identifies
  the exact bytes, including comments and line endings. It says nothing about
  authorship. No network, registry or nested manifest is consulted.
- All inputs are checked, including unused libraries. Only reachable modules
  initialize. Only application tests are collected. A public library test
  can be called explicitly. A failure reports the selected test, the stage
  and the originating source location when available.
- Save the manifest and dependency sources together. Editor buffers are
  checked against the pins too. MCP queries operate on saved files and
  validate input consistency before checking a requested snapshot or path.

## Test

```sh
sbcl --noinform --script scripts/test.lisp
git diff --check
sha256sum -c verification/SHA256SUMS
```

The full suite requires a non-root Linux amd64 host, Python 3, `strace`, the
`getfacl`/`setfacl` utilities, and permission to trace its own child processes. Test allocation and collection controls are
internal bindings, with no public CLI or environment-variable switches.

## License

Mognitio is distributed under the [MIT License](LICENSE).
See [third-party notices](packaging/native/NOTICES.txt) and the
[AsmJit license](packaging/native/ASMJIT-LICENSE.txt) for the bundled adapter.
