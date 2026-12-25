# Source code of Agentic Apps R0-prime 0.1.12

## Source offer

The source code of this software is available at no charge from https://github.com/redevops-io/agentic-os. The release commit and tag this build was made from are recorded in the About record of this application.

The sibling packages that are part of this software are at https://github.com/redevops-io/redevops-connectors (tag v0.1.1) and https://github.com/redevops-io/knowledge-frontier (tag v0.2.1).

The third-party components shipped in this build and the place where the source of each is available are listed in SOURCE-OFFER.md of this build.

This offer is valid for as long as this software is offered for download from the same place.

Versions in this build:

- The text above names knowledge-frontier (tag v0.2.1). This build does not contain knowledge-frontier.
- The text above names redevops-connectors (tag v0.1.1). This build contains redevops-connectors 0.1.2, built from tag v0.1.2 (commit `ad871eb80dd74d35615cd7e99e462ac20c9903e4`); its source is at that tag (section 1).
- This build also contains context-runtime 0.7.5 from https://github.com/redevops-io/context-runtime, built from tag v0.7.5 (commit `0026402292241af9b44eabeb9f3b612b1c164aaa`); see section 1.
- This build also contains discovery-runtime 0.1.31 from https://github.com/redevops-io/discovery-runtime, built from tag v0.1.31 (commit `619f607980747425598deac0d7542f6e9514a230`); see section 1.
- This build also contains runtime-contracts 0.3.20 from https://github.com/redevops-io/runtime-contracts, built from tag v0.3.20 (commit `2066732a99b6a88a40a14c659d3d44f71b5a9ca5`); see section 1.

## Licence

The ReDevOps core platform (the agentic-os control plane, sidecar, launcher, Projects UI and the Agentic Apps desktop distribution that contains them) is source-available (family licence: AGPL-3.0-or-later with the Commons Clause).

SPDX-License-Identifier: LicenseRef-AGPL-3.0-or-later-with-Commons-Clause

Third-party components carry their own licences, listed in the Licenses folder of this installation.

## Build identity

- product: Agentic Apps R0-prime 0.1.12, release line `r0-prime`, bundle identifier `io.redevops.agentic-apps.r0prime`
- platform: linux
- agentic-os source commit: `4d34bf7e426d0c6e6c17f9aafc26db5d10423729` (tree `6e5310e28e732a8cd0df8e94589855342ccdc467`)
- component list: 472 components of the CycloneDX SBOM with sha256 `5c440f044a14f8c86ad7d28a7c047e403a919af4dc0e26f23566b1a33f9ba75d`, the SBOM that THIRD_PARTY_NOTICES.txt in this folder names in its header
- uv: uv 0.12.16 (x86_64-unknown-linux-gnu)
- build interpreter: CPython 3.12.10 (uv python-build-standalone); executable sha256 `bb51835a056505237a67178912a78185ce18a378d65cc3a97f2bc1ed1629010c`

## 1. First-party code (corresponding source)

| component | declared licence | repository | tag | tag object | commit | obtain |
|---|---|---|---|---|---|---|
| agentic-os 0.8.6 (control plane, sidecar entry script, Tauri launcher, agent helper, packaging) | LicenseRef-AGPL-3.0-or-later-with-Commons-Clause | https://github.com/redevops-io/agentic-os | - | - | `4d34bf7e426d0c6e6c17f9aafc26db5d10423729` | `git clone https://github.com/redevops-io/agentic-os && git checkout 4d34bf7e426d0c6e6c17f9aafc26db5d10423729` |
| context-runtime 0.7.5 | AGPL-3.0-or-later WITH Commons-Clause | https://github.com/redevops-io/context-runtime | v0.7.5 | `34fac492da544f27de3572762c6d3a8fd3da5048` | `0026402292241af9b44eabeb9f3b612b1c164aaa` | `git clone https://github.com/redevops-io/context-runtime.git && git checkout 0026402292241af9b44eabeb9f3b612b1c164aaa` |
| discovery-runtime 0.1.31 | AGPL-3.0-or-later WITH Commons-Clause | https://github.com/redevops-io/discovery-runtime | v0.1.31 | `ed663fb867581357507ee3e834411fe56e54668f` | `619f607980747425598deac0d7542f6e9514a230` | `git clone https://github.com/redevops-io/discovery-runtime.git && git checkout 619f607980747425598deac0d7542f6e9514a230` |
| redevops-connectors 0.1.2 | AGPL-3.0-or-later WITH Commons-Clause | https://github.com/redevops-io/redevops-connectors | v0.1.2 | `cc6b8573185409a093df6636638eb1b2a634429e` | `ad871eb80dd74d35615cd7e99e462ac20c9903e4` | `git clone https://github.com/redevops-io/redevops-connectors.git && git checkout ad871eb80dd74d35615cd7e99e462ac20c9903e4` |
| runtime-contracts 0.3.20 | AGPL-3.0-or-later WITH Commons-Clause | https://github.com/redevops-io/runtime-contracts | v0.3.20 | `5724d576b33b604b5b8c70b0067e8d1a4c6bf5a2` | `2066732a99b6a88a40a14c659d3d44f71b5a9ca5` | `git clone https://github.com/redevops-io/runtime-contracts.git && git checkout 2066732a99b6a88a40a14c659d3d44f71b5a9ca5` |
| Projects UI bundle (agentic_os/projects_ui, minified JavaScript + CSS) | see agentic-os | https://github.com/redevops-io/redevops-projects | - | - | `5fc0370109ac0e7337cbc689d002716d21d7af06` | `git clone https://github.com/redevops-io/redevops-projects && git checkout 5fc0370109ac0e7337cbc689d002716d21d7af06`; npm lock git blob `73619590`; rebuild: `npm ci` then `VITE_PROJECTS_API=/ npm run build -- --base=/` (node v24.24.0, npm 11.21.3) |

Built from the agentic-os commit above:

- agentic-apps launcher (redevops-launcher) 0.1.12: in the agentic-os repository under `deploy/launcher/`, same commit.
- rails-mcp (agent MCP helper) 1.0.0: in the agentic-os repository under `deploy/mcp-helper/`, same commit.

## 2. Third-party components shipped inside the sidecar and the launcher

The declared licences below come from package metadata; they are listed, not verified.

### Python (PyPI) distributions (23)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| annotated-doc | 0.0.5 | MIT | https://files.pythonhosted.org/packages/5a/8e/38aa427ed5402449e226975b649c5dc73ccadfefeb95e6aecb8f8ea4b6b6/annotated_doc-0.0.5.tar.gz | c7e58ce09192557605d8bbd92836d7e1d520ac9580096042c0bfd197efacf1bb |
| annotated-types | 0.8.0 | MIT | https://files.pythonhosted.org/packages/5f/56/a8120250d128bed162cd73c76d45f6ef9991f3e068f62a8ee060afa3104a/annotated_types-0.8.0.tar.gz | 13b2beaad985e05e2d6407ee4c4f35590b11f8d693a258a561055cac8f64cab7 |
| anyio | 4.15.1 | MIT | https://files.pythonhosted.org/packages/a9/d2/f4d173e22df740bc37b1db102b386ba719b66e95b0f0d751f556b387e6d2/anyio-4.15.1.tar.gz | 9f28306018cbd6d329e64a36d58256edff76dd996fe423bc957326e578b82a94 |
| certifi | 2026.10.19 | MPL-2.0 | https://files.pythonhosted.org/packages/a6/bd/1436c50cc46699de0230fbaacc1d1de7bfec413176099949e9d5112e88f2/certifi-2026.10.19.tar.gz | 035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae |
| cffi | 2.1.1 | MIT-0 | https://files.pythonhosted.org/packages/9e/ef/008a1939e372c06329a3fce4279c02f328488f3526744906eeec3da7ad5f/cffi-2.1.1.tar.gz | dd31f52ea1086513bb9df30f8fcee9b8918323ae067a3d5b78bc826a000712be |
| click | 8.5.0 | BSD-3-Clause | https://files.pythonhosted.org/packages/c7/0e/7fa0ef50764b67090eca4114772a2abf8b6148198475e54c660b97caeee6/click-8.5.0.tar.gz | ba0d2089de75ea0310e2dde03160e6ca10009947fb95a182f9b54021bb272e34 |
| cryptography | 50.0.1 | Apache-2.0 OR BSD-3-Clause | https://files.pythonhosted.org/packages/bb/ad/5d6702db60b1e40b41ef513b6967ff5848f307d50f8449baf1634f5908f1/cryptography-50.0.1.tar.gz | 5dd9bda1c12b4162f6ff568eeb5e0ff956c28d14406e875cfe8a63a2d414ff20 |
| duckdb | 1.5.5 | MIT License | https://files.pythonhosted.org/packages/7d/19/e57151753576373c6696a12022648546cca6038e8833fda2908ee2342d9b/duckdb-1.5.5.tar.gz | 72f33ee57ca7595b23957671a2cc7f7fe2be0ecc2d68f63abedcfcaa3a5c1238 |
| fastapi | 0.141.1 | MIT | https://files.pythonhosted.org/packages/8a/02/91e3416a8fdd715abb903a952a6bec7cdd8d14eed55d415fc8595524c319/fastapi-0.141.1.tar.gz | e8822fc40db1e1858054d7a949a888695bc9bdce70139178e33bd2871a453ca1 |
| h11 | 0.16.0 | MIT | https://files.pythonhosted.org/packages/01/ee/02a2c011bdab74c6fb3c75474d40b3052059d95df7e73351460c8588d963/h11-0.16.0.tar.gz | 4e35b956cf45792e4caa5885e69fba00bdbc6ffafbfa020300e549b208ee5ff1 |
| httpcore | 1.0.9 | BSD-3-Clause | https://files.pythonhosted.org/packages/06/94/82699a10bca87a5556c9c59b5963f2d039dbd239f25bc2a63907a05a14cb/httpcore-1.0.9.tar.gz | 6e34463af53fd2ab5d807f399a9b45ea31c3dfa2276f15a2c3f00afff6e176e8 |
| httpx | 0.28.1 | BSD-3-Clause | https://files.pythonhosted.org/packages/b1/df/48c586a5fe32a0f01324ee087459e112ebb7224f646c0b5023f5e79e9956/httpx-0.28.1.tar.gz | 75e98c5f16b0f35b567856f597f06ff2270a374470a5c2392242528e3e3e42fc |
| idna | 3.20 | BSD-3-Clause | https://files.pythonhosted.org/packages/f5/08/8eea9d4b8302028f3abb2c0813953f7aec26d33b7a8960ed760e65ff29fa/idna-3.20.tar.gz | a7db850025b95ded1eae8a46181a1a6c56c92c96f0e2b005d9ff8dc0210cab44 |
| Mozilla CA certificate bundle (certifi/cacert.pem) | 2026.10.19 | MPL-2.0 | https://files.pythonhosted.org/packages/a6/bd/1436c50cc46699de0230fbaacc1d1de7bfec413176099949e9d5112e88f2/certifi-2026.10.19.tar.gz | 035c1e85572b141bf1c3a3eff0e33a8eb74917522f2559075ff8d2fea780a1ae |
| pydantic | 2.13.5 | MIT | https://files.pythonhosted.org/packages/53/ef/fc4f868f4e2cee79f863883abffceff107875f569b848507319842d2a681/pydantic-2.13.5.tar.gz | 51a9c5f7b2f8e636f04c6cada605d9b6a3bf1348fdf945a3d8869b19bba0ee08 |
| pydantic_core | 2.46.5 | MIT | https://files.pythonhosted.org/packages/af/f9/8a06bea35ef8daf588f707784c973a7046e0034c8d8cfb08828eeffb8b75/pydantic_core-2.46.5.tar.gz | 10416c15b8839ecc4ef4d0885da76da6fd0f67333a0eb8aff6d93c4b8f2910fc |
| PyInstaller (bootloader + runtime modules + runtime hooks) | 6.22.3 | GNU General Public License v2 (GPLv2) | https://files.pythonhosted.org/packages/63/41/f90302845945abd4ed647933ff5ee7c6ac93983187be67f897b6cb613331/pyinstaller-6.22.3.tar.gz | 05eb2f5615503e72939a7224d68b4aff572c6b0438ee4a17d0a4b481f399362d |
| pypdf | 7.2.0 | BSD-3-Clause | https://files.pythonhosted.org/packages/89/7b/5dff016bef001c3556c5fdd7645ec80251b78bb496b049d2ab9ec497b087/pypdf-7.2.0.tar.gz | b2c637b6f0be3def1f762fd8be20118736bafdffc75badab80db003d7a9ed110 |
| PyYAML | 6.0.3 | MIT | https://files.pythonhosted.org/packages/05/8e/961c0007c59b8dd7729d542c61a4d537767a59645b82a0b521206e1e25c2/pyyaml-6.0.3.tar.gz | d76623373421df22fb4cf8817020cbb7ef15c725b9d5e45f17e189bfc384190f |
| starlette | 1.6.0 | BSD-3-Clause | https://files.pythonhosted.org/packages/b5/b4/205b0d5241d934e8add0c38aa924c4f9fb7330834ff11e5444db964ec3f9/starlette-1.6.0.tar.gz | d4e3ac5e546444960c710297a3c9fc3f7ebae1b7e963f3d36173b49da535be9b |
| typing-inspection | 0.4.4 | MIT | https://files.pythonhosted.org/packages/a3/26/b09b8010994eccc3c09092e6b34058f36a460eea2d4c3e8b910c695975a0/typing_inspection-0.4.4.tar.gz | 547274fa6b0a561ccf549cc9524b999a578e737d015d8709d021f9d0d13bea47 |
| typing_extensions | 4.16.0 | PSF-2.0 | https://files.pythonhosted.org/packages/f6/cc/6253133b5bb138fc3306cebfbda2c520f545d36b5be2c7255cc528bb45d6/typing_extensions-4.16.0.tar.gz | dc983d19a509c94dba722ee6abd33940f7c05a89e243c47e907eb4db6f1a43e5 |
| uvicorn | 0.53.0 | BSD-3-Clause | https://files.pythonhosted.org/packages/5d/ad/04bbb797c84fc1f26cb171f7394716f4865ffb8d8c5e1eef42565c2dfa6b/uvicorn-0.53.0.tar.gz | a9356f0cb89b3b8621529c5d5eebd69bfe154f4c3f68b4cf2de47e45fa855c2e |

### JavaScript (UI bundle) (2)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| react | 18.3.1 | MIT | https://registry.npmjs.org/react/-/react-18.3.1.tgz | sha512-wS+hAgJShR0KhEvPJArfuPVN1+Hz1t0Y6n5jLrGQbkb4urgPE/0Rve+1kMB1v/oWgHgm4WIcV+i7F2pTVj+2iQ== |
| react-dom | 18.3.1 | MIT | https://registry.npmjs.org/react-dom/-/react-dom-18.3.1.tgz | sha512-5m4nQKp+rZRb09LNH59GM4BxTh9251/ylbKIbpe7TpGxfJ+9kv6BLkLBXIjjspbgbnIBNqlI23tRnTWT0snUIw== |

### Native libraries and runtimes (5)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| CPython | 3.12.10 | none read | https://www.python.org/ftp/python/3.12.10/Python-3.12.10.tgz | 15d9c623abfd2165fe816ea1fb385d6ed8cf3c664661ab357f1782e3036a6dac |
| libgcc_s.so.1 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.1 | Ubuntu source package gcc-14 14.2.0-4ubuntu2~24.04.1; the shipped file is byte-identical (sha256 d93224d2b0dab424...) to the one in the build machine's package libgcc-s1 14.2.0-4ubuntu2~24.04.1 (amd64) |
| libstdc++.so.6 | 14.2.0-4ubuntu2~24.04.1 | GPL-3.0-or-later WITH GCC-exception-3.1 (published licence of the GCC runtime; not read from the file) | https://launchpad.net/ubuntu/+source/gcc-14/14.2.0-4ubuntu2~24.04.1 | Ubuntu source package gcc-14 14.2.0-4ubuntu2~24.04.1; the shipped file is byte-identical (sha256 1fd75fe70354a416...) to the one in the build machine's package libstdc++6 14.2.0-4ubuntu2~24.04.1 (amd64) |
| OpenSSL | 3.0.16 | none read | https://github.com/openssl/openssl/releases/download/openssl-3.0.16/openssl-3.0.16.tar.gz | 57e03c50feab5d31b152af2b764f10379aecd8ee92f16c985983ce4a99f7ef86 |
| OpenSSL | 4.0.2 | none read | https://github.com/openssl/openssl/releases/download/openssl-4.0.2/openssl-4.0.2.tar.gz | 736b467530f916737b7031310ccb21d8218c6229e61e8e160cd1d3458cd543a8 |

### Rust crates (launcher) (274)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| adler2 | 2.0.1 | 0BSD OR MIT OR Apache-2.0 | https://crates.io/api/v1/crates/adler2/2.0.1/download | 320119579fcad9c21884f5c4861d16174d0e06250625266f50fe6898340abefa |
| aho-corasick | 1.1.5 | Unlicense OR MIT | https://crates.io/api/v1/crates/aho-corasick/1.1.5/download | c982642fa9e8606056828ee9a8505737230110bb1099153c79efe865c59d12ba |
| alloc-no-stdlib | 2.0.4 | BSD-3-Clause | https://crates.io/api/v1/crates/alloc-no-stdlib/2.0.4/download | cc7bb162ec39d46ab1ca8c77bf72e890535becd1751bb45f64c597edb4c8c6b3 |
| alloc-stdlib | 0.2.4 | BSD-3-Clause | https://crates.io/api/v1/crates/alloc-stdlib/0.2.4/download | 0e76a019e91224d279006ff972f1e984179a6e9feb050adba6ce8274aef23195 |
| anyhow | 1.0.104 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/anyhow/1.0.104/download | 330a5ed07fa54e4702c9d6c4174f74427fc0ef6e214bbd677ae50a5099946470 |
| atk | 0.18.2 | MIT | https://crates.io/api/v1/crates/atk/0.18.2/download | 241b621213072e993be4f6f3a9e4b45f65b7e6faad43001be957184b7bb1824b |
| atk-sys | 0.18.2 | MIT | https://crates.io/api/v1/crates/atk-sys/0.18.2/download | c5e48b684b0ca77d2bbadeef17424c2ea3c897d44d566a1617e7e8f30614d086 |
| base64 | 0.22.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/base64/0.22.1/download | 72b3254f16251a8381aa12e40e3c4d2f0199f8c6508fbecb9d91f575e0fbb8c6 |
| base64 | 0.23.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/base64/0.23.1/download | ac07cdecf99051d9a5238b80f35af32cdeba5b336e55d957b318b50137e18da5 |
| bit-set | 0.8.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/bit-set/0.8.0/download | 08807e080ed7f9d5433fa9b275196cfc35414f66a0c79d864dc51a0d825231a3 |
| bit-vec | 0.8.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/bit-vec/0.8.0/download | 5e764a1d40d510daf35e07be9eb06e75770908c27d411ee6c92109c9840eaaf7 |
| bitflags | 1.3.2 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/bitflags/1.3.2/download | bef38d45163c2f1dde094a7dfd33ccf595c92905c8f8f4fdc18d06fb1037718a |
| bitflags | 2.13.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/bitflags/2.13.2/download | 3ded4057c258ba199e2d26386d3af3780957ecaee6c4ef4041c6b4b8b97c0b06 |
| block-buffer | 0.10.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/block-buffer/0.10.4/download | 3078c7629b62d3f0439517fa394996acacc5cbc91c5a20d8c658e77abd503a71 |
| brotli | 8.0.4 | BSD-3-Clause AND MIT | https://crates.io/api/v1/crates/brotli/8.0.4/download | 5cc91aac060a7a1e25823bdccbfb6af1875b88f17c6daac97894eed8207166b3 |
| brotli-decompressor | 5.0.3 | BSD-3-Clause/MIT | https://crates.io/api/v1/crates/brotli-decompressor/5.0.3/download | 3a32acac15fe1967bc3986b2a6347dffc965602354ea6f450ad07e8bfd253583 |
| bs58 | 0.5.1 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/bs58/0.5.1/download | bf88ba1141d185c399bee5288d850d63b8369520c1eafc32a0430b5b6c287bf4 |
| byteorder | 1.5.0 | Unlicense OR MIT | https://crates.io/api/v1/crates/byteorder/1.5.0/download | 1fd0f2584146f6f2ef48085050886acf353beff7305ebd1ae69500e27c67f64b |
| bytes | 1.12.1 | MIT | https://crates.io/api/v1/crates/bytes/1.12.1/download | fc652a48c352aef3ea3aed32080501cf3ef6ed5da78602a020c991775b0aff04 |
| cairo-rs | 0.18.5 | MIT | https://crates.io/api/v1/crates/cairo-rs/0.18.5/download | 8ca26ef0159422fb77631dc9d17b102f253b876fe1586b03b803e63a309b4ee2 |
| cairo-sys-rs | 0.18.2 | MIT | https://crates.io/api/v1/crates/cairo-sys-rs/0.18.2/download | 685c9fa8e590b8b3d678873528d83411db17242a73fccaed827770ea0fedda51 |
| camino | 1.2.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/camino/1.2.6/download | bbbad30e4b4c14a39e3cc8aed085a12a327257c316619c93581e017bc52be591 |
| cargo-platform | 0.1.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cargo-platform/0.1.9/download | e35af189006b9c0f00a064685c727031e3ed2d8020f7ba284d78cc2671bd36ea |
| cargo_metadata | 0.19.2 | MIT | https://crates.io/api/v1/crates/cargo_metadata/0.19.2/download | dd5eb614ed4c27c5d706420e4320fbe3216ab31fa1c33cd8246ac36dae4479ba |
| cfb | 0.7.3 | MIT | https://crates.io/api/v1/crates/cfb/0.7.3/download | d38f2da7a0a2c4ccf0065be06397cc26a81f4e528be095826eee9d4adbb8c60f |
| cfg-if | 1.0.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cfg-if/1.0.5/download | 4e7648175b45a9a48536d676f68d918270699102aa8dab5496df06904c914600 |
| chrono | 0.4.45 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/chrono/0.4.45/download | 1aa79e62e7697b8e29b513a68abacf485adcd1fe8284a4316c5ae868e6633327 |
| cookie | 0.18.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cookie/0.18.2/download | 1a373e3602691c3cdea496d2f0ee5935151e6168fe87739483c463db1b2f2f87 |
| cpufeatures | 0.2.17 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cpufeatures/0.2.17/download | 59ed5838eebb26a2bb2e58f6d5b5316989ae9d08bab10e0e6d103e656d1b0280 |
| crc32fast | 1.5.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/crc32fast/1.5.2/download | 01a7799fd6b852db0e61728dde9a204c423b44d689dbd432522543614b490e78 |
| crossbeam-channel | 0.5.17 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/crossbeam-channel/0.5.17/download | 98b0cc327b5bc766e7fda9c9260cc0fa81b43a8e240440422dff70788e3f9ef1 |
| crossbeam-utils | 0.8.23 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/crossbeam-utils/0.8.23/download | a31eee39dddec8330830986fcd7625edb5a24ec90ea038215273bbc3adb08ac6 |
| crypto-common | 0.1.7 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/crypto-common/0.1.7/download | 78c8292055d1c1df0cce5d180393dc8cce0abec0a7102adb6c7b1eef6016d60a |
| cssparser | 0.36.0 | MPL-2.0 | https://crates.io/api/v1/crates/cssparser/0.36.0/download | dae61cf9c0abb83bd659dab65b7e4e38d8236824c85f0f804f173567bda257d2 |
| cssparser-macros | 0.6.1 | MPL-2.0 | https://crates.io/api/v1/crates/cssparser-macros/0.6.1/download | 13b588ba4ac1a99f7f2964d24b3d896ddc6bf847ee3855dbd4366f058cfcd331 |
| ctor | 0.8.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/ctor/0.8.0/download | 352d39c2f7bef1d6ad73db6f5160efcaed66d94ef8c6c573a8410c00bf909a98 |
| ctor-proc-macro | 0.0.7 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/ctor-proc-macro/0.0.7/download | 52560adf09603e58c9a7ee1fe1dcb95a16927b17c127f0ac02d6e768a0e25bc1 |
| darling | 0.24.1 | MIT | https://crates.io/api/v1/crates/darling/0.24.1/download | ed17f5901b6630b993ca003def43f2f8ef4014fc13b047b57aad617ff32bc2ec |
| darling_core | 0.24.1 | MIT | https://crates.io/api/v1/crates/darling_core/0.24.1/download | 6837e2cf7485aaae18f86181d2f0e9a7ed297a025e220aeabf63fdebd3a2ddff |
| darling_macro | 0.24.1 | MIT | https://crates.io/api/v1/crates/darling_macro/0.24.1/download | 2ac7135c3ef02b2f7833bbeb1be5ba7f966dcde8a87c6b87f65a778d71a02785 |
| dbus | 0.9.12 | Apache-2.0/MIT | https://crates.io/api/v1/crates/dbus/0.9.12/download | 3ab69f03cc8c4340c9c8e315114e1658e6775a9b16a04357973aa21cec22b32e |
| defmt | 1.1.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/defmt/1.1.1/download | e2953bfe4f93bbd20cc71198842756f77d161884c99ebbabc41d80231ded88d1 |
| defmt-macros | 1.1.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/defmt-macros/1.1.1/download | bad9c72e7ca2137e0dc3813245a0d282fd6daad32fd800af018306a9169b5fe8 |
| defmt-parser | 1.0.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/defmt-parser/1.0.0/download | 10d60334b3b2e7c9d91ef8150abfb6fa4c1c39ebbcf4a81c2e346aad939fee3e |
| deranged | 0.5.8 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/deranged/0.5.8/download | 7cd812cc2bc1d69d4764bd80df88b4317eaef9e773c75226407d9bc0876b211c |
| derive_more | 2.1.1 | MIT | https://crates.io/api/v1/crates/derive_more/2.1.1/download | d751e9e49156b02b44f9c1815bcb94b984cdcc4396ecc32521c739452808b134 |
| derive_more-impl | 2.1.1 | MIT | https://crates.io/api/v1/crates/derive_more-impl/2.1.1/download | 799a97264921d8623a957f6c3b9011f3b5492f557bbb7a5a19b7fa6d06ba8dcb |
| digest | 0.10.7 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/digest/0.10.7/download | 9ed9a281f7bc9b7576e61468ba615a66a5c8cfdff42420a70aa82701a3b1e292 |
| dirs | 6.0.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/dirs/6.0.0/download | c3e8aa94d75141228480295a7d0e7feb620b1a5ad9f12bc40be62411e38cce4e |
| dirs-sys | 0.5.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/dirs-sys/0.5.0/download | e01a3366d27ee9890022452ee61b2b63a67e6f13f58900b651ff5665f0bb1fab |
| displaydoc | 0.2.7 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/displaydoc/0.2.7/download | c6232dd377dcc64799954cbd3a9bb882e9cdc1308ccd87b1c098f1fb2eaf82a8 |
| dlopen2 | 0.8.2 | MIT | https://crates.io/api/v1/crates/dlopen2/0.8.2/download | 5e2c5bd4158e66d1e215c49b837e11d62f3267b30c92f1d171c4d3105e3dc4d4 |
| dlopen2_derive | 0.4.3 | MIT | https://crates.io/api/v1/crates/dlopen2_derive/0.4.3/download | 0fbbb781877580993a8707ec48672673ec7b81eeba04cfd2310bd28c08e47c8f |
| dom_query | 0.27.0 | MIT | https://crates.io/api/v1/crates/dom_query/0.27.0/download | 521e380c0c8afb8d9a1e83a1822ee03556fc3e3e7dbc1fd30be14e37f9cb3f89 |
| dpi | 0.1.2 | Apache-2.0 AND MIT | https://crates.io/api/v1/crates/dpi/0.1.2/download | d8b14ccef22fc6f5a8f4d7d768562a182c04ce9a3b3157b91390b52ddfdf1a76 |
| dtoa | 1.0.11 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/dtoa/1.0.11/download | 4c3cf4824e2d5f025c7b531afcb2325364084a16806f6d47fbc1f5fbd9960590 |
| dtoa-short | 0.3.5 | MPL-2.0 | https://crates.io/api/v1/crates/dtoa-short/0.3.5/download | cd1511a7b6a56299bd043a9c167a6d2bfb37bf84a6dfceaba651168adfb43c87 |
| dtor | 0.3.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/dtor/0.3.0/download | f1057d6c64987086ff8ed0fd3fbf377a6b7d205cc7715868cd401705f715cbe4 |
| dtor-proc-macro | 0.0.6 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/dtor-proc-macro/0.0.6/download | f678cf4a922c215c63e0de95eb1ff08a958a81d47e485cf9da1e27bf6305cfa5 |
| dunce | 1.0.5 | CC0-1.0 OR MIT-0 OR Apache-2.0 | https://crates.io/api/v1/crates/dunce/1.0.5/download | 92773504d58c093f6de2459af4af33faa518c13451eb8f2b5698ed3d36e7c813 |
| dyn-clone | 1.0.20 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/dyn-clone/1.0.20/download | d0881ea181b1df73ff77ffaaf9c7544ecc11e82fba9b5f27b262a3c73a332555 |
| equivalent | 1.0.2 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/equivalent/1.0.2/download | 877a4ace8713b0bcf2a4e7eec82529c029f1d0619886d18145fea96c3ffe5c0f |
| erased-serde | 0.4.10 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/erased-serde/0.4.10/download | d2add8a07dd6a8d93ff627029c51de145e12686fbc36ecb298ac22e74cf02dec |
| fastrand | 2.5.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/fastrand/2.5.0/download | da7c62ceae207dd37ea5b845da6a0696c799f85e97da1ab5b7910be3c1c80223 |
| fdeflate | 0.3.7 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/fdeflate/0.3.7/download | 1e6853b52649d4ac5c0bd02320cddc5ba956bdb407c4b75a2c6b75bf51500f8c |
| field-offset | 0.3.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/field-offset/0.3.6/download | 38e2275cc4e4fc009b0669731a1e5ab7ebf11f469eaede2bab9309a5b4d6057f |
| flate2 | 1.1.10 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/flate2/1.1.10/download | 6e634e2e0ebac1ee034020da1ca582e17ffe4e0f5e985823721e168928136dcb |
| fnv | 1.0.7 | Apache-2.0 / MIT | https://crates.io/api/v1/crates/fnv/1.0.7/download | 3f9eec918d3f24069decb9af1554cad7c880e2da24a9afd88aca000531ab82c1 |
| foldhash | 0.2.0 | Zlib | https://crates.io/api/v1/crates/foldhash/0.2.0/download | 77ce24cb58228fbb8aa041425bb1050850ac19177686ea6e0f41a70416f56fdb |
| form_urlencoded | 1.2.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/form_urlencoded/1.2.2/download | cb4cb245038516f5f85277875cdaa4f7d2c9a0fa0468de06ed190163b1581fcf |
| futures-channel | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-channel/0.3.34/download | b1f9e3d69d39e4862ffed03ed071a76f9a13ba1d9109d355b0f0aa6b15e393c4 |
| futures-core | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-core/0.3.34/download | 92d699e522242e69e3003b94ecc1f960f3a5e015aa7c5d7486e65ad01dd94f5e |
| futures-executor | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-executor/0.3.34/download | 031b47cf1a3c6cc8bc2fc76cd437f521619387907d469316e7c0bc278f1f5432 |
| futures-io | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-io/0.3.34/download | 53c0fa8157de1303bfffdaa1cc2a673bfffb60102f76b0ef4441659124373fed |
| futures-macro | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-macro/0.3.34/download | 9fb9654ba8355388abeb8dcb4fc62f511300867002afc858860463bdd9fe0c44 |
| futures-sink | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-sink/0.3.34/download | 1944426bf7d03f1d14f708785e4b33efd750b36d48a157b836b3efc15ede8e1d |
| futures-task | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-task/0.3.34/download | cd417de3d1d015fc3bfd2b1ea46dfc7bab72ef86f1cc7cc9c78e728b34a6d1fd |
| futures-util | 0.3.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/futures-util/0.3.34/download | 0d50a92467f8ba5dd6e3ee5d4bd04d73ab2e4e1c44474a0674821dfce14b79bc |
| gdk | 0.18.2 | MIT | https://crates.io/api/v1/crates/gdk/0.18.2/download | d9f245958c627ac99d8e529166f9823fb3b838d1d41fd2b297af3075093c2691 |
| gdk-pixbuf | 0.18.5 | MIT | https://crates.io/api/v1/crates/gdk-pixbuf/0.18.5/download | 50e1f5f1b0bfb830d6ccc8066d18db35c487b1b2b1e8589b5dfe9f07e8defaec |
| gdk-pixbuf-sys | 0.18.0 | MIT | https://crates.io/api/v1/crates/gdk-pixbuf-sys/0.18.0/download | 3f9839ea644ed9c97a34d129ad56d38a25e6756f99f3a88e15cd39c20629caf7 |
| gdk-sys | 0.18.2 | MIT | https://crates.io/api/v1/crates/gdk-sys/0.18.2/download | 5c2d13f38594ac1e66619e188c6d5a1adb98d11b2fcf7894fc416ad76aa2f3f7 |
| gdkwayland-sys | 0.18.2 | MIT | https://crates.io/api/v1/crates/gdkwayland-sys/0.18.2/download | 140071d506d223f7572b9f09b5e155afbd77428cd5cc7af8f2694c41d98dfe69 |
| gdkx11 | 0.18.2 | MIT | https://crates.io/api/v1/crates/gdkx11/0.18.2/download | 3caa00e14351bebbc8183b3c36690327eb77c49abc2268dd4bd36b856db3fbfe |
| gdkx11-sys | 0.18.2 | MIT | https://crates.io/api/v1/crates/gdkx11-sys/0.18.2/download | 6e2e7445fe01ac26f11601db260dd8608fe172514eb63b3b5e261ea6b0f4428d |
| generic-array | 0.14.7 | MIT | https://crates.io/api/v1/crates/generic-array/0.14.7/download | 85649ca51fd72272d7821adaf274ad91c288277713d9c18820d8499a7ff69e9a |
| getrandom | 0.3.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/getrandom/0.3.4/download | 899def5c37c4fd7b2664648c28120ecec138e4d395b459e5ca34f9cce2dd77fd |
| getrandom | 0.4.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/getrandom/0.4.3/download | 300e883d756b2e4ec94e02791f39b04b522276138852cfc41d9fb7e904106099 |
| gio | 0.18.4 | MIT | https://crates.io/api/v1/crates/gio/0.18.4/download | d4fc8f532f87b79cbc51a79748f16a6828fb784be93145a322fa14d06d354c73 |
| gio-sys | 0.18.1 | MIT | https://crates.io/api/v1/crates/gio-sys/0.18.1/download | 37566df850baf5e4cb0dfb78af2e4b9898d817ed9263d1090a2df958c64737d2 |
| glib | 0.18.5 | MIT | https://crates.io/api/v1/crates/glib/0.18.5/download | 233daaf6e83ae6a12a52055f568f9d7cf4671dabb78ff9560ab6da230ce00ee5 |
| glib-macros | 0.18.5 | MIT | https://crates.io/api/v1/crates/glib-macros/0.18.5/download | 0bb0228f477c0900c880fd78c8759b95c7636dbd7842707f49e132378aa2acdc |
| glib-sys | 0.18.1 | MIT | https://crates.io/api/v1/crates/glib-sys/0.18.1/download | 063ce2eb6a8d0ea93d2bf8ba1957e78dbab6be1c2220dd3daca57d5a9d869898 |
| glob | 0.3.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/glob/0.3.4/download | e4eba85ea1d0a966a983acd07deee566e67395d2d96b6fb39e62b5a833f1eb0b |
| gobject-sys | 0.18.0 | MIT | https://crates.io/api/v1/crates/gobject-sys/0.18.0/download | 0850127b514d1c4a4654ead6dedadb18198999985908e6ffe4436f53c785ce44 |
| gtk | 0.18.2 | MIT | https://crates.io/api/v1/crates/gtk/0.18.2/download | fd56fb197bfc42bd5d2751f4f017d44ff59fbb58140c6b49f9b3b2bdab08506a |
| gtk-sys | 0.18.2 | MIT | https://crates.io/api/v1/crates/gtk-sys/0.18.2/download | 8f29a1c21c59553eb7dd40e918be54dccd60c52b049b75119d5d96ce6b624414 |
| gtk3-macros | 0.18.2 | MIT | https://crates.io/api/v1/crates/gtk3-macros/0.18.2/download | 52ff3c5b21f14f0736fed6dcfc0bfb4225ebf5725f3c0209edeec181e4d73e9d |
| hashbrown | 0.12.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/hashbrown/0.12.3/download | 8a9ee70c43aaf417c914396645a0fa852624801b24ebb7ae78fe8272889ac888 |
| hashbrown | 0.17.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/hashbrown/0.17.1/download | ed5909b6e89a2db4456e54cd5f673791d7eca6732202bbf2a9cc504fe2f9b84a |
| heck | 0.4.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/heck/0.4.1/download | 95505c38b4572b2d910cecb0281560f54b440a19336cbbcb27bf6ce6adc6f5a8 |
| heck | 0.5.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/heck/0.5.0/download | 2304e00983f87ffb38b55b444b5e3b60a884b5d30c0fca7d82fe33449bbe55ea |
| hex | 0.4.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/hex/0.4.3/download | 7f24254aa9a54b5c858eaee2f5bccdb46aaf0e486a595ed5fd8f86ba55232a70 |
| html5ever | 0.38.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/html5ever/0.38.0/download | 1054432bae2f14e0061e33d23402fbaa67a921d319d56adc6bcf887ddad1cbc2 |
| http | 1.5.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/http/1.5.0/download | 918d3568bebf352712bc2ef3d46a8bcf1a75b373be6539de198e9105cbbf9ce0 |
| iana-time-zone | 0.1.65 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/iana-time-zone/0.1.65/download | e31bc9ad994ba00e440a8aa5c9ef0ec67d5cb5e5cb0cc7f8b744a35b389cc470 |
| ico | 0.5.0 | MIT | https://crates.io/api/v1/crates/ico/0.5.0/download | 3e795dff5605e0f04bff85ca41b51a96b83e80b281e96231bcaaf1ac35103371 |
| icu_collections | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_collections/2.3.0/download | fa68d21081c4a05d5a901a1c62add574c77048b6a1c67be3b50ce0b60d4ca513 |
| icu_locale_core | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_locale_core/2.3.0/download | d56e28588da92eee5c3201a6eff33fabdd49b62269c8938d4ff050ce4d900deb |
| icu_normalizer | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_normalizer/2.3.0/download | 12f9cf5f235641ed274641dd81c3f28d870e276763d0797aeeab72317b1c646f |
| icu_normalizer_data | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_normalizer_data/2.3.0/download | 1563da1ed3e0b3bf3d74c9b85917ac9c56464d2f57242270c09c9e752f8021a0 |
| icu_properties | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_properties/2.3.0/download | 7e7ca276ad3145661a65914e6daf131ca5120cd3dcee8f8f3214b8875184a148 |
| icu_properties_data | 2.3.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_properties_data/2.3.0/download | e590f038c1464a96894fd6d10127e90a8be4509f56ff7ecef851b15cee0b7caa |
| icu_provider | 2.3.1 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_provider/2.3.1/download | d27bbb9d3abbefac45d55f647c9de1d44aafcd1186eb91879afef17c396c3e73 |
| ident_case | 1.0.1 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/ident_case/1.0.1/download | b9e0384b61958566e926dc50660321d12159025e767c18e043daf26b70104c39 |
| idna | 1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/idna/1.1.0/download | 3b0875f23caa03898994f6ddc501886a45c7d3d62d04d2d90788d47be1b1e4de |
| idna_adapter | 1.2.2 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/idna_adapter/1.2.2/download | cb68373c0d6620ef8105e855e7745e18b0d00d3bdb07fb532e434244cdb9a714 |
| indexmap | 1.9.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/indexmap/1.9.3/download | bd070e393353796e801d209ad339e89596eb4c8d430d18ede6a1cced8fafbd99 |
| indexmap | 2.14.2 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/indexmap/2.14.2/download | cc4e190f5d26ca7051642629da2c52fc03bde85a03197c99408dcd291734c855 |
| infer | 0.19.0 | MIT | https://crates.io/api/v1/crates/infer/0.19.0/download | a588916bfdfd92e71cacef98a63d9b1f0d74d6599980d11894290e7ddefffcf7 |
| itoa | 1.0.18 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/itoa/1.0.18/download | 8f42a60cbdf9a97f5d2305f08a87dc4e09308d1276d28c869c684d7777685682 |
| javascriptcore-rs | 1.1.2 | MIT | https://crates.io/api/v1/crates/javascriptcore-rs/1.1.2/download | ca5671e9ffce8ffba57afc24070e906da7fc4b1ba66f2cabebf61bf2ea257fcc |
| javascriptcore-rs-sys | 1.1.1 | MIT | https://crates.io/api/v1/crates/javascriptcore-rs-sys/1.1.1/download | af1be78d14ffa4b75b66df31840478fef72b51f8c2465d4ca7c194da9f7a5124 |
| jiff | 0.2.37 | Unlicense OR MIT | https://crates.io/api/v1/crates/jiff/0.2.37/download | 0ab1baf72f08796de0260609515130699b890ac25f30e610ad894bc5856cafdb |
| jiff-core | 0.1.1 | Unlicense OR MIT | https://crates.io/api/v1/crates/jiff-core/0.1.1/download | 5e52fe76043ccecc9005d2305ebaadf7d7fc0cc89ca6baa10a94d6bc68c7128c |
| json-patch | 3.0.1 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/json-patch/3.0.1/download | 863726d7afb6bc2590eeff7135d923545e5e964f004c2ccf8716c25e70a86f08 |
| jsonptr | 0.6.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/jsonptr/0.6.3/download | 5dea2b27dd239b2556ed7a25ba842fe47fd602e7fc7433c2a8d6106d4d9edd70 |
| keyboard-types | 0.7.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/keyboard-types/0.7.0/download | b750dcadc39a09dbadd74e118f6dd6598df77fa01df0cfcdc52c28dece74528a |
| libappindicator | 0.9.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/libappindicator/0.9.0/download | 03589b9607c868cc7ae54c0b2a22c8dc03dd41692d48f2d7df73615c6a95dc0a |
| libappindicator-sys | 0.9.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/libappindicator-sys/0.9.0/download | 6e9ec52138abedcc58dc17a7c6c0c00a2bdb4f3427c7f63fa97fd0d859155caf |
| libc | 0.2.189 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/libc/0.2.189/download | 3eaf3ede3fee6db1a4c2ee091bf8a8b4dccdc6d17f656fb07896ee72867612f2 |
| libdbus-sys | 0.2.7 | Apache-2.0/MIT | https://crates.io/api/v1/crates/libdbus-sys/0.2.7/download | 328c4789d42200f1eeec05bd86c9c13c7f091d2ba9a6ea35acdf51f31bc0f043 |
| libloading | 0.7.4 | ISC | https://crates.io/api/v1/crates/libloading/0.7.4/download | b67380fd3b2fbe7527a606e18729d21c6f3951633d0500574c4dc22d2d638b9f |
| litemap | 0.8.3 | Unicode-3.0 | https://crates.io/api/v1/crates/litemap/0.8.3/download | 47d9d19d1d6efa0109d2f65ff4c85cddd50bd572e5a00127ab10987290bcefae |
| lock_api | 0.4.14 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/lock_api/0.4.14/download | 224399e74b87b5f3557511d98dff8b14089b3dadafcab6bb93eab67d3aace965 |
| log | 0.4.34 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/log/0.4.34/download | f9f8bd3e56ce4dfc153cf470fffbfa98c7620958b312ca5c3a4b8d5181fd13c6 |
| markup5ever | 0.38.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/markup5ever/0.38.0/download | 8983d30f2915feeaaab2d6babdd6bc7e9ed1a00b66b5e6d74df19aa9c0e91862 |
| memchr | 2.8.3 | Unlicense OR MIT | https://crates.io/api/v1/crates/memchr/2.8.3/download | cf8baf1c55e62ffcace7a9f06f4bd9cd3f0c4beb022d3b367256b91b87513d98 |
| memoffset | 0.9.1 | MIT | https://crates.io/api/v1/crates/memoffset/0.9.1/download | 488016bfae457b036d996092f6cb448677611ce4449e970ceaf42695203f218a |
| mime | 0.3.17 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/mime/0.3.17/download | 6877bb514081ee2a7ff5ef9de3281f14a4dd4bceac4c09388074a6b5df8a139a |
| miniz_oxide | 0.8.9 | MIT OR Zlib OR Apache-2.0 | https://crates.io/api/v1/crates/miniz_oxide/0.8.9/download | 1fa76a2c86f704bdb222d66965fb3d63269ce38518b83cb0575fca855ebb6316 |
| miniz_oxide | 0.9.1 | MIT OR Zlib OR Apache-2.0 | https://crates.io/api/v1/crates/miniz_oxide/0.9.1/download | b63fbc4a50860e98e7b2aa7804ded1db5cbc3aff9193adaff57a6931bf7c4b4c |
| mio | 1.2.3 | MIT | https://crates.io/api/v1/crates/mio/1.2.3/download | 4b18443e9c262bfe8fa82f51666e2642c53393f7e5c27b3e1aeab922cff5b9d8 |
| muda | 0.19.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/muda/0.19.3/download | 1dd04e60bc0b07438a6771710ee1698f98f6ebbc7f89b61264af1563b8aeb878 |
| new_debug_unreachable | 1.0.6 | MIT | https://crates.io/api/v1/crates/new_debug_unreachable/1.0.6/download | 650eef8c711430f1a879fdd01d4745a7deea475becfb90269c06775983bbf086 |
| num-conv | 0.2.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/num-conv/0.2.2/download | 521739c6d2bac4aa25192232afe6841231376b2b26d4d9fae5ecf8ca5772e441 |
| num-traits | 0.2.19 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/num-traits/0.2.19/download | 071dfc062690e90b734c0b2273ce72ad0ffa95f0c74596bc250dcfd960262841 |
| once_cell | 1.21.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/once_cell/1.21.4/download | 9f7c3e4beb33f85d45ae3e3a1792185706c8e16d043238c593331cc7cd313b50 |
| option-ext | 0.2.0 | MPL-2.0 | https://crates.io/api/v1/crates/option-ext/0.2.0/download | 04744f49eae99ab78e0d5c0b603ab218f515ea8cfe5a456d7629ad883a3b6e7d |
| pango | 0.18.3 | MIT | https://crates.io/api/v1/crates/pango/0.18.3/download | 7ca27ec1eb0457ab26f3036ea52229edbdb74dee1edd29063f5b9b010e7ebee4 |
| pango-sys | 0.18.0 | MIT | https://crates.io/api/v1/crates/pango-sys/0.18.0/download | 436737e391a843e5933d6d9aa102cb126d501e815b83601365a948a518555dc5 |
| parking_lot | 0.12.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/parking_lot/0.12.5/download | 93857453250e3077bd71ff98b6a65ea6621a19bb0f559a85248955ac12c45a1a |
| parking_lot_core | 0.9.12 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/parking_lot_core/0.9.12/download | 2621685985a2ebf1c516881c026032ac7deafcda1a2c9b7850dc81e3dfcb64c1 |
| percent-encoding | 2.3.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/percent-encoding/2.3.2/download | 9b4f627cb1b25917193a259e49bdad08f671f8d9708acfd5fe0a8c1455d87220 |
| phf | 0.13.1 | MIT | https://crates.io/api/v1/crates/phf/0.13.1/download | c1562dc717473dbaa4c1f85a36410e03c047b2e7df7f45ee938fbef64ae7fadf |
| phf_generator | 0.13.1 | MIT | https://crates.io/api/v1/crates/phf_generator/0.13.1/download | 135ace3a761e564ec88c03a77317a7c6b80bb7f7135ef2544dbe054243b89737 |
| phf_macros | 0.13.1 | MIT | https://crates.io/api/v1/crates/phf_macros/0.13.1/download | 812f032b54b1e759ccd5f8b6677695d5268c588701effba24601f6932f8269ef |
| phf_shared | 0.13.1 | MIT | https://crates.io/api/v1/crates/phf_shared/0.13.1/download | e57fef6bc5981e38c2ce2d63bfa546861309f875b8a75f092d1d54ae2d64f266 |
| pin-project-lite | 0.2.17 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/pin-project-lite/0.2.17/download | a89322df9ebe1c1578d689c92318e070967d1042b512afbe49518723f4e6d5cd |
| plist | 1.10.1 | MIT | https://crates.io/api/v1/crates/plist/1.10.1/download | 2896bade328c13f7042a297ea5ac5b0951f6cf989dea5f32c2fd98da398195cb |
| png | 0.17.16 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/png/0.17.16/download | 82151a2fc869e011c153adc57cf2789ccb8d9906ce52c0b39a6b5697749d7526 |
| png | 0.18.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/png/0.18.1/download | 60769b8b31b2a9f263dae2776c37b1b28ae246943cf719eb6946a1db05128a61 |
| potential_utf | 0.1.6 | Unicode-3.0 | https://crates.io/api/v1/crates/potential_utf/0.1.6/download | d83eb9bc6d8e5cf568e7a1101d60ee05e81ed50ea106026f3d18deeb046d7661 |
| powerfmt | 0.2.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/powerfmt/0.2.0/download | 439ee305def115ba05938db6eb1644ff94165c5ab5e9420d1c1bcedbba909391 |
| precomputed-hash | 0.1.1 | MIT | https://crates.io/api/v1/crates/precomputed-hash/0.1.1/download | 925383efa346730478fb4838dbe9137d2a47675ad789c546d150a6e1dd4ab31c |
| proc-macro-crate | 1.3.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro-crate/1.3.1/download | 7f4c021e1093a56626774e81216a4ce732a735e5bad4868a03f3ed65ca0c3919 |
| proc-macro-crate | 2.0.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro-crate/2.0.2/download | b00f26d3400549137f92511a46ac1cd8ce37cb5598a96d382381458b992a5d24 |
| proc-macro-error | 1.0.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro-error/1.0.4/download | da25490ff9892aab3fcf7c36f08cfb902dd3e71ca0f9f9517bea02a73a5ce38c |
| proc-macro-error-attr | 1.0.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro-error-attr/1.0.4/download | a1be40180e52ecc98ad80b184934baf3d0d29f979574e439af5a55274b35f869 |
| proc-macro2 | 1.0.107 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro2/1.0.107/download | 985e7ec9bb745e6ce6535b544d84d6cd6f7ad8bd711c398938ae983b91a766d9 |
| quick-xml | 0.42.0 | MIT | https://crates.io/api/v1/crates/quick-xml/0.42.0/download | 41b1177fdf999d2321d3fb46ff47159d9c1fb9ad66a4879f8c50a0b504615e9b |
| quote | 1.0.47 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/quote/1.0.47/download | 1fbf4db142a473a8d80c26bbf18454ed458bf8d26c8219c331daecfdbd079001 |
| raw-window-handle | 0.6.2 | MIT OR Apache-2.0 OR Zlib | https://crates.io/api/v1/crates/raw-window-handle/0.6.2/download | 20675572f6f24e9e76ef639bc5552774ed45f1c30e2951e1e99c59888861c539 |
| ref-cast | 1.0.27 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/ref-cast/1.0.27/download | 7e440fb4e4b4147295338efb76001ab9e4efc0e5839df2c47fc5ac2381d365c3 |
| ref-cast-impl | 1.0.27 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/ref-cast-impl/1.0.27/download | 92ecd8964f8453721699a1ed72037b0db49ce2f5a5138486ee89bed6f67cdf3a |
| regex | 1.13.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex/1.13.1/download | f020237b6c8eed93db2e2cb53c00c60a8e1bc73da7d073199a1180401450218d |
| regex-automata | 0.4.18 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex-automata/0.4.18/download | ad8553b9b26413251cbf30e620595c7a41b3887f03da04579c0e6b0d6a06b4b2 |
| regex-syntax | 0.8.11 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex-syntax/0.8.11/download | d6f6ff9a378485b298a5286656da665ba74413d36db0979633275d2e708145d4 |
| rustc-hash | 2.1.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/rustc-hash/2.1.3/download | 6b1e7f9a428571be2dc5bc0505c13fb6bf936822b894ec87abf8a08a4e51742d |
| same-file | 1.0.6 | Unlicense/MIT | https://crates.io/api/v1/crates/same-file/1.0.6/download | 93fc1dc3aaa9bfed95e02e6eadabb4baf7e3078b0bd1b4d7b6b0b68378900502 |
| schemars | 0.8.22 | MIT | https://crates.io/api/v1/crates/schemars/0.8.22/download | 3fbf2ae1b8bc8e02df939598064d22402220cd5bbcca1c76f7d6a310974d5615 |
| schemars | 0.9.0 | MIT | https://crates.io/api/v1/crates/schemars/0.9.0/download | 4cd191f9397d57d581cddd31014772520aa448f65ef991055d7f61582c65165f |
| schemars | 1.2.2 | MIT | https://crates.io/api/v1/crates/schemars/1.2.2/download | 687274d293b6cdc6e73e0fee520bf2049650090d7164f87672d212a3c530cf4a |
| schemars_derive | 0.8.22 | MIT | https://crates.io/api/v1/crates/schemars_derive/0.8.22/download | 32e265784ad618884abaea0600a9adf15393368d840e0222d101a072f3f7534d |
| scopeguard | 1.2.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/scopeguard/1.2.0/download | 94143f37725109f92c262ed2cf5e59bce7498c01bcc1502d7b9afe439a4e9f49 |
| selectors | 0.36.1 | MPL-2.0 | https://crates.io/api/v1/crates/selectors/0.36.1/download | c5d9c0c92a92d33f08817311cf3f2c29a3538a8240e94a6a3c622ce652d7e00c |
| semver | 1.0.28 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/semver/1.0.28/download | 8a7852d02fc848982e0c167ef163aaff9cd91dc640ba85e263cb1ce46fae51cd |
| serde | 1.0.229 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde/1.0.229/download | 4148590afebada386688f18773da617792bf2ef03ffc1e4cbd2b1d45b023e0ba |
| serde-untagged | 0.1.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde-untagged/0.1.9/download | f9faf48a4a2d2693be24c6289dbe26552776eb7737074e6722891fadbe6c5058 |
| serde_core | 1.0.229 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_core/1.0.229/download | 67dca2c9c51e58a4791a4b1ed58308b39c64224d349a935ab5039aa360942a48 |
| serde_derive | 1.0.229 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_derive/1.0.229/download | e7a5d71263a5a7d47b41f6b3f06ba276f10cc18b0931f1799f710578e2309348 |
| serde_derive_internals | 0.29.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_derive_internals/0.29.1/download | 18d26a20a969b9e3fdf2fc2d9f21eda6c40e2de84c9408bb5d3b05d499aae711 |
| serde_json | 1.0.151 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_json/1.0.151/download | c841b55ecdae098c80dcae9cf767f6f8a0c2cdb3416bbef72181df4d0fe73f14 |
| serde_repr | 0.1.21 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_repr/0.1.21/download | 8d3b1629de253c70a0508c3899572da79ca359fdab27c7920ff00406df418906 |
| serde_spanned | 0.6.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_spanned/0.6.9/download | bf41e0cfaf7226dca15e8197172c295a782857fcb97fad1808a166870dee75a3 |
| serde_spanned | 1.1.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_spanned/1.1.1/download | 6662b5879511e06e8999a8a235d848113e942c9124f211511b16466ee2995f26 |
| serde_with | 3.23.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_with/3.23.0/download | 935177bb8c0cd8ca1a4e6d1a2ac8988bea69cab4f9d3a31311e012ad27868ea4 |
| serde_with_macros | 3.23.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_with_macros/3.23.0/download | 1d607aa01a3cb0ad757d6fd216136910db3c97b102fe686585689615a02dbcdc |
| serialize-to-javascript | 0.1.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serialize-to-javascript/0.1.2/download | 04f3666a07a197cdb77cdf306c32be9b7f598d7060d50cfd4d5aa04bfd92f6c5 |
| serialize-to-javascript-impl | 0.1.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serialize-to-javascript-impl/0.1.2/download | 772ee033c0916d670af7860b6e1ef7d658a4629a6d0b4c8c3e67f09b3765b75d |
| servo_arc | 0.4.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/servo_arc/0.4.3/download | 170fb83ab34de17dc69aa7c67482b22218ddb85da56546f9bd6b929e32a05930 |
| sha2 | 0.10.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/sha2/0.10.9/download | a7507d819769d01a365ab707794a4084392c824f54a7a6a7862f8c3d0892b283 |
| simd-adler32 | 0.3.10 | MIT | https://crates.io/api/v1/crates/simd-adler32/0.3.10/download | 3a219298ac11a56ea9a6d2120044824d6f01aeb034955e7af7bc16858527deea |
| siphasher | 1.0.3 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/siphasher/1.0.3/download | 8ee5873ec9cce0195efcb7a4e9507a04cd49aec9c83d0389df45b1ef7ba2e649 |
| slab | 0.4.12 | MIT | https://crates.io/api/v1/crates/slab/0.4.12/download | 0c790de23124f9ab44544d7ac05d60440adc586479ce501c1d6d7da3cd8c9cf5 |
| smallvec | 1.16.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/smallvec/1.16.1/download | ba467056f1b547ed52077911161fc86985becbc60e8e1857c8a144dab0def891 |
| socket2 | 0.6.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/socket2/0.6.5/download | c3d1e2c7f27f8d4cb10542a02c49005dbd6e93095799d6f3be745fae9f8fedd4 |
| soup3 | 0.5.0 | MIT | https://crates.io/api/v1/crates/soup3/0.5.0/download | 471f924a40f31251afc77450e781cb26d55c0b650842efafc9c6cbd2f7cc4f9f |
| soup3-sys | 0.5.0 | MIT | https://crates.io/api/v1/crates/soup3-sys/0.5.0/download | 7ebe8950a680a12f24f15ebe1bf70db7af98ad242d9db43596ad3108aab86c27 |
| stable_deref_trait | 1.2.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/stable_deref_trait/1.2.1/download | 6ce2be8dc25455e1f91df71bfa12ad37d7af1092ae736f3a6cd0e37bc7810596 |
| string_cache | 0.9.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/string_cache/0.9.0/download | a18596f8c785a729f2819c0f6a7eae6ebeebdfffbfe4214ae6b087f690e31901 |
| strsim | 0.11.1 | MIT | https://crates.io/api/v1/crates/strsim/0.11.1/download | 7da8b5736845d9f2fcb837ea5d9e2628564b3b043a70948a3f0b778838c5fb4f |
| syn | 1.0.109 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/syn/1.0.109/download | 72b64191b275b66ffe2469e8af2c1cfe3bafa67b529ead792a6d0160888b4237 |
| syn | 2.0.119 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/syn/2.0.119/download | 872831b642d1a07999a962a351ed35b955ea2cfc8f3862091e2a240a84f17297 |
| syn | 3.0.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/syn/3.0.6/download | 8593e8e72159ed2257d083c7a454a85cbf854f37a0966d8d483aff8c8a3ebcee |
| synstructure | 0.14.0 | MIT | https://crates.io/api/v1/crates/synstructure/0.14.0/download | 901704edd0dfe137f1987838ee4f259e4e063c31371bdb423f7ae38ec6f77f02 |
| tao | 0.35.3 | Apache-2.0 | https://crates.io/api/v1/crates/tao/0.35.3/download | d1c93047acf68669466a34690ac58cca7010bd1b201e1ec86f1fd0a75d3dd4a9 |
| tauri | 2.11.5 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri/2.11.5/download | 667b20e2726d572dea2de7370da16e188eb06008faf9a92fab7cdc46791190b5 |
| tauri-codegen | 2.6.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri-codegen/2.6.3/download | 08279169ff42f8fc45a1dbc9dcae888893ba95288142e5880c59b93a26d2cfc5 |
| tauri-macros | 2.6.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri-macros/2.6.3/download | e8b394794f399a421811d06966343e7933fcae92d59f5180b9388d1174497a45 |
| tauri-runtime | 2.11.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri-runtime/2.11.3/download | b0b4bc95aed361b0019067d189a1174a603d460d0f6c72606512d59fc9c12ec8 |
| tauri-runtime-wry | 2.11.4 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri-runtime-wry/2.11.4/download | 4e6fac707727b7a2f48e4ded90976324267371073edbb415ffb73bb0458d203f |
| tauri-utils | 2.9.3 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tauri-utils/2.9.3/download | 3e176a18e67764923c4f1ce66f25ae4abe5f688384d5eb1a0fa6c77f3d90f887 |
| tendril | 0.5.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/tendril/0.5.1/download | 5fed54709c5b3a53d09bb1c113ea4f5ceafd1e772ddcb0030a82e1d56c087b08 |
| thiserror | 1.0.69 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/thiserror/1.0.69/download | b6aaf5339b578ea85b50e080feb250a3e8ae8cfcdff9a461c9ec2904bc923f52 |
| thiserror | 2.0.20 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/thiserror/2.0.20/download | ec86235f5fcc2a73650310756d2ac5b138a5780bbbdfae3eeccec992c435ba4f |
| thiserror-impl | 1.0.69 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/thiserror-impl/1.0.69/download | 4fee6c4efc90059e10f81e6d42c60a18f76588c3d74cb83a0b242a2b6c7504c1 |
| thiserror-impl | 2.0.20 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/thiserror-impl/2.0.20/download | bc04cd3e1236dd4a98afca4569f2deb3f120e5422a4023be2cb683f8486292af |
| time | 0.3.55 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/time/0.3.55/download | cdb87b95ec50ddfa440816d227a17b2ccbdda963a316a727fda0fc4334f7d134 |
| time-core | 0.1.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/time-core/0.1.9/download | 9e1c906769ad99c88eaa54e728060edef082f8e358ff32030cb7c7d315e81109 |
| time-macros | 0.2.32 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/time-macros/0.2.32/download | 7e689342a48d2ea927c87ea50cabf8594854bf940e9310208848d680d668ed85 |
| tinystr | 0.8.4 | Unicode-3.0 | https://crates.io/api/v1/crates/tinystr/0.8.4/download | b1e27c91459209c2986af3dcf603a5a74a4368754ce37414f59acc971167f643 |
| tinyvec | 1.13.3 | Zlib OR Apache-2.0 OR MIT | https://crates.io/api/v1/crates/tinyvec/1.13.3/download | fd3ca314f692efd6c868f8408f53fe444634a845f96c028b97d35f6a1f79f0ee |
| tokio | 1.53.1 | MIT | https://crates.io/api/v1/crates/tokio/1.53.1/download | 202caea871b69668250d242070849eb495be178ed697a3e98aebce5bc81a0bed |
| toml | 1.1.6+spec-1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml/1.1.6+spec-1.1.0/download | 920602543f0911ab71da12c50d59701da54c196d1a2bf5cb4b75667f137a406a |
| toml_datetime | 0.6.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_datetime/0.6.3/download | 7cda73e2f1397b1262d6dfdcef8aafae14d1de7748d66822d3bfeeb6d03e5e4b |
| toml_datetime | 1.1.1+spec-1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_datetime/1.1.1+spec-1.1.0/download | 3165f65f62e28e0115a00b2ebdd37eb6f3b641855f9d636d3cd4103767159ad7 |
| toml_edit | 0.19.15 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_edit/0.19.15/download | 1b5bb770da30e5cbfde35a2d7b9b8a2c4b8ef89548a7a6aeab5c9a576e3e7421 |
| toml_edit | 0.20.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_edit/0.20.2/download | 396e4d48bbb2b7554c944bde63101b5ae446cff6ec4a24227428f15eb72ef338 |
| toml_parser | 1.1.3+spec-1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_parser/1.1.3+spec-1.1.0/download | 1d38ac1cf9b95face32296c0a3ede1fdc270627c9d9c02a7274dd6d960dc4d56 |
| toml_writer | 1.1.2+spec-1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/toml_writer/1.1.2+spec-1.1.0/download | 7d56353a2a665ad0f41a421187180aab746c8c325620617ad883a99a1cbe66d2 |
| tray-icon | 0.24.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/tray-icon/0.24.2/download | 045979e3f037cd18ad1cb2a419dfda133c5c29c9f3453370079f2255d46c257e |
| typeid | 1.0.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/typeid/1.0.3/download | bc7d623258602320d5c55d1bc22793b57daff0ec7efc270ea7d55ce1d5f5471c |
| typenum | 1.20.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/typenum/1.20.1/download | b6f5e870be6c3b371b77fe0ee0bafb859fa4964b4404c27de1d380043c4dda20 |
| unic-char-property | 0.9.0 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/unic-char-property/0.9.0/download | a8c57a407d9b6fa02b4795eb81c5b6652060a15a7903ea981f3d723e6c0be221 |
| unic-char-range | 0.9.0 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/unic-char-range/0.9.0/download | 0398022d5f700414f6b899e10b8348231abf9173fa93144cbc1a43b9793c1fbc |
| unic-common | 0.9.0 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/unic-common/0.9.0/download | 80d7ff825a6a654ee85a63e80f92f054f904f21e7d12da4e22f9834a4aaa35bc |
| unic-ucd-ident | 0.9.0 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/unic-ucd-ident/0.9.0/download | e230a37c0381caa9219d67cf063aa3a375ffed5bf541a452db16e744bdab6987 |
| unic-ucd-version | 0.9.0 | MIT/Apache-2.0 | https://crates.io/api/v1/crates/unic-ucd-version/0.9.0/download | 96bd2f2237fe450fcd0a1d2f5f4e91711124f7857ba2e964247776ebeeb7b0c4 |
| unicode-ident | 1.0.26 | (MIT OR Apache-2.0) AND Unicode-3.0 | https://crates.io/api/v1/crates/unicode-ident/1.0.26/download | d245f478577f809a851594d02313b640fb437e0bb33866753cff937863096954 |
| unicode-segmentation | 1.13.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/unicode-segmentation/1.13.3/download | c6f5d3c3b1bf09027a88a6bc961fc00497d651009560b5463668dc81b0fa87a8 |
| url | 2.5.8 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/url/2.5.8/download | ff67a8a4397373c3ef660812acab3268222035010ab8680ec4215f38ba3d0eed |
| urlpattern | 0.3.0 | MIT | https://crates.io/api/v1/crates/urlpattern/0.3.0/download | 70acd30e3aa1450bc2eece896ce2ad0d178e9c079493819301573dae3c37ba6d |
| utf8_iter | 1.0.4 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/utf8_iter/1.0.4/download | b6c140620e7ffbb22c2dee59cafe6084a59b5ffc27a8859a5f0d494b5d52b6be |
| uuid | 1.26.1 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/uuid/1.26.1/download | 2ef6dac1e96601b4fb3acccccff2139741fcb757cb9a36089bf5be91cfb285ce |
| walkdir | 2.5.0 | Unlicense/MIT | https://crates.io/api/v1/crates/walkdir/2.5.0/download | 29790946404f91d9c5d06f9874efddea1dc06c5efe94541a7d6863108e3a5e4b |
| web_atoms | 0.2.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/web_atoms/0.2.6/download | ba8b815c1b593dc0baf78dd0f4fc8fdb2de53198fb1163738093e9a311c33fb3 |
| webkit2gtk | 2.0.2 | MIT | https://crates.io/api/v1/crates/webkit2gtk/2.0.2/download | a1027150013530fb2eaf806408df88461ae4815a45c541c8975e61d6f2fc4793 |
| webkit2gtk-sys | 2.0.2 | MIT | https://crates.io/api/v1/crates/webkit2gtk-sys/2.0.2/download | 916a5f65c2ef0dfe12fff695960a2ec3d4565359fdbb2e9943c974e06c734ea5 |
| winnow | 0.5.40 | MIT | https://crates.io/api/v1/crates/winnow/0.5.40/download | f593a95398737aeed53e489c785df13f3618e41dbcd6718c6addbf1395aa6876 |
| winnow | 1.0.4 | MIT | https://crates.io/api/v1/crates/winnow/1.0.4/download | 23b97319f7b8343df12cc98938e5c3eb436064524c8d2b4e30a1d3a36eecdf81 |
| writeable | 0.6.4 | Unicode-3.0 | https://crates.io/api/v1/crates/writeable/0.6.4/download | 3ad82d2a33cdc9674dc7465672f271e096168fcdbe0f799d9e6db8c5892679dc |
| wry | 0.55.1 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/wry/0.55.1/download | 186f9871daa55fd9c016578b810d149de58367113db7fb72b462d2323ce19514 |
| x11 | 2.21.0 | MIT | https://crates.io/api/v1/crates/x11/2.21.0/download | 502da5464ccd04011667b11c435cb992822c2c0dbde1770c988480d312a0db2e |
| x11-dl | 2.21.0 | MIT | https://crates.io/api/v1/crates/x11-dl/2.21.0/download | 38735924fedd5314a6e548792904ed8c6de6636285cb9fec04d5b1db85c1516f |
| yoke | 0.8.3 | Unicode-3.0 | https://crates.io/api/v1/crates/yoke/0.8.3/download | 709fe23a0424b6a435d82152b1bd3fdfb0833487d5fa90d05d42762a9891fef5 |
| yoke-derive | 0.8.3 | Unicode-3.0 | https://crates.io/api/v1/crates/yoke-derive/0.8.3/download | 33811428bee40dbceb6d545e95754741d17a6aef9a4849f0fd62e2ba4f412a78 |
| zerofrom | 0.1.8 | Unicode-3.0 | https://crates.io/api/v1/crates/zerofrom/0.1.8/download | 0ec05a11813ea801ff6d75110ad09cd0824ddba17dfe17128ea0d5f68e6c5272 |
| zerofrom-derive | 0.1.8 | Unicode-3.0 | https://crates.io/api/v1/crates/zerofrom-derive/0.1.8/download | f75b4683f6c7f45248d4d64056a24298c6281e0993356d7d1b4a1a962ef10d4a |
| zerotrie | 0.2.5 | Unicode-3.0 | https://crates.io/api/v1/crates/zerotrie/0.2.5/download | 4ea269c3bd32f0a32c321907a2ae912ba6f4649bb0fc764a15627e99a7095a3f |
| zerovec | 0.11.8 | Unicode-3.0 | https://crates.io/api/v1/crates/zerovec/0.11.8/download | bb0464e17806c1d976d5cba29399c7f08e516e279e2ba493f63123b5fca67dd8 |
| zerovec-derive | 0.11.6 | Unicode-3.0 | https://crates.io/api/v1/crates/zerovec-derive/0.11.6/download | 34df6fc39dbd26ddc9c10e6a2984476e13acce22e64e4487636ef494369225da |
| zlib-rs | 0.6.8 | Zlib | https://crates.io/api/v1/crates/zlib-rs/0.6.8/download | b268e58e7c693d7c271f93ffc4ba3b380412554231c85bf61ca7af91042a4112 |
| zmij | 1.0.23 | MIT | https://crates.io/api/v1/crates/zmij/1.0.23/download | 29666d0abbfad1e3dc4dcf6144730dd3a3ab225bbbdac83319345b1b44ccfc1b |

### Rust crates statically linked into Python wheels (upstream-declared) (136)

| component | version | declared licence | source | sha256 / integrity |
|---|---|---|---|---|
| ahash | 0.8.12 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/ahash/0.8.12/download | 5a15f179cd60c4584b8a8c596927aadc462e27f2ca70c04e0071964a73ba7a75 |
| aho-corasick | 1.1.3 | Unlicense OR MIT | https://crates.io/api/v1/crates/aho-corasick/1.1.3/download | 8e60d3430d3a69478ad0993f19238d2df97c507009a52b3c10addcd7f6bcb916 |
| allocator-api2 | 0.2.21 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/allocator-api2/0.2.21/download | 683d7910e743518b0e34f1186f92494becacb047c7b6bf616c96772180fef923 |
| asn1 | 0.24.1 | BSD-3-Clause | https://crates.io/api/v1/crates/asn1/0.24.1/download | c9795210620c0cb3f9a7ce4f882808c38e1ef7b347c90591dceae0886e031fb1 |
| asn1_derive | 0.24.1 | BSD-3-Clause | https://crates.io/api/v1/crates/asn1_derive/0.24.1/download | 909e307f1cc32bb8bccbd98f446e6d1bf03fa30f7b53a4337da7181ad30fa11a |
| autocfg | 1.3.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/autocfg/1.3.0/download | 0c4b4d0bd25bd0b74681c0ad21497610ce1b7c91b1022cd21c80c6fbdd9476b0 |
| base64 | 0.22.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/base64/0.22.1/download | 72b3254f16251a8381aa12e40e3c4d2f0199f8c6508fbecb9d91f575e0fbb8c6 |
| base64 | 0.23.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/base64/0.23.0/download | b25655df2c3cdd83c5e5b293b88acd880332b2ddadd7c30ac43144fdc0033da9 |
| bitflags | 2.13.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/bitflags/2.13.1/download | b588b76d00fde79687d7646a9b5bdf3cc0f655e0bbd080335a95d7e96f3587da |
| bitflags | 2.9.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/bitflags/2.9.1/download | 1b8e56985ec62d17e9c1001dc89c88ecd7dc08e47eba5ec7c29c7b5eeecde967 |
| bitvec | 1.0.1 | MIT | https://crates.io/api/v1/crates/bitvec/1.0.1/download | 1bc2832c24239b0141d5674bb9174f9d68a8b5b3f2753311927c172ca46f7e9c |
| bumpalo | 3.19.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/bumpalo/3.19.0/download | 46c5e41b57b8bba42a04676d81cb89e9ee8e859a1a66f80a5a72e1cb76b34d43 |
| cc | 1.0.101 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cc/1.0.101/download | ac367972e516d45567c7eafc73d24e1c193dcf200a8d94e9db7b3d38b349572d |
| cc | 1.4.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cc/1.4.0/download | 5add81bb678e6cb321aff7fa0dc7689ad82b112dbc032cea19f91d6b8e3582b9 |
| cfg-if | 1.0.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cfg-if/1.0.0/download | baf1de4339761588bc0619e3cbc0120ee582ebb74b53b4efbf79117bd2da40fd |
| cfg-if | 1.0.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/cfg-if/1.0.4/download | 9330f8b2ff13f34540b44e946ef35111825727b38d33286ef986142615121801 |
| displaydoc | 0.2.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/displaydoc/0.2.5/download | 97369cbbc041bc366949bc74d34658d6cda5621039731c6310521892a3a20ae0 |
| enum_dispatch | 0.3.13 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/enum_dispatch/0.3.13/download | aa18ce2bc66555b3218614519ac839ddb759a7d6720732f979ef8d13be147ecd |
| equivalent | 1.0.2 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/equivalent/1.0.2/download | 877a4ace8713b0bcf2a4e7eec82529c029f1d0619886d18145fea96c3ffe5c0f |
| find-msvc-tools | 0.1.9 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/find-msvc-tools/0.1.9/download | 5baebc0774151f905a1a2cc41989300b1e6fbb29aff0ceffa1064fdd3088d582 |
| foldhash | 0.2.0 | Zlib | https://crates.io/api/v1/crates/foldhash/0.2.0/download | 77ce24cb58228fbb8aa041425bb1050850ac19177686ea6e0f41a70416f56fdb |
| foreign-types | 0.3.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/foreign-types/0.3.2/download | f6f339eb8adc052cd2ca78910fda869aefa38d22d5cb648e6485e4d3fc06f3b1 |
| foreign-types-shared | 0.1.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/foreign-types-shared/0.1.1/download | 00b0228411908ca8685dba7fc2cdd70ec9990a6e753e89b6ac91a84c40fbaf4b |
| form_urlencoded | 1.2.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/form_urlencoded/1.2.2/download | cb4cb245038516f5f85277875cdaa4f7d2c9a0fa0468de06ed190163b1581fcf |
| funty | 2.0.0 | MIT | https://crates.io/api/v1/crates/funty/2.0.0/download | e6d5a32815ae3f33302d95fdcb2ce17862f8c65363dcfd29360480ba1001fc9c |
| getrandom | 0.3.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/getrandom/0.3.3/download | 26145e563e54f2cadc477553f1ec5ee650b00862f0a58bcd12cbdc5f0ea2d2f4 |
| hashbrown | 0.16.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/hashbrown/0.16.1/download | 841d1cc9bed7f9236f321df977030373f4a4163ae1a7dbfe1a51a2c1a51d9100 |
| heck | 0.5.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/heck/0.5.0/download | 2304e00983f87ffb38b55b444b5e3b60a884b5d30c0fca7d82fe33449bbe55ea |
| heck | 0.5.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/heck/0.5.0/download | 2304e00983f87ffb38b55b444b5e3b60a884b5d30c0fca7d82fe33449bbe55ea |
| hex | 0.4.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/hex/0.4.3/download | 7f24254aa9a54b5c858eaee2f5bccdb46aaf0e486a595ed5fd8f86ba55232a70 |
| icu_collections | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_collections/1.5.0/download | db2fa452206ebee18c4b5c2274dbf1de17008e874b4dc4f0aea9d01ca79e4526 |
| icu_locid | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_locid/1.5.0/download | 13acbb8371917fc971be86fc8057c41a64b521c184808a698c02acc242dbf637 |
| icu_locid_transform | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_locid_transform/1.5.0/download | 01d11ac35de8e40fdeda00d9e1e9d92525f3f9d887cdd7aa81d727596788b54e |
| icu_locid_transform_data | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_locid_transform_data/1.5.0/download | fdc8ff3388f852bede6b579ad4e978ab004f139284d7b28715f773507b946f6e |
| icu_normalizer | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_normalizer/1.5.0/download | 19ce3e0da2ec68599d193c93d088142efd7f9c5d6fc9b803774855747dc6a84f |
| icu_normalizer_data | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_normalizer_data/1.5.0/download | f8cafbf7aa791e9b22bec55a167906f9e1215fd475cd22adfcf660e03e989516 |
| icu_properties | 1.5.1 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_properties/1.5.1/download | 93d6020766cfc6302c15dbbc9c8778c37e62c14427cb7f6e601d849e092aeef5 |
| icu_properties_data | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_properties_data/1.5.0/download | 67a8effbc3dd3e4ba1afa8ad918d5684b8868b3b26500753effea8d2eed19569 |
| icu_provider | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_provider/1.5.0/download | 6ed421c8a8ef78d3e2dbc98a973be2f3770cb42b606e3ab18d6237c4dfde68d9 |
| icu_provider_macros | 1.5.0 | Unicode-3.0 | https://crates.io/api/v1/crates/icu_provider_macros/1.5.0/download | 1ec89e9337638ecdc08744df490b221a7399bf8d164eb52a665454e60e075ad6 |
| idna | 1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/idna/1.1.0/download | 3b0875f23caa03898994f6ddc501886a45c7d3d62d04d2d90788d47be1b1e4de |
| idna_adapter | 1.2.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/idna_adapter/1.2.0/download | daca1df1c957320b2cf139ac61e7bd64fed304c5040df000a745aa1de3b4ef71 |
| itoa | 1.0.11 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/itoa/1.0.11/download | 49f1f14873335454500d59611f1cf4a4b0f786f9ac11f4312a78e4cf2566695b |
| itoa | 1.0.18 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/itoa/1.0.18/download | 8f42a60cbdf9a97f5d2305f08a87dc4e09308d1276d28c869c684d7777685682 |
| jiter | 0.14.0 | MIT | https://crates.io/api/v1/crates/jiter/0.14.0/download | b6f3b5d3f84b36f4ad09fd1da896d23d9852a1aa86556578dd0289f43dce311d |
| js-sys | 0.3.77 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/js-sys/0.3.77/download | 1cfaf33c695fc6e08064efbc1f72ec937429614f25eef83af942d0e227c3a28f |
| lexical-parse-float | 1.0.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/lexical-parse-float/1.0.5/download | de6f9cb01fb0b08060209a057c048fcbab8717b4c1ecd2eac66ebfe39a65b0f2 |
| lexical-parse-integer | 1.0.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/lexical-parse-integer/1.0.5/download | 72207aae22fc0a121ba7b6d479e42cbfea549af1479c3f3a4f12c70dd66df12e |
| lexical-util | 1.0.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/lexical-util/1.0.6/download | 5a82e24bf537fd24c177ffbbdc6ebcc8d54732c35b50a3f28cc3f4e4c949a0b3 |
| libc | 0.2.185 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/libc/0.2.185/download | 52ff2c0fe9bc6cb6b14a0592c2ff4fa9ceb83eea9db979b0487cd054946a2b8f |
| libc | 0.2.189 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/libc/0.2.189/download | 3eaf3ede3fee6db1a4c2ee091bf8a8b4dccdc6d17f656fb07896ee72867612f2 |
| litemap | 0.7.3 | Unicode-3.0 | https://crates.io/api/v1/crates/litemap/0.7.3/download | 643cb0b8d4fcc284004d5fd0d67ccf61dfffadb7f75e1e71bc420f4688a3a704 |
| log | 0.4.27 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/log/0.4.27/download | 13dc2df351e3202783a1fe0d44375f7295ffb4049267b0f3018346dc122a1d94 |
| lru | 0.16.3 | MIT | https://crates.io/api/v1/crates/lru/0.16.3/download | a1dc47f592c06f33f8e3aea9591776ec7c9f9e4124778ff8a3c3b87159f7e593 |
| memchr | 2.7.4 | Unlicense OR MIT | https://crates.io/api/v1/crates/memchr/2.7.4/download | 78ca9ab1a0babb1e7d5695e3530886289c18cf2f87ec19a575a0abdce112e3a3 |
| num-bigint | 0.4.6 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/num-bigint/0.4.6/download | a5e44f723f1133c9deac646763579fdb3ac745e418f2a7af9cd0c431da1f20b9 |
| num-integer | 0.1.46 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/num-integer/0.1.46/download | 7969661fd2958a5cb096e56c8e1ad0444ac2bbcd0061bd28660485a44879858f |
| num-traits | 0.2.19 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/num-traits/0.2.19/download | 071dfc062690e90b734c0b2273ce72ad0ffa95f0c74596bc250dcfd960262841 |
| once_cell | 1.21.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/once_cell/1.21.3/download | 42f5e15c9953c5e4ccceeb2e7382a716482c34515315f7b03532b8b4e8393d2d |
| once_cell | 1.21.4 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/once_cell/1.21.4/download | 9f7c3e4beb33f85d45ae3e3a1792185706c8e16d043238c593331cc7cd313b50 |
| openssl | 0.10.81 | Apache-2.0 | https://crates.io/api/v1/crates/openssl/0.10.81/download | 77823a27f0babb03091cb9ed9ef80af3b39dbc82f97e8fa530374b7dafd87a45 |
| openssl | 4.0.2 | none read | https://crates.io/api/v1/crates/openssl/4.0.2/download | 736b467530f916737b7031310ccb21d8218c6229e61e8e160cd1d3458cd543a8 |
| openssl-macros | 0.1.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/openssl-macros/0.1.1/download | a948666b637a0f465e8564c73e89d4dde00d72d4d473cc972f390fc3dcee7d9c |
| openssl-sys | 0.9.117 | MIT | https://crates.io/api/v1/crates/openssl-sys/0.9.117/download | b47e7e6bb2c38cd930d25a23b40fa52e068c10e85f3e03a7f5ba5aaca5713695 |
| pem | 4.0.0 | MIT | https://crates.io/api/v1/crates/pem/4.0.0/download | d354a98a3d1251555de99e8fdd8afda05573c31b82f59063a7b0a29b5527f120 |
| percent-encoding | 2.3.2 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/percent-encoding/2.3.2/download | 9b4f627cb1b25917193a259e49bdad08f671f8d9708acfd5fe0a8c1455d87220 |
| pkg-config | 0.3.33 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pkg-config/0.3.33/download | 19f132c84eca552bf34cab8ec81f1c1dcc229b811638f9d283dceabe58c5569e |
| portable-atomic | 1.14.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/portable-atomic/1.14.0/download | 3d20d5497ef88037a52ff98267d066e7f11fcc5e99bbfbd58a42336193aacec3 |
| portable-atomic | 1.6.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/portable-atomic/1.6.0/download | 7170ef9988bc169ba16dd36a7fa041e5c4cbeb6a35b76d4c03daded371eae7c0 |
| proc-macro2 | 1.0.107 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro2/1.0.107/download | 985e7ec9bb745e6ce6535b544d84d6cd6f7ad8bd711c398938ae983b91a766d9 |
| proc-macro2 | 1.0.86 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/proc-macro2/1.0.86/download | 5e719e8df665df0d1c8fbfd238015744736151d4445ec0836b8e628aae103b77 |
| pyo3 | 0.28.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3/0.28.3/download | 91fd8e38a3b50ed1167fb981cd6fd60147e091784c427b8f7183a7ee32c31c12 |
| pyo3 | 0.29.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3/0.29.0/download | cd274650b21d4bfc26a0a47587962c1edb425f69287324355cd040c3ea66071c |
| pyo3-build-config | 0.28.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-build-config/0.28.3/download | e368e7ddfdeb98c9bca7f8383be1648fd84ab466bf2bc015e94008db6d35611e |
| pyo3-build-config | 0.29.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-build-config/0.29.0/download | c5e2a7d2f0d013342f295c048ad19237add5154a55b1c5a254c0ec93d4109078 |
| pyo3-ffi | 0.28.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-ffi/0.28.3/download | 7f29e10af80b1f7ccaf7f69eace800a03ecd13e883acfacc1e5d0988605f651e |
| pyo3-ffi | 0.29.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-ffi/0.29.0/download | ca85c467da1bbc8d866eea5deff9cf29ea5f7785054a17da36e65bda9c05845b |
| pyo3-macros | 0.28.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-macros/0.28.3/download | df6e520eff47c45997d2fc7dd8214b25dd1310918bbb2642156ef66a67f29813 |
| pyo3-macros | 0.29.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-macros/0.29.0/download | 9ac53762fd065daa3194dd09337a38bd793a188100fd1a9304c4ab312d901771 |
| pyo3-macros-backend | 0.28.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-macros-backend/0.28.3/download | c4cdc218d835738f81c2338f822078af45b4afdf8b2e33cbb5916f108b813acb |
| pyo3-macros-backend | 0.29.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/pyo3-macros-backend/0.29.0/download | 4ca3a1557399783172dc5bf39cfca835157732532cba56b71d2292161e53b362 |
| python3-dll-a | 0.2.14 | MIT | https://crates.io/api/v1/crates/python3-dll-a/0.2.14/download | d381ef313ae70b4da5f95f8a4de773c6aa5cd28f73adec4b4a31df70b66780d8 |
| quote | 1.0.44 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/quote/1.0.44/download | 21b2ebcf727b7760c461f091f9f0f539b77b8e87f2fd88131e7f1b433b3cece4 |
| quote | 1.0.47 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/quote/1.0.47/download | 1fbf4db142a473a8d80c26bbf18454ed458bf8d26c8219c331daecfdbd079001 |
| r-efi | 5.2.0 | MIT OR Apache-2.0 OR LGPL-2.1-or-later | https://crates.io/api/v1/crates/r-efi/5.2.0/download | 74765f6d916ee2faa39bc8e68e4f3ed8949b48cccdac59983d287a7cb71ce9c5 |
| radium | 0.7.0 | MIT | https://crates.io/api/v1/crates/radium/0.7.0/download | dc33ff2d4973d518d823d61aa239014831e521c75da58e3df4840d3f47749d09 |
| regex | 1.12.3 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex/1.12.3/download | e10754a14b9137dd7b1e3e5b0493cc9171fdd105e0ab477f51b72e7f3ac0e276 |
| regex-automata | 0.4.13 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex-automata/0.4.13/download | 5276caf25ac86c8d810222b3dbb938e512c55c6831a10f3e6ed1c93b84041f1c |
| regex-syntax | 0.8.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/regex-syntax/0.8.5/download | 2b15c43186be67a4fd63bee50d0303afffcef381492ebe2c5d87f324e1b8815c |
| rustversion | 1.0.17 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/rustversion/1.0.17/download | 955d28af4278de8121b7ebeb796b6a45735dc01436d898801014aced2773a3d6 |
| self_cell | 1.3.0 | Apache-2.0 OR GPL-2.0-only | https://crates.io/api/v1/crates/self_cell/1.3.0/download | 2ab42ca02749e120097e328d91d415325bdf43b1c72c4c8badf37375fe40a813 |
| serde | 1.0.228 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde/1.0.228/download | 9a8e94ea7f378bd32cbbd37198a4a91436180c5bb472411e48b5ec2e2124ae9e |
| serde_core | 1.0.228 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_core/1.0.228/download | 41d385c7d4ca58e59fc732af25c3983b67ac852c1a25000afe1175de458b67ad |
| serde_derive | 1.0.228 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_derive/1.0.228/download | d540f220d3187173da220f885ab66608367b6574e925011a9353e4badda91d79 |
| serde_json | 1.0.149 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/serde_json/1.0.149/download | 83fc039473c5595ace860d8c4fafa220ff474b3fc6bfdb4293327f1a37e94d86 |
| shlex | 2.0.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/shlex/2.0.1/download | f8fadd59c855ef2080decdef8ff161eb6661b86933c9d82e5ba29dc602a55aba |
| smallvec | 1.15.1 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/smallvec/1.15.1/download | 67b1b7a3b5fe4f1376887184045fcf45c69e92af734b7aaddc05fb777b6fbd03 |
| speedate | 0.17.0 | MIT | https://crates.io/api/v1/crates/speedate/0.17.0/download | aba069c070b5e213f2a094deb7e5ed50ecb092be36102a4f4042e8d2056d060e |
| stable_deref_trait | 1.2.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/stable_deref_trait/1.2.0/download | a8f112729512f8e442d81f95a8a7ddf2b7c6b8a1a6f509a95864142b30cab2d3 |
| static_assertions | 1.1.0 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/static_assertions/1.1.0/download | a2eb9349b6444b326872e140eb1cf5e7c522154d69e7a0ffb0fb81c06b37543f |
| strum | 0.27.2 | MIT | https://crates.io/api/v1/crates/strum/0.27.2/download | af23d6f6c1a224baef9d3f61e287d2761385a5b88fdab4eb4c6f11aeb54c4bcf |
| strum_macros | 0.27.2 | MIT | https://crates.io/api/v1/crates/strum_macros/0.27.2/download | 7695ce3845ea4b33927c055a39dc438a45b059f7c1b3d91d38d10355fb8cbca7 |
| syn | 2.0.119 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/syn/2.0.119/download | 872831b642d1a07999a962a351ed35b955ea2cfc8f3862091e2a240a84f17297 |
| syn | 2.0.82 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/syn/2.0.82/download | 83540f837a8afc019423a8edb95b52a8effe46957ee402287f4292fae35be021 |
| synstructure | 0.13.1 | MIT | https://crates.io/api/v1/crates/synstructure/0.13.1/download | c8af7666ab7b6390ab78131fb5b0fce11d6b7a6951602017c35fa82800708971 |
| tap | 1.0.1 | MIT | https://crates.io/api/v1/crates/tap/1.0.1/download | 55937e1799185b12863d447f42597ed69d9928686b8d88a1df17376a097d8369 |
| target-lexicon | 0.13.4 | Apache-2.0 WITH LLVM-exception | https://crates.io/api/v1/crates/target-lexicon/0.13.4/download | b1dd07eb858a2067e2f3c7155d54e929265c264e6f37efe3ee7a8d1b5a1dd0ba |
| target-lexicon | 0.13.5 | Apache-2.0 WITH LLVM-exception | https://crates.io/api/v1/crates/target-lexicon/0.13.5/download | adb6935a6f5c20170eeceb1a3835a49e12e19d792f6dd344ccc76a985ca5a6ca |
| tinystr | 0.7.6 | Unicode-3.0 | https://crates.io/api/v1/crates/tinystr/0.7.6/download | 9117f5d4db391c1cf6927e7bea3db74b9a1c1add8f7eda9ffd5364f40f57b82f |
| unicode-ident | 1.0.12 | (MIT OR Apache-2.0) AND Unicode-DFS-2016 | https://crates.io/api/v1/crates/unicode-ident/1.0.12/download | 3354b9ac3fae1ff6755cb6db53683adb661634f67557942dea4facebec0fee4b |
| unicode-ident | 1.0.24 | (MIT OR Apache-2.0) AND Unicode-3.0 | https://crates.io/api/v1/crates/unicode-ident/1.0.24/download | e6e4313cd5fcd3dad5cafa179702e2b244f760991f45397d14d4ebf38247da75 |
| url | 2.5.8 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/url/2.5.8/download | ff67a8a4397373c3ef660812acab3268222035010ab8680ec4215f38ba3d0eed |
| utf16_iter | 1.0.5 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/utf16_iter/1.0.5/download | c8232dd3cdaed5356e0f716d285e4b40b932ac434100fe9b7e0e8e935b9e6246 |
| utf8_iter | 1.0.4 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/utf8_iter/1.0.4/download | b6c140620e7ffbb22c2dee59cafe6084a59b5ffc27a8859a5f0d494b5d52b6be |
| uuid | 1.23.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/uuid/1.23.0/download | 5ac8b6f42ead25368cf5b098aeb3dc8a1a2c05a3eee8a9a1a68c640edbfc79d9 |
| vcpkg | 0.2.15 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/vcpkg/0.2.15/download | accd4ea62f7bb7a82fe23066fb0957d48ef677f6eeb8215f372f52e48bb32426 |
| version_check | 0.9.5 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/version_check/0.9.5/download | 0b928f33d975fc6ad9f86c8f283853ad26bdd5b10b7f1542aa2fa15e2289105a |
| wasi | 0.14.2+wasi-0.2.4 | Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT | https://crates.io/api/v1/crates/wasi/0.14.2+wasi-0.2.4/download | 9683f9a5a998d873c0d21fcbe3c083009670149a8fab228644b8bd36b2c48cb3 |
| wasm-bindgen | 0.2.100 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/wasm-bindgen/0.2.100/download | 1edc8929d7499fc4e8f0be2262a241556cfc54a0bea223790e71446f2aab1ef5 |
| wasm-bindgen-backend | 0.2.100 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/wasm-bindgen-backend/0.2.100/download | 2f0a0651a5c2bc21487bde11ee802ccaf4c51935d0d3d42a6101f98161700bc6 |
| wasm-bindgen-macro | 0.2.100 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/wasm-bindgen-macro/0.2.100/download | 7fe63fc6d09ed3792bd0897b314f53de8e16568c2b3f7982f468c0bf9bd0b407 |
| wasm-bindgen-macro-support | 0.2.100 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/wasm-bindgen-macro-support/0.2.100/download | 8ae87ea40c9f689fc23f209965b6fb8a99ad69aeeb0231408be24920604395de |
| wasm-bindgen-shared | 0.2.100 | MIT OR Apache-2.0 | https://crates.io/api/v1/crates/wasm-bindgen-shared/0.2.100/download | 1a05d73b933a847d6cccdda8f838a22ff101ad9bf93e33684f39c1f5f0eece3d |
| wit-bindgen-rt | 0.39.0 | Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT | https://crates.io/api/v1/crates/wit-bindgen-rt/0.39.0/download | 6f42320e61fe2cfd34354ecb597f86f413484a798ba44a8ca1165c58d42da6c1 |
| write16 | 1.0.0 | Apache-2.0 OR MIT | https://crates.io/api/v1/crates/write16/1.0.0/download | d1890f4022759daae28ed4fe62859b1236caebfc61ede2f63ed4e695f3f6d936 |
| writeable | 0.5.5 | Unicode-3.0 | https://crates.io/api/v1/crates/writeable/0.5.5/download | 1e9df38ee2d2c3c5948ea468a8406ff0db0b29ae1ffde1bcf20ef305bcc95c51 |
| wyz | 0.5.1 | MIT | https://crates.io/api/v1/crates/wyz/0.5.1/download | 05f360fc0b24296329c78fda852a1e9ae82de9cf7b27dae4b7f62f118f77b9ed |
| yoke | 0.7.4 | Unicode-3.0 | https://crates.io/api/v1/crates/yoke/0.7.4/download | 6c5b1314b079b0930c31e3af543d8ee1757b1951ae1e1565ec704403a7240ca5 |
| yoke-derive | 0.7.4 | Unicode-3.0 | https://crates.io/api/v1/crates/yoke-derive/0.7.4/download | 28cc31741b18cb6f1d5ff12f5b7523e3d6eb0852bbbad19d73905511d9849b95 |
| zerocopy | 0.8.25 | BSD-2-Clause OR Apache-2.0 OR MIT | https://crates.io/api/v1/crates/zerocopy/0.8.25/download | a1702d9583232ddb9174e01bb7c15a2ab8fb1bc6f227aa1233858c351a3ba0cb |
| zerocopy-derive | 0.8.25 | BSD-2-Clause OR Apache-2.0 OR MIT | https://crates.io/api/v1/crates/zerocopy-derive/0.8.25/download | 28a6e20d751156648aa063f3800b706ee209a32c0b4d9f24be3d980b01be55ef |
| zerofrom | 0.1.4 | Unicode-3.0 | https://crates.io/api/v1/crates/zerofrom/0.1.4/download | 91ec111ce797d0e0784a1116d0ddcdbea84322cd79e5d5ad173daeba4f93ab55 |
| zerofrom-derive | 0.1.4 | Unicode-3.0 | https://crates.io/api/v1/crates/zerofrom-derive/0.1.4/download | 0ea7b4a3637ea8669cedf0f1fd5c286a17f3de97b8dd5a70a6c167a1730e63a5 |
| zerovec | 0.10.4 | Unicode-3.0 | https://crates.io/api/v1/crates/zerovec/0.10.4/download | aa2b893d79df23bfb12d5461018d408ea19dfafe76c2c7ef6d4eba614f8ff079 |
| zerovec-derive | 0.10.3 | Unicode-3.0 | https://crates.io/api/v1/crates/zerovec-derive/0.10.3/download | 6eafa6dfb17584ea3e2bd6e76e0cc15ad7af12b09abdd1ca55961bed9b1063c6 |
| zmij | 1.0.6 | MIT | https://crates.io/api/v1/crates/zmij/1.0.6/download | aac060176f7020d62c3bcc1cdbcec619d54f48b07ad1963a3f80ce7a0c17755f |

## 3. Parts added by the installer tools

(none listed here; see section 4)

## 4. Shipped components for which no corresponding source is named in this file

- scheduler (version unknown) (MIT): version unknown (banner only): the source package cannot be named
- Operating-system libraries that the AppImage bundler copies from the build machine into the AppImage (WebKitGTK, GTK, GLib, GStreamer and their dependencies, from the build machine's Ubuntu packages) are not in the SBOM. Each of them is listed, with its Ubuntu package, exact package version, source package and source version, in linux-appimage-inventory-<arch>.json, published with the AppImage; their exact source packages are published as files of the same GitHub release, listed in linux-appimage-sources-index.json; their copyright files are inside the AppImage under usr/share/doc. The .deb does not contain them.
- The AppImage runtime that the AppImage tools put in front of the AppImage (the type2 runtime, which statically links libfuse, squashfuse and zstd) and the AppRun and linuxdeploy-plugin-gtk start-up scripts inside the AppImage are not in the SBOM. They are listed in linux-appimage-inventory-<arch>.json; the runtime's sources are published as files of the same GitHub release, listed in linux-appimage-sources-index.json; their licence texts are inside the AppImage under usr/share/doc/appimage-tools.
- The Ubuntu packages that the Snap package stages (snap/snapcraft.yaml, stage-packages, with their dependencies) are not in the SBOM. Each of them is listed, with its exact package version, source package and source version, in snap-inventory-<arch>.json, published on the GitHub release of this version; their exact source packages are published as files of that release, listed in snap-sources-index.json; their copyright files are inside the snap under usr/share/doc. The start-up scripts of the snap's gnome extension are generated by snapcraft.

The SBOM of this build records these limits on what it lists; parts they describe may be shipped without a row in this file:

- L-CPYTHON-EXT: CPython extension modules embed or link zlib, expat, libmpdec, bz2, xz/lzma, sqlite and others depending on the interpreter build; the interpreter's own bundled-software list is not part of the archive and is not enumerated.
- L-DUCKDB: DuckDB (_duckdb extension) statically embeds third-party libraries; they cannot be enumerated from the shipped binary and the wheel carries no component SBOM. Only the duckdb wheel and its licence file are listed.
- L-HELPER-CRATES: The agent helper's crates are those cargo resolves for the build target from deploy/mcp-helper/Cargo.lock; the binary is cross-checked by crate source-path strings (a lower bound), see verify_sbom.py.
- L-LAUNCHER-CRATES: Crates are those cargo resolves for the build target from Cargo.lock; crates.io checksums are of the .crate archives. The binary is cross-checked by crate source-path strings (a lower bound), see verify_sbom.py.
- L-LIBFFI: _cffi_backend (and the CPython _ctypes module) link libffi; version not discoverable from the shipped binaries.
- L-LIBYAML: The PyYAML _yaml extension statically links libyaml; its version and licence text are not discoverable from the shipped binary.
- L-OS: Operating-system libraries and frameworks (libSystem, libedit, WebKit, WebView2, ...) are loaded from the OS, are not shipped, and are not listed.
- L-PYDANTIC-CORE: pydantic_core statically links Rust crates; the list here is the SBOM embedded in the wheel (upstream-declared) when the wheelhouse was supplied, not a reading of the compiled binary.

## 5. Rebuilding from the pinned inputs

1. `git clone https://github.com/redevops-io/agentic-os && git checkout 4d34bf7e426d0c6e6c17f9aafc26db5d10423729`
2. Toolchain: the versions in `packaging/toolchain.env` of that commit (CPython, PyInstaller, Rust, tauri-cli, uv).
3. `./packaging/build-all.sh` (Python wheels are installed with `--require-hashes`, the launcher is built with `cargo --locked`).
4. `./packaging/build-sbom.sh` regenerates and verifies the component list; `./packaging/verify-reproducible.sh`
   reports which outputs are byte-identical across two clean builds.
