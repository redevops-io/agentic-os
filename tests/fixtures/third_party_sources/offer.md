# Source code of Agentic Apps R0-prime (fixture: rows taken verbatim from a real snap build's SOURCE-OFFER.md)

## 2. Third-party components shipped inside the sidecar and the launcher

### Python (PyPI) distributions (2)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| annotated-doc | 0.0.5 | MIT | https://files.pythonhosted.org/packages/5a/8e/38aa427ed5402449e226975b649c5dc73ccadfefeb95e6aecb8f8ea4b6b6/annotated_doc-0.0.5.tar.gz | c7e58ce09192557605d8bbd92836d7e1d520ac9580096042c0bfd197efacf1bb |
| certifi | 2026.10.19 | MPL-2.0 | https://files.pythonhosted.org/packages/a6/bd/1436c50cc46699de0230fbaacc1d1de7bfec413176099949e9d5112e88f2/certifi-2026.10.19.tar.gz | 035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae |

### JavaScript (UI bundle) (1)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| react | 18.3.1 | MIT | https://registry.npmjs.org/react/-/react-18.3.1.tgz | sha512-wS+hAgJShR0KhEvPJArfuPVN1+Hz1t0Y6n5jLrGQbkb4urgPE/0Rve+1kMB1v/oWgHgm4WIcV+i7F2pTVj+2iQ== |

### Native libraries and runtimes (2)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| CPython | 3.12.10 | none read | https://www.python.org/ftp/python/3.12.10/Python-3.12.10.tgz | 15d9c623abfd2165fe816ea1fb385d6ed8cf3c664661ab357f1782e3036a6dac |
| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.1 | Ubuntu source package gcc-14 14.2.0-4ubuntu2~24.04.1; the shipped file is byte-identical (sha256 d93224d2b0dab424...) to the one in the build machine's package libgcc-s1 14.2.0-4ubuntu2~24.04.1 (amd64) |

### Rust crates (launcher) (1)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| adler2 | 2.0.1 | 0BSD OR MIT OR Apache-2.0 | https://crates.io/api/v1/crates/adler2/2.0.1/download | 320119579fcad9c21884f5c4861d16174d0e06250625266f50fe6898340abefa |

### Rust crates statically linked into Python wheels (upstream-declared) (1)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| ahash | 0.8.12 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/ahash/0.8.12/download | 5a15f179cd60c4584b8a8c596927aadc462e27f2ca70c04e0071964a73ba7a75 |

### Exact source copies hosted with this version (4)

Each file below is the exact source of that component and version, byte for byte (fixture).

| component | version | licence | hosted file | sha256 / integrity |
|---|---|---|---|---|
| certifi | 2026.10.19 | MPL-2.0 | certifi-2026.10.19.tar.gz | 035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae |
| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | gcc-14_14.2.0-4ubuntu2_24.04.1.dsc | 50950080874a6ec6780dd60c243e21d9cda9d736bb32bca98d16095d27cc01b5 |
| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | gcc-14_14.2.0-4ubuntu2_24.04.1.debian.tar.xz | cfece214c2fb790ef5f3baffb9a53e40618e7ae12d053610b251e94d77d08ade |
| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | gcc-14_14.2.0.orig.tar.gz | 768c314c11eeab56ccebb91eb42ec4a41122fa94f0d83400126401942622197b |

## 3. Parts added by the installer tools

(none listed here; see section 4)

## 4. Shipped components for which no corresponding source is named in this file

- The Ubuntu packages that the Snap package stages are not in the SBOM. Each of them is listed in snap-inventory-<arch>.json.

The SBOM of this build records these limits on what it lists; parts they describe may be shipped without a row in this file:

- L-LIBYAML: The PyYAML _yaml extension statically links libyaml; its version and licence text are not discoverable from the shipped binary.

## 5. Rebuilding from the pinned inputs
