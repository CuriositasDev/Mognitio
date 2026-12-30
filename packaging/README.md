# Linux toolchain distribution

## Build 2.1.0

Use a clean Linux amd64 checkout with Git, Python 3.12+, bubblewrap with user
namespaces, GNU time, dpkg-query and dpkg-deb. The CLI, runner, stdio language
server and local MCP server share a self-hosted compiler. The packages require CPython
3.12+, glibc, libstdc++ and util-linux on Ubuntu 24.04 or 26.04 amd64.

Use Ubuntu's system Python and its packaged standard library for generation.
The sandbox mounts individual runtime files and no host directory under /usr.
Keep output graphs and payloads outside /usr/bin, /usr/lib,
/usr/lib64 and their aliases. Run the isolation check with
`python3 -IB tests/mgnc/v200-beta-isolation.py`.

Before and after signing, the workflows fetch `isDraft`, `tagName`, and
`descriptionHTML` from the same GitHub Release node. The rendered draft
must contain a visible MIT License link to the tagged LICENSE and the
approved copyright line. Missing HTML fails verification. For offline
staging tests, supply these fields in a JSON fixture. Local notice verification
requires only the Python standard library.

The formal producer is the signed 2.0.1 distribution identified by
`packaging/release-seed.json`. Both its source commit and build identifier are
pinned. Keep `manifest.json`, `manifest.json.asc`, and both listed artifacts in
one directory. The build verifies the repository public key's validity and
configured signing subkey, signature, artifact digests, and every extracted
payload byte and permission before executing the producer. RC qualification
records and same-version replacement builds are rejected.

Extract the verified 2.0.1 Linux archive twice into separate SEED1 and SEED2
directories. Set MANIFEST to the absolute path of the signed manifest and OUT
to a fresh absolute directory outside the checkout. Use GNU binutils and GnuPG
for the bootstrap checks. Use the [2.0.1 tag](https://github.com/CuriositasDev/Mognitio/blob/v2.0.1/packaging/README.md#build-201)
for the previous build.

    for n in 1 2; do
        if [ "$n" = 1 ]; then seed=$SEED1; else seed=$SEED2; fi
        python3 -IB scripts/build-release-toolchain.py --series "E$n" \
            --producer-payload "$seed/mognitio/payload" --manifest "$MANIFEST" \
            --graph "$OUT/graph$n" --output "$OUT/payload$n" || exit 1
    done
    python3 -IB scripts/package-toolchain.py "$OUT/payload1" \
        --release-graph "$OUT/graph1" --release-compare-graph "$OUT/graph2" \
        --release-compare-payload "$OUT/payload2" --output "$OUT/packages"

Each graph retains the signed publication and checks generated integer-code
parity before freezing its build identity. It records isolated A-to-B-to-C-to-D edges and
requires C=D. Staging requires both graphs, B1=B2 and C1=D1=C2=D2, and selects
only E1's C. Neither missing release graphs nor RC arguments can select generic
packaging for 2.1.0. The Debian control version must be `2.1.0-1`, greater than
`1.9.0-1`, `2.0.0-1`, and `2.0.1-1`. Both extracted distributions, installers, wrappers,
permissions and notices must match before `manifest.json` is emitted.

The offline installer applies formal identity, notice and parent-ownership
checks to 2.0.0, 2.0.1, and 2.1.0, and preserves upgrades from 1.9.0 ownership
records. Signing and publishing remain separate operations.

The [license](../LICENSE) and third-party notices travel with the compiler.
A Debian installation also provides /usr/share/doc/mognitio/copyright.
An offline installation provides lib/mognitio/current/LICENSE under its prefix.

With SEED19 pointing to the verified 1.9.0 payload, check the migration,
editor profile and read-only tools before using a release candidate:

    /usr/bin/python3 -IB tests/mgnc/v210-release-staging.py --producer-payload "$SEED1/mognitio/payload" --manifest "$MANIFEST"
    for n in 1 2; do
        python3 -IB tests/mgnc/v200-beta-generations.py --release --graph "$OUT/graph$n" \
            --payload "$OUT/payload$n" --seed-payload "$SEED19" --output "$OUT/checks$n" || exit 1
    done
    python3 -IB tests/mgnc/v200-beta-editor.py --release --payload "$OUT/payload1"
    python3 -IB tests/mgnc/v200-beta-mcp.py --release --payload "$OUT/payload1"

Use the corresponding tags for historical builds.

## Build the 2.0.0-alpha candidate

Use Linux amd64, Python 3.12 or later and the signed 1.9.0 release bundle.
Verify the release manifest and its artifacts as described below. The alpha
bootstrap checks the pinned archive, manifest, compiler and host adapter
before using the native seed. From a checkout of the candidate, choose new
sibling output directories and run

    python3 -IB scripts/build-alpha-toolchain.py \
        --seed-archive "$RELEASE/mognitio-1.9.0-linux-amd64.tar.gz" \
        --seed-manifest "$RELEASE/manifest.json" --graph "$BUILD/graph" \
        --output "$BUILD/payload"

The graph records frozen source inputs and the Compiler A generation. The
payload contains the paired CLI, runner, language server and compiler. Run
`"$BUILD/payload/bin/mgn" --version` to confirm the selected candidate. An
independent generation from the same source and seed can be compared using
the compiler hashes and modes in the two `generation.json` files. Official
distribution packages continue to require a verified release-mode build.

## Build an immutable 1.9 payload

From a clean checkout, set GRAPH to a fresh build directory, SEED_RECEIPT and
SEED_ARCHIVE to the verified 1.8 seed receipt and archive, and HOST_BUILD to
a directory on the build filesystem. ASMJIT_SOURCE and PYTHON_HEADERS identify
the exact upstream archives in [the native host lock](native-host-lock.json).
The host builder checks the input hashes, compiler version, and output digest.

    python3 -IB tools/selfhost/freeze.py "$GRAPH/inputs" --mode release --seed-receipt "$SEED_RECEIPT"
    python3 -IB "$GRAPH/inputs/tools/selfhost/bootstrap.py" "$GRAPH" --seed-archive "$SEED_ARCHIVE"
    python3 -IB "$GRAPH/inputs/scripts/build-native-host.py" --asmjit-source "$ASMJIT_SOURCE" --python-headers "$PYTHON_HEADERS" --output "$HOST_BUILD/_application.abi3.so"
    python3 -IB "$GRAPH/inputs/scripts/build-native-toolchain.py" "$GRAPH" --output "$HOST_BUILD/payload" --host-adapter "$HOST_BUILD/_application.abi3.so"
    python3 -IB "$GRAPH/inputs/scripts/package-toolchain.py" "$HOST_BUILD/payload" --output "$HOST_BUILD/packages"

Bootstrap generates A, B, an independent B repeat, C, and an independent C
repeat. Packaging verifies the raw fixed point and embeds B. The native host
adapter lets an ordinary run honor an inherited file-size limit throughout
compilation and program execution. See [the build lock](build-lock.json)
for the historical saved-core inputs used with releases through 1.8.

The installed tools accept --version. The language server accepts --stdio.
The source checkout's bin/mgn is the contributor bootstrap.

## Package and verify

Use the version-specific packaging command above to create a Debian package,
offline archive and manifest.json from the same verified release payload.
The Debian revision is separate from the upstream toolchain version.
Packaging exports directories as 0755, executable files as 0755, and data as
0644, regardless of the build umask or private staging directory modes. The
source payload remains unchanged. Validate system packages as an unprivileged
user after root installation; execution as the installing root user is not
sufficient to detect inaccessible payload directories.

Sign the manifest with the independently managed bundle signing subkey.
Before extracting or executing an offline installer, use scripts/verify-bundle.py
with --manifest, --signature, --keyring, and --fingerprint. Obtain the public key
and full fingerprint from the reviewed [APT key record](https://github.com/ProjectCuriositas/apt#production-public-key);
a key supplied by the archive itself is not sufficient trust. GitHub and Pages
share an account authority; an independent trust channel is not yet available.
This checks signature and artifact hashes, not current revocation status.
Refresh trust information before installing; stale offline keyrings cannot
establish that a key has not since been revoked.

No production signing key, repository URL, or official release is created by
these scripts. Do not substitute test keys or fixture URLs into public setup
instructions.

## Offline user installation

After external verification, extract the archive, then run its install.sh with
--prefix PATH. The default is ~/.local; do not use sudo. --version VERSION
requires the exact formal version contained in the bundle. Both programs are
exposed under PREFIX/bin, which the installer prints for PATH setup.

The installer locks the prefix, validates payload and ownership, stages an
immutable generation, and atomically switches the active generation. Choose
a Linux filesystem that supports unnamed temporary files (`O_TMPFILE`) and
hard links, with `/proc/self/fd` accessible. Each copied file receives its name
only after its contents and permissions are complete.

If the installer stops, retry with the same verified bundle after resolving
any write or space limits. Before creating a staging directory or selector,
the installer records the intended operation in `pending-write`. It replaces
that record only after writing a complete successor. Once the first
`journal.json` is in place, the journal tracks the installation. Leave the
records, temporary files, directories and links in place, even if recovery
itself stops. Run the same command to resume.

Recovery exits with status 2 on a conflict. Inspect the reported path.
If a successor named `pending-write.tmp-<token>` identifies an interrupted
operation but `pending-write` is missing, both installation and removal stop.
Keep the successor and staging directory intact. If you moved the original
record aside, return that exact file to the reported path and retry. Never
rename a successor into place or reconstruct a record from its contents.

If you added an unrelated item inside the staging tree, move only that item
intact to an unused location outside the prefix and retry. If ownership is
unclear, a record has changed or the original file is lost, preserve the
prefix and use a fresh one. Use the older installer only for a record
identified as a legacy format.

Repeating the same verified version is a no-op. Downgrades and a different build
of the same version are rejected. Previous generations remain available to
existing processes.

Use the printed `PREFIX/lib/mognitio/uninstall.sh` command even after removing
the downloaded archive. Uninstall checks the inventory and recorded directories
before removing files. It stops on incomplete records or changed contents and
leaves unrelated data in place. After an interruption, rerun the command to
finish removing the remaining files. If the uninstall command itself is
gone, run `sh install.sh --prefix PATH --uninstall` from the verified bundle
with the original prefix. Do not edit the ownership records.

### Returning to 1.9.0 after uninstall

When you upgrade from 1.9.0 and then uninstall 2.0.0, the uninstaller prints
the old generation directory it retained. The 1.9.0 installer recorded only
files, so 2.0.0 leaves those directories in place. Reinstalling 1.9.0 under
the same prefix can then fail with `Expected regular metadata`.

Choose an unused prefix. From the externally verified 1.9.0 bundle, run
`sh install.sh --prefix "$HOME/.local/mognitio-1.9.0"` and add its printed
`bin` directory to the front of PATH.

If you need the original prefix, first close all clients and confirm that
uninstall completed successfully. Inspect the exact old generation directory
printed by the uninstaller, including hidden entries. Only if it contains
nothing except empty directories and no links, move that tree aside to an
unused location and retry 1.9.0 with the original prefix. Otherwise leave it
intact and use a fresh prefix.

## APT staging

scripts/apt-repository.py --output NEW_DIRECTORY --signing-key APT_SUBKEY DEB...
creates a signed stable/main amd64 repository tree. It requires dpkg-scanpackages,
apt-ftparchive, and GnuPG. Use a signing subkey separate from bundle signing.
The script stages files without uploading them.

The official repository must be published and its key independently authenticated
before users can register it with signed-by and run sudo apt install mognitio.
APT verifies signed repository metadata and package hashes. Do not use trusted=yes
or allow-unauthenticated. Removing or purging this package leaves user projects
and independently installed user-prefix toolchains intact.

A language server session retains its verified payload so it can reanalyze after
APT reclaims an older installation. Restart the server to select a new toolchain.
The selected executable path determines the running version; another mgn on PATH
may belong to a different installation.

## Release signing environment

An owner registers the separately exported encrypted bundle subkey with
scripts/register-bundle-key.py /path/to/online-transfer after checking the public
fingerprints against the offline record. Enter the passphrase in the local
terminal only. The script rejects primary secret material and other subkeys,
verifies the passphrase through a temporary signature, and registers only
BUNDLE_SIGNING_KEY and BUNDLE_SIGNING_PASSPHRASE in the release-signing environment.

Prepare immutable draft release assets and record manifest.json's SHA-256.
Dispatch the Sign frozen release manifest workflow on main with that digest.
The version tag must name the exact main commit. The workflow verifies the
frozen artifact set and attaches only manifest.json.asc to the draft; publishing
the release is a separate action after final verification.
