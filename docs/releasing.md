# Making a prebuilt engine release (maintainers)

<sub>B-Line, built on Niluthon's Xenithium. Nothing here is run by the installer; users only see the result
(see "Prebuilt engine" in [install.md](install.md)).</sub>

A release is one tarball, `bline-engine-<tag>-linux-x86_64-<variant>-neo26.44.tar.gz`, built from the tree you are
standing in, and a pin (`scripts/data/engine-release.json`) that says which tarball every installer trusts. The variant
defaults to `bmg`, the unified build for the Arc Pro B70 (`e223`), B65 (`e222`) and B60 (`e211`); `--variant b60
--pci-ids e211` packs an e211-only tarball instead. Every tarball left in the out dir is listed in `<out-dir>/SHA256SUMS`.

## 1. Pack

On a machine with the toolchain the numbers were measured on (oneAPI 2026.2, NEO 26.44 in `NEO_DIR`, Level Zero loader),
from a **clean** checkout of the commit you are releasing:

```
scripts/b70/build-release.sh --tag v0.2.0-bline.1 --dry-run        # checks and the plan; builds and writes nothing
scripts/b70/build-release.sh --tag v0.2.0-bline.1                  # build, check ldd, pack into dist/
scripts/b70/build-release.sh --tag v0.2.0-bline.1 --variant b60 --pci-ids e211   # an e211-only tarball, same out dir
```

`dist/` (the default `--out-dir`) is in `.gitignore`. The packer:

- builds with `scripts/b70/build.sh --test` and `xenithium-launch`, unless `--skip-build`; **`--dry-run` never builds**;
- refuses a dirty tree (`--allow-dirty` overrides, and says so in the manifest), checks every artifact exists and is
  executable, and that none links `liboneccl` or an unresolved library (`--skip-ldd` is for tests only);
- stages exactly the seven programs, `libxenithium_kernels_xl.so`, `LICENSE` and `NOTICE`, writes `manifest.json` and
  `SHA256SUMS` beside them, and packs them reproducibly: fixed `umask 022` and directory modes, `SOURCE_DATE_EPOCH` (default
  the commit time) for every timestamp, sorted names, owner 0, `gzip -n`. The same tree gives the same tarball bytes
  whatever the caller's umask; the test packs twice under umask 022 and 077 and compares;
- checks the tarball's members are exactly that list, nothing else (Intel's oneAPI libraries are never staged);
- writes `<tarball>.sha256` and `<tarball>.manifest.json`, the **pin** for this release (the 10 files with sha256, size and
  mode, the toolchain versions, the NEO and oneAPI versions it needs, and the tarball's sha256 and size).
- writes `<out-dir>/SHA256SUMS` (`sha256sum` format) listing **every** `.tar.gz` in the out dir, so running it once per
  variant into the same `--out-dir` packs them together; `--variant` also lands in the manifest as `target.variant` and
  `--pci-ids` as `target.pci_ids` (lower case, de-duplicated, `0x` allowed), which is what `check-compat` judges a host
  against;
- records `BLINE_GIT_DESCRIBE` in place of `git describe` when you set it, so a build that is not the published tag's
  own marks itself (for example, a local test build can pass `BLINE_GIT_DESCRIBE=v1.0.0-pc-local-test-not-published`,
  which `bline-engine-fetch.py` refuses; the shipped 1.0.0 pin stays `PLACEHOLDER` until real tarballs are published);
  the dirty-tree check still runs.

## 2. Check on real hardware

Run the install on a B70/B65 host with the tarball (`BLINE_ENGINE_MANIFEST` and `BLINE_ENGINE_URL` point at your copy) and
the usual smoke. Only a build that passed this is pinned.

## 3. Publish and pin (needs the owner's OK)

Uploading a GitHub release asset is **not** part of the scripts and needs the owner's explicit OK each time. After that:

1. upload the tarball (and its `.sha256`) as an asset of the release tag whose URL the manifest names (`--url-base`);
2. copy `dist/<tarball>.manifest.json` over `scripts/data/engine-release.json` (do not edit it by hand; the validator
   rejects a sha256 that is not 64 lowercase hex, a tarball name that is not a plain `bline-engine-*.tar.gz`, an `http://`
   URL, a path with `..`, an absolute path or a duplicate), run `python3 -I scripts/bline-engine-fetch.py validate`, commit;
3. from a clean machine, `scripts/install.sh --dry-run` shows `engine:` and the plan, and a real run downloads, verifies
   and installs.

A new compute-runtime or oneAPI series is a new pin: the installer compiles whenever the host's versions differ from the
pin's, so an old pin is never wrong, only unused.

## Tests

`python3 -I tests/install/test-prebuilt.py` (pin rules, packer reproducibility under two umasks, dry run, member list,
compat gates, https-only capped fetch, resume, tampering, unsafe tarballs) and the "prebuilt engine" section of
`tests/install/test-install.sh`. Both use fake artifacts and a fake https server on 127.0.0.1.
