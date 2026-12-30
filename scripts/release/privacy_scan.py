#!/usr/bin/env python3
"""Refuse to publish personal or secret data.

  privacy_scan.py scan PATH... [--require-open] [--denylist FILE]... [--license-file FILE] [--json OUT]
  privacy_scan.py stage --into NEWDIR [--channel CH] [PUBLISHED_NAME=]FILE...   scan first, then copy under the published names; any
      finding: nothing is copied. An installer is staged only with --channel, and only when its release state is the one that channel
      takes (packaging/release_state.py: github-prerelease takes a release candidate, github-release a release)
  privacy_scan.py encode-denylist FILE | gh secret set PRIVACY_DENYLIST   the one-line form a CI secret must have; never to a terminal

Why: signing evidence is written on a person's machine and published as a release asset. Tool output in it can name that person's account and
home directory, and credentials or private network details can end up in any record. This check runs at every step that leads to publication.

Output never contains a matched value. A finding is reported as RULE, LOCATION (file, archive member, line) and count; locations are themselves
redacted, because an archive member can be called after a person. Exit status: 0 clean, 1 findings or something could not be scanned,
2 the check itself is misconfigured. Scanning nothing is not a pass.

TWO PROFILES, chosen by the published file's name
  evidence   every file that is not an installer (signing evidence, checksum lists, manifests, signatures, SBOMs, notes, zip/tar archives).
             EVERY rule applies, at every depth of every archive. It fails closed: a file or member that cannot be read, decompressed or
             understood (unknown binary, corrupt or encrypted archive, symlink, too deep or too large) is itself a finding.
  installer  .dmg .msi .exe .deb .AppImage .rpm .snap .msix .pkg. Containers are opened where a tool exists (zip, tar, gzip, xz, bzip2, ar/deb and
             PyInstaller natively; dmg, msi, NSIS, AppImage, rpm and snap with 7zz/7z/msiextract/unsquashfs/hdiutil). A container that cannot
             be opened is reported as NOT OPENED, and with --require-open it is a failure. Installers carry thousands of third-party files, whose
             build paths, maintainer addresses and example network addresses are not ours, so ONLY these rules apply inside them:
               identity.*  the running account name, its home directory and the private denylist
               secret.*    tokens and credentials (not the documentation-prone shapes: JWT, bearer, basic auth, password in URL).
                           secret.private-key applies only to TEXT members that carry a key body: libraries such as libgnutls embed self-test
                           private keys inside the binary. A stray key FILE in an installer is text and is found.

IDENTITIES ARE NEVER WRITTEN IN THIS REPOSITORY. Account names are detected by shape (a home directory path, the owner column of `ls -l`, the
owner field of a tar header). In addition the running account name is taken at run time, and a private denylist may be supplied from outside the
repository: --denylist FILE, PRIVACY_DENYLIST_FILE=<path> (one term per line, # comments) or PRIVACY_DENYLIST (newline separated, or the
single line "b64:<base64 of that text>", which is the only form accepted under GitHub Actions). A term of several words also matches them
joined or separated by . _ + - or spaces. --require-denylist refuses to run without one.

NOTHING PRIVATE REACHES A LOG, AND THIS DOES NOT RELY ON SECRET MASKING (which misses lines of a multi-line value and substrings)
  * No matched value and no term is ever printed or written to the report.
  * WITH THE PRIVATE DENYLIST LOADED, NOTHING PRINTED DEPENDS ON THE LIST OR NAMES A FILE, for any rule. A published file is printed as a
    label of its bytes (sha256:<16 hex>) or, for a GitHub asset without a digest, of its public id (asset-id:<n>): asset_labels. A finding
    inside an archive is printed as <label>![member path withheld], with its rule and count, whatever the member: no member path and no line.
    Withholding only the paths or names that hold a listed term would show anyone who compares the public log with a run of their own which
    one holds it; printing them would print the term. The owner sees names and exact paths locally, on a trusted machine only:
    `publish.py denylist-report` for the term findings, a local scan without --denylist for every other rule.
  * Without the denylist a file is printed by its name and a finding inside an archive names the member's real path and line
    (asset.tar!dir/file.py:12). Where a member path contains a fragment of the running account name or its home directory, the path is
    withheld from that component on ([member path withheld]); a file name that does is replaced by file-N.
  * A finding of a rule that matches a run-time term (identity.denylist, identity.running-account, identity.home-directory) never names
    its member or line: those point at the term in a public file. Its location is a keyed fingerprint instead (asset.tar!<denylist location
    0123...>): an HMAC of the member path and line under a key derived (PBKDF2) from the terms of that rule, so only someone holding the same
    terms can tell which member and line it is. `publish.py denylist-report` lists them with their paths, for the owner only, locally, and
    owner-signed acceptance records (scripts/release/privacy_acceptance.py) name them by these fingerprints.
  * Errors never repeat content, paths or arguments: an unexpected exception prints its type only, usage errors do not echo the command line,
    warnings and unraisable-exception output are suppressed.
  * The denylist variables are removed from this process's environment once read, so no tool started to open an installer inherits them.
  The one thing a workflow shows is the single opaque line of the secret in a step's own environment header, which GitHub masks as one exact
  string. Workflows must not print their environment or reference the variable in a command (tests/test_privacy_scan.py checks them).

ALLOWANCES (all narrow, all here; evidence gets only the first three)
  * CI runner and operating system home directories (ALLOWED_HOME_NAMES) and placeholders such as <user>, <home>, $USER, %USERNAME%.
  * Automated no-reply addresses (AUTOMATED_EMAILS), GitHub's no-reply domain and the reserved example domains (RFC 2606). Public contact
    addresses of the project are NOT written here: whoever runs the check names them in PRIVACY_PUBLIC_EMAILS (whitespace or comma
    separated, whole addresses only). Without it they are reported like any other address.
  * host.docker.internal, gateway.docker.internal and metadata.google.internal, which name no particular machine, and adduser.local, the
    file name of Debian's adduser hook example that snap source inventories list.
  * LICENSE PASSAGE, installers and licence/notices files only, identity rules only: LICENSE.md deliberately names its author. The allowance is
    the exact paragraph of LICENSE.md whose sha256 is in LICENSE_PASSAGE_SHA256 (the wordings the release lines carry, whichever line the
    scanner is checked out from; none at all if its own LICENSE.md carries neither): those bytes, and nothing else, are ignored. The same name
    anywhere else is still a finding. If the paragraph changes, the allowance stops applying until the pin is reviewed. Evidence gets none.
    A fourth wording, the same authorship paragraph as context-runtime v0.7.5 publishes it, is the exact pin PX-6 below: it is narrower
    (licence/notices files only, also inside a desktop installer, never any other member of one) and it expires on PINS_REVIEW_BY.

EXACT PINS (four, approved one by one; there is no blanket exception and no pattern). A pin names bytes by their sha256. It is never a name, a
shape or a rule switched off. Every pin is reviewed by PINS_REVIEW_BY (2027-03-01): from that day no pin applies (the check fails closed, the
watch goes red) and tests/test_privacy_pins.py fails until the owner re-reviews. Changing a pin means changing this text, NOTES_PINS,
LICENCE_FILE_PINS, NOTICES_FILE_PINS, INSTALLER_LICENCE_PINS or NOTICES_PASSAGE_SHA256, and the tests, in one reviewed change. Nothing private is written here: only public tags, ids and hashes.

  PX-1  Six old release-notes pages (the watch only).
    Reason: GitHub generated the notes of these six releases; each "What's Changed" line ends in " by @<login> in <pull request URL>", and the
    login is the owner's public account. They are public, fixed text. The pins keep the watch from being red for them without allowing the
    login anywhere else.
    Where: publish.py watch, on the page `<release name>\\n\\n<body>\\n` (UTF-8) it builds for a release, through Scanner.allow_pinned_notes.
    Match: ALL of the release tag, the GitHub release id and the sha256 of the exact page equal a NOTES_PINS entry; then only a finding of
    identity.denylist or identity.running-account on a line listed in that entry is allowed. Any other rule, any other line, any other byte:
    refused. Pins (tag, release id, sha256 of the page, allowed lines):
      v0.3.2   391529784  40cfaeda8232534e0397bef74a0ea0bd4d798f31aaa2213864db076dd9e3f09b  14-27
      v0.3.28  412198619  1e793d3f898fa8eb433e1f8e54e0d5f0d2c575adf03faa563b250a8224701f60  4-13
      v0.3.29  412674970  2baa7b55ce14064d60023cc437c57ac53718dc38c0c089e3b54b4e4f31563276  4-8
      v0.3.30  412783589  c01d9fa6658a0198824f33d2f5980bb4e425b0f714d6c3aa688fa4cf155b4fc4  4-7
      v0.3.40  419944446  ea9d933e0acb0dedf6735095a7865406ac10c0f72aeb43d39d48c88d2444cc00  4-7
      v0.3.41  419964641  c0180d3ab4c23ca550d15ab3f3224f656f5be6bfeb0121dadba8a53dbe8257c8  4-5
    Never applies to: publish.py github or r2, the release-publish gate, native-packaging, any release asset (evidence, checksum lists, manifests,
    SBOMs, installers), any other tag or release id, any page whose bytes differ by one byte, any image. A new release's notes get no pin.
    Review: any edit, deletion or re-creation of one of the six releases; otherwise by PINS_REVIEW_BY.

  PX-3  The licence paragraph of context_runtime 0.4.1 inside the edge-sentinel image (the image gate only).
    Reason: the image installs the dependency context_runtime 0.4.1 (pinned by commit and archive sha256 in apps/edge-sentinel). Its
    dist-info/licenses/LICENSE.md carries the same deliberate authorship paragraph as this repository's LICENSE.md, in a third wording that
    LICENSE_PASSAGE_SHA256 does not pin. The text is public (the dependency's repository) and is licence text; the paragraph's words are not written here.
    Where: image_gate.py with --image ghcr.io/redevops-io/edge-sentinel (scan-layout takes it as an argument, scan-published derives it from the
    reference). Only identity.* rules are affected: secret.* and every other rule read the unblanked bytes.
    Match (LICENCE_FILE_PINS): ALL of
      image                ghcr.io/redevops-io/edge-sentinel
      member path          opt/venv/lib/python3.12/site-packages/context_runtime-0.4.1.dist-info/licenses/LICENSE.md  (exactly, as the only member of a layer's decompressed tar)
      file sha256, size    3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8, 3168 bytes
      blanked bytes        file offsets 2506 up to 3096 (590 bytes): the paragraph that begins "All authoring commits in this repository", sha256
                           96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368
    Two passes find the same bytes, so both are covered: (1) the member itself, whose whole content must hash to the file sha256; (2) the raw
    pass over a layer's decompressed tar, where the 590 bytes are blanked only where the 3168-byte window that starts 2506 bytes before the
    paragraph's first words hashes to the file sha256 and the 590 bytes hash to the paragraph sha256 (raw-layer-pass window rule).
    Never applies to: evidence, release assets, notes or installers; any other image (also an image the caller did not name); any other member
    path, file name or dependency version; any file that differs by one byte, even in another paragraph; any secret rule; a layer the pin
    did not match. Without --image nothing is pinned.
    Review: any change of the context-runtime pin in apps/edge-sentinel (commit 69fcf6891e90c64ad40a2f0b62da27142f623a6d, archive sha256
    a705767b7710c29a7ab0f9d1f4d43467862882eeece690bd7d71761e5389887a), a new release of it, or any edit of its LICENSE.md (the pin then stops
    applying by itself); otherwise by PINS_REVIEW_BY.

  PX-5  The same licence paragraph of context_runtime: 0.7.5 in the redevops-projects image, 0.7.1 in the desktop 0.1.10 notices file,
        0.7.4 in the desktop 0.1.11 notices file, 0.7.5 in the desktop 0.1.12 notices file, and the dependency's own LICENSE.md
        (0.7.4, 0.7.5) inside a desktop 0.1.11 or 0.1.12 installer.
    Decision: owner-approved 2026-12-09 (coordinator relay), like PX-3. The kernel 0.8.x line and desktop 0.1.10 (build commit
    3674c5b4312c712ec5f3e0549819ab5213e57767) pin context-runtime v0.7.1. Its LICENSE.md is byte for byte the file PX-3 pins (same sha256,
    size and paragraph), so it carries the same deliberate authorship paragraph. The desktop build copies that file into
    Licenses/THIRD_PARTY_NOTICES.txt of every installer, which the sidecar also bundles. The text is public (the dependency's repository)
    and is licence text. The paragraph's words are not written here.
    Amendment, owner-approved 2026-12-12: (a)'s member path moves from context_runtime-0.7.1.dist-info to context_runtime-0.7.3.dist-info,
    because the kernel pins context-runtime v0.7.3 (tag object e76d480cdbbe72ab1804873c4c3d9c5898c72451, commit
    817f9a4af386de86892c33c9952a781116ea6a23). Its LICENSE.md is still byte for byte the same file (same sha256, size, offset, length and
    paragraph sha256); nothing else in (a) changes, nor PINS_REVIEW_BY. This supersedes the 0.7.2 request, which was never applied. (b) is
    unchanged: it still names only the seven desktop 0.1.10 notices files built with context-runtime v0.7.1.
    Amendment, 2026-12-15, within the existing decision (the owner's release approval of 2026-12-15 keeps it and authorizes no licence
    change): (a)'s member path moves from context_runtime-0.7.3.dist-info to context_runtime-0.7.4.dist-info, because the kernel pins
    context-runtime v0.7.4 (tag object a23049ee5170f0358fd4053e700244878f648059, commit 1a221f5dfacd5241650153c0901d8e5bf22b6a70).
    Its LICENSE.md, LICENSE and LICENSE-COMMONS-CLAUSE are byte for byte the v0.7.3 files (same sha256, size, offset, length and
    paragraph sha256, checked on both built wheels); nothing else in (a) changes, nor PINS_REVIEW_BY. (b) is unchanged.
    Amendment, owner-approved 2026-12-15 (O-0c, coordinator relay), within the existing decision, no licence change: desktop 0.1.11, build
    commit 8cf9e4eb29f9427571108498d215b219bd32fb15 (tree f1f78b002937acf5f4a8c788a6025e3919ac93b9), built with context-runtime v0.7.4.
    (b) adds its seven notices files (five platforms and two snaps); in every one the 590 bytes at the listed offset hash to the same
    paragraph sha256; only the file hashes, sizes and offsets are new. The 0.1.10 rows stay: they still describe published files. (c) is new:
    context-runtime v0.7.4 reads its own version through importlib.metadata (context_runtime/learning/state.py), so PyInstaller now bundles
    its dist-info in the sidecar, licenses/LICENSE.md included; that file is byte for byte the file (a) pins (same sha256, size, offset,
    length and paragraph sha256) and is pinned by those values for desktop installers only. The licence files stay in the distribution.
    Nothing else in (a) or (b) changes, nor PINS_REVIEW_BY.
    Amendment, 2026-12-22, within the existing decision (the owner's consolidated v0.8.6 mandate keeps licensing and authorizes no
    licence change): (a)'s member path moves from context_runtime-0.7.4.dist-info to context_runtime-0.7.5.dist-info, because the kernel
    pins context-runtime v0.7.5 (tag object 34fac492da544f27de3572762c6d3a8fd3da5048, commit 0026402292241af9b44eabeb9f3b612b1c164aaa).
    Its LICENSE.md, LICENSE and LICENSE-COMMONS-CLAUSE are byte for byte the v0.7.4 files (same sha256, size, offset, length and
    paragraph sha256, checked on the built wheel); nothing else in (a) changes, nor PINS_REVIEW_BY. (b) and (c) are unchanged: they
    describe the published desktop 0.1.10 and 0.1.11 installers, and a desktop 0.1.12 installer is a new candidate (Review, below).
    Amendment, owner-approved 2026-12-22 (the owner's approval for kernel v0.8.6 / desktop 0.1.12), within the existing decision: desktop
    0.1.12, build commit 0c419c1780a6d38c99bdbe61f9bf0466de1b58b2 (tree 60f68503a939654c7573325426c43f6bca9f2257; freeze merge
    026d34e0a4bdf65551da72cccf4afd187017c3cf), built with context-runtime v0.7.5: native-packaging 51302906003 (macOS, Linux amd64
    and arm64), Windows prebuilds 51332901341 (x64) and 51332907169 (arm64), snap build 51332913038. (b) adds its seven notices files
    (five platforms and two snaps); in every one the 590 bytes at the listed offset hash to the same paragraph sha256; only the file
    hashes, sizes and offsets are new. (c) adds the path context_runtime-0.7.5.dist-info/licenses/LICENSE.md: in all nine 0.1.12
    installers that file is byte for byte the v0.7.4 file (c) already pins (same sha256, size, offset, length and paragraph sha256),
    which is the licence text approved before. The 0.1.10 and 0.1.11 rows stay: they still describe published files. The approval
    covers these release artifacts and the dependency-version amendment only: it does not authorize relicensing, a change of
    distribution rights, additional bundled dependencies or Enterprise activation. Nothing else in (a), (b) or (c) changes, nor
    PINS_REVIEW_BY.
    Only identity.* rules are affected: secret.* and every other rule read the unblanked bytes.
    (a) The image (LICENCE_FILE_PINS, the PX-3 mechanism and its window rule, unchanged): image_gate.py with
        --image ghcr.io/redevops-io/redevops-projects only. Without --image nothing is pinned.
      member path          usr/local/lib/python3.12/site-packages/context_runtime-0.7.5.dist-info/licenses/LICENSE.md
      file sha256, size    3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8, 3168 bytes
      blanked bytes        file offsets 2506 up to 3096 (590 bytes), paragraph sha256 96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368
    (b) The desktop notices (NOTICES_FILE_PINS): only inside a published desktop installer (a top-level file named *.dmg, *.msi, *.exe,
        *.deb, *.AppImage or *.snap), never in evidence, release notes, checksum lists, manifests, SBOMs or image layers. Match: ALL of
        the member path ends in Licenses/THIRD_PARTY_NOTICES.txt (either separator), the whole member is one of the frozen notices files
        below (sha256 and size), and the 590 bytes at the listed offset hash to the paragraph sha256 above. The raw pass over a tar inside
        such an installer (a .deb's data.tar) blanks the same 590 bytes only where the whole file's window hashes to the file sha256
        (raw-layer-pass window rule, as PX-3).
      platform        file sha256                                                        size     paragraph offset
      windows-x64     85359f591b16ae2ae105bab53e8cd62f73c331163487ecd06f0838e5cc5a76f9  1210009  991510
      windows-arm64   e8966b87485ca614c2251eee0387918825ca98597bdc1663e6b68d1327faec54  1194175  975676
      macos-arm64     f1434e183527e4451936e4277ce1912fe54eed1ca0d6c479954e81fd69b90c35  1229292  1010743
      linux-amd64     97e0f993cdaf5bd0d3d74f019b665ab69d7ef1634655b73c279a0997b91ac434  1272970  1054421
      linux-arm64     3e687dde70551bf6922fcd0b2a792ff1f68fe97f52bbf29b2950144ad57d1243  1272970  1054421
      snap-amd64      4dad78171764d02594b25a2e102fe4d81de85b4e827b5beb2d16d16e1a580565  1272970  1054421
      snap-arm64      803a02504db2dd998cd10d7a6558b0b9c32550bbfa0553389171c82715e358b8  1272970  1054421
      (the two snap rows: the snap build of the same candidate; only the notices line naming its SBOM sha256 differs from the .deb files)
      desktop 0.1.11 (build commit 8cf9e4eb, context-runtime v0.7.4):
      macos-arm64     e2d067e7381b80f7cf7f34eb7a660b9516bf0e73a886f48c821be807883b41f0  1229536  1011128
      linux-amd64     925ec7649d1931fc960c883d9c434dcc2c1353340d7124d2c9333c5c0acec2b6  1273214  1054806
      linux-arm64     465b0097bdcddca1d81af60bbe5c2e8432ae84c784fae0898d6d148813eb2f89  1273214  1054806
      windows-x64     6cca0738fa9b10d161a7aa704b2ca32aa0dc39c1ac4a16fc091e7bcc0a5de30f  1210253  991895
      windows-arm64   2c628c7844e52c1f0328996c7a8840e75d736abb9db293466ed285b68c7ab62a  1194421  976063
      snap-amd64      b2bfc688d35cae034ab638559d9c7a2f8becd148739f7aa30cc7cd10049e0d8e  1273214  1054806
      snap-arm64      d00d5af3d87f34a91cd8ede5c0d83e3b2e377d275a1e3e71b498adaee399d059  1273214  1054806
      (the Windows rows: the prebuild installers that get signed; the snap rows: the snap build of the same candidate)
      desktop 0.1.12 (build commit 0c419c17, context-runtime v0.7.5):
      macos-arm64     2fe8b29d31d434078ed098f2e02e1910cf205c6101879ebd080e44878662ff55  1230938  1012530
      linux-amd64     b042fe5f462c9fdf8250fc35f56c607152562043ddc851cb935e02cd96154abd  1274616  1056208
      linux-arm64     91f81fbc55e4936e455d7f946faeac3215980ace41c60050b5d7b3a2b4db1c4e  1274616  1056208
      windows-x64     bb70c49bdd30c4456dcc8fd0dd87142ec51cc5094fa9282c801d39a506e9d4d9  1211655  993297
      windows-arm64   1cb048623a3e3cae89e3167d416300d48f712595a5a0b8d3392cf4d933f4be36  1195829  977471
      snap-amd64      5fa3d028ee891e6aa7e8f077ceab15fd635697ec30edcd638d56cc66cfe867b2  1274616  1056208
      snap-arm64      879e088eae89eec710c6bc2e0c2ae3761e67f067c9aa295325dc44cf68b1673a  1274616  1056208
      (the same sources as the 0.1.11 rows: the Windows prebuild installers that get signed, the snap build of the same candidate)
    (c) The dependency's LICENSE.md inside a desktop installer (INSTALLER_LICENCE_PINS): the same scope and matching as (b), with its own
        path ending. Match: ALL of the member path ends in context_runtime-0.7.4.dist-info/licenses/LICENSE.md (0.1.11) or
        context_runtime-0.7.5.dist-info/licenses/LICENSE.md (0.1.12) (either separator; a member of the bundled sidecar), the whole member is the file (a) pins (3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8,
        3168 bytes), and the 590 bytes at offset 2506 hash to the paragraph sha256 above.
    Never applies to: any other file name or directory, any notices file that differs by one byte (another build, another candidate), the
    paragraph in any other file (the dependency's LICENSE.md under any other path or of any other version, or a copy differing by one byte,
    included), the identity anywhere else in the same file, any secret rule, evidence or release assets (a loose LICENSE.md included), an
    image layer (an image only through (a)).
    Review: a context-runtime release other than v0.7.5 in the kernel pins or other than v0.7.1 (0.1.10), v0.7.4 (0.1.11) or v0.7.5 (0.1.12)
    in the desktop pins, any edit of its LICENSE.md, or a new desktop candidate (a rebuilt notices file no longer matches and is refused until reviewed);
    otherwise by PINS_REVIEW_BY.

  PX-6  The authorship paragraph of context-runtime v0.7.5's LICENSE.md, as a whole paragraph, in licence and notices files.
    Decision: owner decision W1-b, option A, 2026-12-30: "approve the exact context-runtime 0.7.5 paragraph as published", as a fourth
    hash pin restricted to that exact paragraph within licence files, with the review date kept at 1 March 2027, the existing licence and
    contributor terms preserved, and no installer byte changed. The approval does not authorize relicensing or broader privacy exceptions.
    Reason: every desktop installer bundles that paragraph verbatim in Licenses/THIRD_PARTY_NOTICES.txt (and the sidecar's copy of it), and
    PX-5 (b) names notices files by their whole-file sha256, so a rebuilt candidate's notices file is refused although the paragraph is the
    one approved before. The text is public: context-runtime's LICENSE.md at tag v0.7.5 (commit 0026402292241af9b44eabeb9f3b612b1c164aaa),
    the file PX-3 and PX-5 pin (3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8). The paragraph's words are not written here.
    Match (NOTICES_PASSAGE_SHA256, the LICENSE PASSAGE mechanism): a whole paragraph (it starts a file or follows a blank line, and ends at
    the next blank line) that begins with the public opening "All authoring commits in this repository" and whose bytes, line breaks
    normalized to LF, hash to 96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368 (590 bytes). Those bytes, and nothing
    else, are hidden from the identity.* rules; secret.* and every other rule read the unchanged bytes.
    Where: ONLY (1) a member of a published desktop installer (a top-level file named *.dmg, *.msi, *.exe, *.deb, *.AppImage or *.snap), at
    any depth, whose own file name is a licence/notices name (NOTICE_NAMES: LICENSE, LICENSE.md, LICENSE.txt, THIRD_PARTY_NOTICES.txt,
    THIRD_PARTY_NOTICES.md), or (2) a published file that is itself so named. Like the LICENSE PASSAGE allowance it holds only while this
    checkout's LICENSE.md carries a pinned wording.
    Never applies to: any other member of an installer (binaries, other text files, the raw pass over a container's own bytes, member names,
    tar headers), release notes, evidence, checksum lists, manifests, SBOMs or signatures, a licence file inside such an archive, any image
    or image layer (named with --image or not), a copy that differs by one byte or is part of a longer paragraph, the identity anywhere
    else in the same file, any secret rule. It changes nothing for the three LICENSE_PASSAGE_SHA256 wordings or for PX-1, PX-3 and PX-5.
    Review: by PINS_REVIEW_BY (from that day it no longer applies, the check fails closed, tests/test_privacy_pins.py fails until the owner
    re-reviews); earlier on any edit of context-runtime's LICENSE.md (a changed paragraph no longer matches by itself) or a proposal to
    widen it. Aligning contribution terms across repositories is a separate matter for a later release cycle.

  Proposed and NOT approved, so not implemented: PX-2 (.dockerignore line for CODEOWNERS), PX-4 (key-shaped values in redevops-qa Chromium), and
  the change of the generated release notes in native-packaging.

Standard library only; runs as `python3 -I`.
"""
from __future__ import annotations

import argparse
import base64
import bz2
import dataclasses
import datetime
import functools
import getpass
import hmac
import gzip
import hashlib
import importlib.util
import io
import json
import lzma
import marshal
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import urllib.parse
import warnings
import zipfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: published artifacts that carry third-party software: installers, and container image layers / OCI layouts
INSTALLER_SUFFIXES = (".dmg", ".msi", ".exe", ".deb", ".appimage", ".rpm", ".snap", ".msix", ".pkg", ".image.tar", ".layer")
#: the only member-name extensions shown when locations are opaque
_SHOWN_EXTENSIONS = {"txt", "md", "json", "log", "yaml", "yml", "toml", "sig", "pub", "sh", "py", "js", "so", "dll", "exe", "gz", "zip", "tar", "xz", "zst", "html", "xml", "plist", "pem", "key"}
_ANNOTATIONS = re.compile(r"^(.*?)((?: \[(?:raw|member name|link target|tar header|zip comment|utf-16le strings|utf-16le|bootloader|file name|refused link)\])*)$", re.S)
NOTICE_NAMES = ("license", "license.md", "license.txt", "third_party_notices.txt", "third_party_notices.md")
LICENSE_PASSAGE_SHA256 = (   # the one authorship paragraph, in the wordings the release lines carry
    "fc70f4a8cf2b91af7369853113d0f4e90ee8f2552c8e9b6e5d6eb248f7a5fdce",   # release/0.6.0, and main up to 2026-12-18
    "2779871e98be824aa27223fc1b12640560a2f4ed3a086de7ea14d503a5f4a350",   # main (earlier wording)
    "7942afaa4259eac32b89b948a7c7c4ace9a9090db00a8deff20abdac7fb32371",   # main from 2026-12-18: the holder is named "ReDevOps.io" (owner decision)
)

#: EXACT PINS (see "EXACT PINS" in the module text for the reason, scope and review of each). From this day no pin applies at all.
PINS_REVIEW_BY = "2027-03-01"
#: PX-6 (owner decision W1-b, 2026-12-30): the authorship paragraph as context-runtime v0.7.5's LICENSE.md publishes it, a fourth wording that
#: LICENSE_PASSAGE_SHA256 does not hold. Allowed only as that whole paragraph, only in licence/notices files (Scanner._notices_passage_ok),
#: only for the identity rules and only while the pins are current.
NOTICES_PASSAGE_SHA256 = ("96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368",)
NOTES_PIN_RULES = ("identity.denylist", "identity.running-account")
NOTES_LOCATION = "release-notes.md"                  # the one location the notes pins can ever act on (publish.py watch writes the page under this name)


@dataclasses.dataclass(frozen=True)
class NotesPin:
    """PX-1: one release-notes page, by tag, GitHub release id and the sha256 of the exact scanned page; `lines` are the only lines allowed."""
    tag: str
    release_id: int
    page_sha256: str
    lines: tuple


@dataclasses.dataclass(frozen=True)
class FilePin:
    """PX-3/PX-5: one file, by image (empty: a desktop notices file, PX-5 (b)), exact member path (PX-5 (b): the path ending), whole-file sha256,
    and the paragraph (offset, length, sha256) that is blanked."""
    image: str
    member: str
    file_sha256: str
    size: int
    offset: int
    length: int
    paragraph_sha256: str
    pin: str = "PX-3"                    # the id the report names (module text, "EXACT PINS")


NOTES_PINS = (
    NotesPin("v0.3.2", 391529784, "40cfaeda8232534e0397bef74a0ea0bd4d798f31aaa2213864db076dd9e3f09b", tuple(range(14, 28))),
    NotesPin("v0.3.28", 412198619, "1e793d3f898fa8eb433e1f8e54e0d5f0d2c575adf03faa563b250a8224701f60", tuple(range(4, 14))),
    NotesPin("v0.3.29", 412674970, "2baa7b55ce14064d60023cc437c57ac53718dc38c0c089e3b54b4e4f31563276", tuple(range(4, 9))),
    NotesPin("v0.3.30", 412783589, "c01d9fa6658a0198824f33d2f5980bb4e425b0f714d6c3aa688fa4cf155b4fc4", tuple(range(4, 8))),
    NotesPin("v0.3.40", 419944446, "ea9d933e0acb0dedf6735095a7865406ac10c0f72aeb43d39d48c88d2444cc00", tuple(range(4, 8))),
    NotesPin("v0.3.41", 419964641, "c0180d3ab4c23ca550d15ab3f3224f656f5be6bfeb0121dadba8a53dbe8257c8", tuple(range(4, 6))),
)
LICENCE_FILE_PINS = (
    FilePin("ghcr.io/redevops-io/edge-sentinel",
            "opt/venv/lib/python3.12/site-packages/context_runtime-0.4.1.dist-info/licenses/LICENSE.md",
            "3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8", 3168, 2506, 590,
            "96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368"),
    FilePin("ghcr.io/redevops-io/redevops-projects",
            "usr/local/lib/python3.12/site-packages/context_runtime-0.7.5.dist-info/licenses/LICENSE.md",
            "3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8", 3168, 2506, 590,
            "96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368", "PX-5"),
)
#: PX-5 (b): the desktop 0.1.10, 0.1.11 and 0.1.12 notices files, one per platform and one per snap architecture. `image` is empty (never an image); `member` is the only path ending allowed.
NOTICES_MEMBER = "Licenses/THIRD_PARTY_NOTICES.txt"
DESKTOP_INSTALLER_SUFFIXES = (".dmg", ".msi", ".exe", ".deb", ".appimage", ".snap")
_CR_071_PARAGRAPH = "96e690d3de93ee172eee3a062f7ec1e19f92be347801469ff6903dc859161368"      # also context-runtime v0.7.4 (same LICENSE.md)
NOTICES_FILE_PINS = (
    FilePin("", NOTICES_MEMBER, "85359f591b16ae2ae105bab53e8cd62f73c331163487ecd06f0838e5cc5a76f9", 1210009, 991510, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "e8966b87485ca614c2251eee0387918825ca98597bdc1663e6b68d1327faec54", 1194175, 975676, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "f1434e183527e4451936e4277ce1912fe54eed1ca0d6c479954e81fd69b90c35", 1229292, 1010743, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "97e0f993cdaf5bd0d3d74f019b665ab69d7ef1634655b73c279a0997b91ac434", 1272970, 1054421, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "3e687dde70551bf6922fcd0b2a792ff1f68fe97f52bbf29b2950144ad57d1243", 1272970, 1054421, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "4dad78171764d02594b25a2e102fe4d81de85b4e827b5beb2d16d16e1a580565", 1272970, 1054421, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "803a02504db2dd998cd10d7a6558b0b9c32550bbfa0553389171c82715e358b8", 1272970, 1054421, 590, _CR_071_PARAGRAPH, "PX-5"),
    # desktop 0.1.11, build commit 8cf9e4eb (context-runtime v0.7.4)
    FilePin("", NOTICES_MEMBER, "e2d067e7381b80f7cf7f34eb7a660b9516bf0e73a886f48c821be807883b41f0", 1229536, 1011128, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "925ec7649d1931fc960c883d9c434dcc2c1353340d7124d2c9333c5c0acec2b6", 1273214, 1054806, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "465b0097bdcddca1d81af60bbe5c2e8432ae84c784fae0898d6d148813eb2f89", 1273214, 1054806, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "6cca0738fa9b10d161a7aa704b2ca32aa0dc39c1ac4a16fc091e7bcc0a5de30f", 1210253, 991895, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "2c628c7844e52c1f0328996c7a8840e75d736abb9db293466ed285b68c7ab62a", 1194421, 976063, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "b2bfc688d35cae034ab638559d9c7a2f8becd148739f7aa30cc7cd10049e0d8e", 1273214, 1054806, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "d00d5af3d87f34a91cd8ede5c0d83e3b2e377d275a1e3e71b498adaee399d059", 1273214, 1054806, 590, _CR_071_PARAGRAPH, "PX-5"),
    # desktop 0.1.12, build commit 0c419c17 (context-runtime v0.7.5)
    FilePin("", NOTICES_MEMBER, "2fe8b29d31d434078ed098f2e02e1910cf205c6101879ebd080e44878662ff55", 1230938, 1012530, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "b042fe5f462c9fdf8250fc35f56c607152562043ddc851cb935e02cd96154abd", 1274616, 1056208, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "91f81fbc55e4936e455d7f946faeac3215980ace41c60050b5d7b3a2b4db1c4e", 1274616, 1056208, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "bb70c49bdd30c4456dcc8fd0dd87142ec51cc5094fa9282c801d39a506e9d4d9", 1211655, 993297, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "1cb048623a3e3cae89e3167d416300d48f712595a5a0b8d3392cf4d933f4be36", 1195829, 977471, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "5fa3d028ee891e6aa7e8f077ceab15fd635697ec30edcd638d56cc66cfe867b2", 1274616, 1056208, 590, _CR_071_PARAGRAPH, "PX-5"),
    FilePin("", NOTICES_MEMBER, "879e088eae89eec710c6bc2e0c2ae3761e67f067c9aa295325dc44cf68b1673a", 1274616, 1056208, 590, _CR_071_PARAGRAPH, "PX-5"),
)
#: PX-5 (c): context_runtime's own LICENSE.md inside a desktop installer (the 0.1.11 sidecar bundles v0.7.4's dist-info, 0.1.12 v0.7.5's). Same scope and
#: matching as (b); `member` is the only path ending allowed; the bytes are the file (a) pins.
INSTALLER_LICENCE_PINS = (
    FilePin("", "context_runtime-0.7.4.dist-info/licenses/LICENSE.md",
            "3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8", 3168, 2506, 590, _CR_071_PARAGRAPH, "PX-5"),
    # desktop 0.1.12 bundles context-runtime v0.7.5; its LICENSE.md is byte for byte the v0.7.4 file above
    FilePin("", "context_runtime-0.7.5.dist-info/licenses/LICENSE.md",
            "3c094c321c75672f73f9411d9227dd714495641fc45f81f1109d7d84c70013c8", 3168, 2506, 590, _CR_071_PARAGRAPH, "PX-5"),
)

ALLOWED_HOME_NAMES = {b"runner", b"runneradmin", b"runner~1", b"shared", b"public", b"default", b"linuxbrew", b"...", "…".encode()}
AUTOMATED_EMAILS = {b"noreply@anthropic.com", b"noreply@github.com", b"git@github.com"}
ALLOWED_EMAIL_DOMAIN = re.compile(rb"(?:^|\.)(?:users\.noreply\.github\.com|example\.(?:com|org|net)|example|invalid|test)$")
NOT_EMAIL_TLDS = {b"png", b"jpg", b"jpeg", b"gif", b"svg", b"webp", b"ico", b"icns", b"css", b"js", b"json", b"so", b"dylib", b"dll", b"pyd", b"py", b"md", b"txt", b"html"}
#: adduser.local: the file name of Debian's adduser hook example (usr/share/doc/adduser/examples/adduser.local), which every snap staging adduser
#: carries and its source inventory lists; a file name, not a machine.
ALLOWED_HOSTS = {b"host.docker.internal", b"gateway.docker.internal", b"metadata.google.internal", b"adduser.local"}
#: account names that identify nobody: CI and service accounts. They are not used as identity terms and are allowed as file owners.
GENERIC_ACCOUNTS = {"runner", "runneradmin", "root", "admin", "administrator", "user", "ubuntu", "ec2-user", "docker", "build", "builder", "buildd",
                    "ci", "app", "node", "vscode", "nobody", "nogroup", "daemon", "wheel", "staff", "users", "adm", "circleci", "jenkins", "github"}

MAX_DEPTH = 8
MAX_MEMBER = 1 << 31            # 2 GiB for one decompressed member
MAX_TOTAL = 40 << 30            # 40 GiB expanded in one run: beyond this something is wrong (or a decompression bomb)

_NAME = rb"[A-Za-z0-9\x80-\xff][A-Za-z0-9._~\x80-\xff-]*"
_SLUG_NAME = rb"[A-Za-z0-9\x80-\xff][A-Za-z0-9._~\x80-\xff]*"                             # a slug ends the name at the next "-"


def _home_ok(m: re.Match, data: bytes) -> bool:
    raw = m.group(1)
    name = raw.rstrip(b".").lower() or raw
    if name in ALLOWED_HOME_NAMES or raw in ALLOWED_HOME_NAMES:
        return True
    return data[m.start(1): m.start(1) + 14].lower().startswith((b"default user", b"all users"))


def _ip_ok(m: re.Match, data: bytes) -> bool:
    return any(int(o) > 255 for o in m.group(0).split(b"."))


def _email_ok(m: re.Match, data: bytes, public: frozenset = frozenset()) -> bool:
    address = m.group(0).lower()
    _, _, domain = address.rpartition(b"@")
    if address in AUTOMATED_EMAILS or address in public or ALLOWED_EMAIL_DOMAIN.search(domain):
        return True
    return domain.rsplit(b".", 1)[-1] in NOT_EMAIL_TLDS


def _host_ok(m: re.Match, data: bytes) -> bool:
    return m.group(0).lower() in ALLOWED_HOSTS


def _owner_ok(value: bytes) -> bool:
    v = value.decode("latin-1").lower()
    return v in GENERIC_ACCOUNTS or v.startswith(("<", "_")) or v.isdigit() or v == "trustedinstaller"


def _ls_ok(m: re.Match, data: bytes) -> bool:
    return _owner_ok(m.group(1)) and _owner_ok(m.group(2))


#: rule id -> (pattern, "is this match allowed?")
GENERIC_RULES: dict[str, tuple[re.Pattern, object]] = {
    "home-path.macos": (re.compile(rb"/Users/+(" + _NAME + rb")"), _home_ok),
    "home-path.linux": (re.compile(rb"(?<![A-Za-z0-9_.-])/home/+(" + _NAME + rb")"), _home_ok),
    "home-path.windows": (re.compile(rb"(?:[A-Za-z]:(?:\\{1,4}|/{1,2})|(?<![A-Za-z0-9:\\])\\{1,4})[Uu][Ss][Ee][Rr][Ss](?:\\{1,4}|/{1,2})(" + _NAME + rb")"), _home_ok),
    "home-path.slug": (re.compile(rb"(?<=[/\\])-(?:Users|home)-(" + _SLUG_NAME + rb")"), _home_ok),
    "home-path.url-encoded": (re.compile(rb"%2[Ff](?:Users|home)%2[Ff](" + _NAME + rb")"), _home_ok),
    "identity.ls-owner": (re.compile(rb"(?m)^[ \t|>]*[-dlbcps][-rwxsStTl]{9}[@+.]?[ \t]+\d+[ \t]+([^\s]+)[ \t]+([^\s]+)[ \t]"), _ls_ok),
    "net.private-ip": (re.compile(
        rb"(?<![\w.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2}|"
        rb"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2})(?!\w|\.\d)"), _ip_ok),
    "net.private-ipv6": (re.compile(
        rb"(?i)(?<![\w:])(?:f[cd][0-9a-f]{2}|fe80)(?=:)(?:(?::[0-9a-f]{1,4}){0,6}::(?:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,6})?|(?::[0-9a-f]{1,4}){7})(?![\w:])"), None),
    "net.internal-host": (re.compile(
        rb"(?i)(?<![\w.%+@-])(?:[a-z0-9][a-z0-9-]{0,62}\.)+(?:local|lan|internal|intranet|corp|home\.arpa|ts\.net)(?![\w-]|\.\w|\()"), _host_ok),
    "pii.device-name": (re.compile(rb"\b[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*?-(?:MacBook(?:-Pro|-Air)?|MacBookPro|MacBookAir|Mac-mini|Mac-Studio|iMac|Mac-Pro)\b"), None),
    "pii.device-serial": (re.compile(
        rb"(?i)(?:serial number(?: \(system\))?|hardware uuid|IOPlatformSerialNumber|IOPlatformUUID|provisioning udid)[\"']?[ \t]*[:=][ \t]*[\"']?(?=[A-Z-]*\d)[A-Z0-9-]{8,}"), None),
    "pii.keychain-profile": (re.compile(rb"--keychain-profile(?:[ \t]+|=)[\"']?(?![<$\"'\-])[^\s\"']+"), None),
    "pii.email": (re.compile(rb"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}(?![A-Za-z0-9-])"), _email_ok),
}
#: location strings are redacted with these before they are printed
_LOCATION_RULES = ("home-path.", "pii.email", "pii.device-name", "net.internal-host", "net.private-ip")

SECRET_RULES: dict[str, re.Pattern] = {
    "secret.github-token": re.compile(rb"(?<![A-Za-z0-9_])(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    "secret.aws-access-key": re.compile(rb"(?<![A-Z0-9])(?:AKIA|ASIA)(?![0-9A-Z]{9}EXAMPLE)[0-9A-Z]{16}(?![A-Z0-9])"),
    "secret.aws-secret-key": re.compile(rb"(?i)aws_secret_access_key[\"']?[ \t]*[:=][ \t]*[\"']?(?![A-Za-z0-9/+]*EXAMPLEKEY)[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+])"),
    "secret.cloudflare-token": re.compile(
        rb"(?<![A-Za-z0-9_])(?:cfut|cfat|cfk)_[A-Za-z0-9]{40,}|(?i:(?:cloudflare|cf)_(?:api_)?(?:token|key))[\"']?[ \t]*[:=][ \t]*[\"']?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{37,}|"
        rb"(?i:x-auth-key)[ \t]*:[ \t]*[0-9a-f]{37}"),
    "secret.api-key": re.compile(
        rb"(?<![A-Za-z0-9_-])(?:sk-(?:ant-|proj-)?(?=[A-Za-z_-]*\d)[A-Za-z0-9_-]{40,}|xox[baprs]-\d{8,}-[0-9A-Za-z-]{16,}|AIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])|"
        rb"(?:sk|rk)_live_[0-9A-Za-z]{20,}|npm_[A-Za-z0-9]{36}(?![A-Za-z0-9])|pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_-]{50,})|AccountKey=[A-Za-z0-9+/]{60,}={0,2}"),
}
#: shapes that third-party documentation inside installers is full of; they apply to evidence only
EVIDENCE_SECRET_RULES: dict[str, re.Pattern] = {
    "secret.jwt": re.compile(rb"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "secret.bearer-token": re.compile(rb"(?i)\bbearer[ \t]+(?=[A-Za-z._~+/-]*\d)[A-Za-z0-9._~+/-]{20,}={0,2}"),
    "secret.basic-auth": re.compile(rb"(?i)\bauthorization[\"']?[ \t]*:[ \t]*[\"']?basic[ \t]+[A-Za-z0-9+/]{16,}={0,2}"),
    "secret.password-in-url": re.compile(rb"(?i)\b[a-z][a-z0-9+.-]{1,20}://[^/\s:@\"'<>$%{}*]{1,64}:(?!\*+@)[^/\s:@\"'<>${}*]{3,128}@(?=[A-Za-z0-9\[])"),
}
_KEY_HEADER = rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
KEY_HEADER = re.compile(_KEY_HEADER)                                                     # evidence: the header alone is a finding
KEY_WITH_BODY = re.compile(_KEY_HEADER + rb"(?:\r?\n|\\r|\\n)+(?:[A-Za-z0-9-]+: [^\n]*\r?\n)*(?:\r?\n)*[A-Za-z0-9+/=]{40,}")   # installers, text members
_PYI_MAGIC = b"MEI\x0c\x0b\n\x0b\x0e"

#: literals every match of a rule contains, written in lower case. A rule is only run around the places where one of them occurs (a fast
#: byte search), because installers expand to gigabytes. Every rule has an entry (tests/test_privacy_scan.py); identity rules use their term.
ANCHORS: dict[str, tuple[bytes, ...]] = {
    "home-path.macos": (b"/users/",), "home-path.linux": (b"/home/",), "home-path.windows": (b"users",), "home-path.slug": (b"-users-", b"-home-"),
    "home-path.url-encoded": (b"%2fusers", b"%2fhome"), "identity.ls-owner": (b"r-", b"rw", b"--"),
    "net.private-ip": (b"10.", b"192.168.", b"172.", b"169.254.", b"100."), "net.private-ipv6": (b"fe80", b"fc", b"fd"),
    "net.internal-host": (b".local", b".lan", b".internal", b".intranet", b".corp", b".home.arpa", b".ts.net"),
    "pii.device-name": (b"-mac", b"-imac"), "pii.device-serial": (b"serial", b"uuid", b"udid"), "pii.keychain-profile": (b"--keychain-profile",),
    "pii.email": (b"@",),
    "secret.github-token": (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_"), "secret.aws-access-key": (b"akia", b"asia"),
    "secret.aws-secret-key": (b"aws_secret_access_key",), "secret.cloudflare-token": (b"cfut_", b"cfat_", b"cfk_", b"cloudflare_", b"cf_", b"x-auth-key"),
    "secret.api-key": (b"sk-", b"xox", b"aiza", b"_live_", b"npm_", b"pypi-ag", b"accountkey="), "secret.private-key": (b"private key",),
    "secret.jwt": (b"eyj",), "secret.bearer-token": (b"bearer",), "secret.basic-auth": (b"basic",), "secret.password-in-url": (b"://",),
}
_BEFORE, _AFTER, _STEP = 512, 16384, 8192       # a match starting near a skipped anchor still has at least _AFTER - _STEP bytes of window


def anchor_spans(lower: bytes, anchors: tuple[bytes, ...]) -> list[tuple[int, int]]:
    """The merged windows around every occurrence of any anchor."""
    found = []
    for a in anchors:
        i = lower.find(a)
        while i >= 0:
            found.append((max(0, i - _BEFORE), i + _AFTER))
            i = lower.find(a, i + _STEP)
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(found):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


class ConfigError(Exception):
    pass


def term_rule(term: str) -> re.Pattern:
    words = [re.escape(w.encode("utf-8")) for w in term.split()]                       # "Ann Example" also finds ann.example, AnnExample
    return re.compile(rb"(?<![A-Za-z0-9])(?:" + rb"[\s._+-]{0,3}".join(words) + rb")(?![A-Za-z0-9])", re.I)


def normalized(text: str) -> str:
    """Letters and digits only, lower case, without accents or URL encoding: how a name is recognised however a file spells it."""
    t = unicodedata.normalize("NFKD", urllib.parse.unquote(text))
    return "".join(c for c in t.casefold() if c.isalnum())


def denylist_from_environment(env: dict) -> list[str]:
    raw = env.get("PRIVACY_DENYLIST") or ""
    if not raw.strip():
        return []
    if raw.strip().startswith("b64:"):
        try:
            return base64.b64decode(raw.strip()[4:], validate=True).decode("utf-8").splitlines()
        except (ValueError, UnicodeDecodeError):
            raise ConfigError("PRIVACY_DENYLIST is not valid base64 text (the value is not shown)") from None
    if env.get("GITHUB_ACTIONS") == "true":
        raise ConfigError("under GitHub Actions PRIVACY_DENYLIST must be the single-line b64: form (privacy_scan.py encode-denylist): "
                          "a multi-line secret is not masked reliably. Nothing of the value is shown")
    return raw.splitlines()


def identity_rules(extra_files: list[str], env: dict, account: str | None, home: str | None) -> list[tuple[str, re.Pattern, str]]:
    """The run-time identity terms, as (rule id, pattern, term). Values stay in memory; they are never printed or written."""
    terms: list[str] = []
    files = list(extra_files)
    if env.get("PRIVACY_DENYLIST_FILE"):
        files.append(env["PRIVACY_DENYLIST_FILE"])
    for f in files:
        try:
            terms += Path(f).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as e:
            raise ConfigError(f"a denylist file was named and cannot be read ({type(e).__name__})") from None
    terms += denylist_from_environment(env)
    rules: list[tuple[str, re.Pattern, str]] = []
    for t in (x.strip() for x in terms):
        if not t or t.startswith("#"):
            continue
        if len(t) < 3:
            raise ConfigError("a denylist term shorter than 3 characters would match almost anything; remove it")
        rules.append(("identity.denylist", term_rule(t), t))
    if account and len(account) >= 3 and account.lower() not in GENERIC_ACCOUNTS:
        rules.append(("identity.running-account", term_rule(account), account))
    if home and len(home) > 5:
        leaf = re.split(r"[\\/]", home.rstrip("\\/"))[-1].lower()
        if leaf not in GENERIC_ACCOUNTS:
            h = home.rstrip("\\/")
            rules.append(("identity.home-directory", re.compile(re.escape(h.encode()) + rb"(?![A-Za-z0-9])", re.I), h))
    return rules


def public_emails(env: dict) -> frozenset:
    out = set()
    for a in re.split(r"[\s,]+", env.get("PRIVACY_PUBLIC_EMAILS") or ""):
        if not a:
            continue
        if not re.fullmatch(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}", a):
            raise ConfigError("PRIVACY_PUBLIC_EMAILS takes whole addresses only (no domains, no patterns)")
        out.add(a.lower().encode())
    return frozenset(out)


def license_passage(license_file: Path) -> bytes | None:
    """The one paragraph of LICENSE.md that is allowed in installers and notices, found by its pinned digest (never by a name)."""
    try:
        text = license_file.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    for para in re.split(rb"\n[ \t]*\n", text):
        p = para.strip(b"\n")
        if hashlib.sha256(p).hexdigest() in LICENSE_PASSAGE_SHA256:
            return p
    return None


_PASSAGE_OPENING = b"All authoring commits in this repository"             # the paragraph's first words; they name nobody


def without_licence_passage(data: bytes, digests: tuple | None = None) -> bytes:
    """`data` with every copy of the pinned authorship paragraph blanked (line count kept). A copy counts only as a whole paragraph whose
    sha256 is pinned, in either wording: an installer built from one line is scanned from a checkout of the other. `digests`: the wordings
    to blank, LICENSE_PASSAGE_SHA256 when not given (PX-6 passes NOTICES_PASSAGE_SHA256, only where its scope allows)."""
    return licence_passage_blanked(data, LICENSE_PASSAGE_SHA256 if digests is None else digests)[0]


def licence_passage_blanked(data: bytes, digests: tuple) -> tuple[bytes, int]:
    """without_licence_passage for the given digests, and how many copies it blanked (`data` itself, unchanged, when none)."""
    if not digests or _PASSAGE_OPENING not in data:
        return data, 0
    text = data.replace(b"\r\n", b"\n")
    spans, i = [], text.find(_PASSAGE_OPENING)
    while i >= 0:
        if i == 0 or text[i - 2:i] == b"\n\n":
            end = text.find(b"\n\n", i, i + 4096)
            paragraph = text[i:end if end >= 0 else min(len(text), i + 4096)].rstrip(b"\n")
            if hashlib.sha256(paragraph).hexdigest() in digests:
                spans.append((i, i + len(paragraph)))
        i = text.find(_PASSAGE_OPENING, i + 1)
    if not spans:
        return data, 0
    out, last = [], 0
    for lo, hi in spans:
        out += [text[last:lo], b"\n" * text.count(b"\n", lo, hi)]
        last = hi
    return b"".join(out) + text[last:], len(spans)


def blanked(data: bytes, spans) -> bytes:
    """`data` with every (start, end) span replaced by line breaks (the line count of the rest is kept)."""
    out, last = [], 0
    for lo, hi in sorted(spans):
        out += [data[last:lo], b"\n" * data.count(b"\n", lo, hi)]
        last = hi
    return b"".join(out) + data[last:]


def pin_spans(data: bytes, pin: FilePin, whole_file: bool) -> list[tuple[int, int]]:
    """PX-3: where the pinned paragraph is in `data`, found WITHOUT knowing its words (only its public opening and the hashes are known).

    whole_file=True  `data` is the member itself: it must be exactly the pinned file (size and sha256).
    whole_file=False `data` is a layer's decompressed tar: the paragraph counts only where the pinned file's whole span, found by the
                     paragraph's offset in the file, hashes to the file sha256, and the paragraph's own bytes hash to its sha256.
    """
    if whole_file and (len(data) != pin.size or hashlib.sha256(data).hexdigest() != pin.file_sha256):
        return []
    spans, i = [], data.find(_PASSAGE_OPENING)
    while i >= 0:
        start = i - pin.offset
        if (start >= 0 and (start == 0 or not whole_file) and start + pin.size <= len(data)
                and hashlib.sha256(data[start:start + pin.size]).hexdigest() == pin.file_sha256
                and hashlib.sha256(data[i:i + pin.length]).hexdigest() == pin.paragraph_sha256):
            spans.append((i, i + pin.length))
        i = data.find(_PASSAGE_OPENING, i + 1)
    return spans


#: rules whose matches are run-time terms: their locations are fingerprints (module text, "NOTHING PRIVATE REACHES A LOG")
TERM_RULES = ("identity.denylist", "identity.running-account", "identity.home-directory")
_TERM_KIND = {"identity.denylist": "denylist", "identity.running-account": "account", "identity.home-directory": "home"}
_LOCATION_KEY_SALT = b"redevops.privacy-scan/1 term-location key"
_LOCATION_KEY_ROUNDS = 200_000
WITHHELD = "[member path withheld]"
#: with the private denylist loaded, what a printed location says in place of the member path and line (module text, "NOTHING PRIVATE REACHES A LOG")
MEMBER_NOT_NAMED = WITHHELD


def asset_labels(assets: list[dict]) -> dict[str, str]:
    """{asset name: label} for the assets of one release, as the GitHub API lists them ({"name", "id", "digest"}). A label depends only on the
    asset's bytes (sha256:<16 hex> of its GitHub digest) or, without a digest, on its public numeric id: never on its name and never on the
    private list, so printing it says nothing about either. Equal bytes under two names get #2, #3 in the order of their ids."""
    out, seen = {}, {}
    for a in sorted(assets, key=lambda a: (int(a.get("id") or 0), str(a.get("name")))):
        digest = str(a.get("digest") or "")
        if digest.startswith("sha256:") and len(digest) == 71:
            base = "sha256:" + digest[7:23]
        else:
            base = f"asset-id:{int(a.get('id') or 0)}"
        seen[base] = seen.get(base, 0) + 1
        out[str(a.get("name"))] = base if seen[base] == 1 else f"{base}#{seen[base]}"
    return out


@functools.lru_cache(maxsize=64)
def _location_key(terms: tuple) -> bytes:
    """The key of one rule's location fingerprints: PBKDF2 over that rule's terms (case and spacing normalised, sorted), so the same list gives the
    same key wherever it is loaded (the owner's file, the b64 secret of CI) and a guess at one term cannot be checked cheaply."""
    return hashlib.pbkdf2_hmac("sha256", "\n".join(terms).encode("utf-8"), _LOCATION_KEY_SALT, _LOCATION_KEY_ROUNDS)


def split_location(where: str) -> tuple[str, str]:
    """(published file, location inside it) of a raw location "file!member!member [annotation]" or "file [raw]": the inner part is the member
    path with its annotations, or the file's own annotation for a pass over the whole file."""
    top, sep, inner = where.partition("!")
    base, annotation = _ANNOTATIONS.match(top).groups()
    return base, (inner if sep else annotation.lstrip())


def _file_label(path: Path, number: int) -> str:
    """sha256:<16 hex> of a regular file's bytes, or file-<number> if it cannot be read: never its name."""
    try:
        if path.is_file() and not path.is_symlink():
            h = hashlib.sha256()
            with path.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return "sha256:" + h.hexdigest()[:16]
    except (OSError, MemoryError):
        pass
    return f"file-{number}"


class Scanner:
    def __init__(self, identities: list[tuple[str, re.Pattern, str]], passage: bytes | None = None, require_open: bool = False,
                 public: frozenset = frozenset(), *, notes_pins=None, file_pins=None, notices_pins=None, today: datetime.date | None = None,
                 image: str | None = None):
        self.identities = identities
        self.passage = passage
        self.require_open = require_open
        self.public = public
        #: exact pins (module text, "EXACT PINS"). Tests inject synthetic ones; callers name the image the layers belong to (None: no file pin applies).
        self.notes_pins = NOTES_PINS if notes_pins is None else tuple(notes_pins)
        self.file_pins = LICENCE_FILE_PINS if file_pins is None else tuple(file_pins)
        self.notices_pins = NOTICES_FILE_PINS + INSTALLER_LICENCE_PINS if notices_pins is None else tuple(notices_pins)
        self.today = today or datetime.datetime.now(datetime.timezone.utc).date()
        self.image = image
        self.pins_applied: dict[str, int] = {}
        self.findings: dict[tuple[str, str, int], int] = {}
        #: with private terms loaded, no member name is ever printed
        self.private = any(rule == "identity.denylist" for rule, _, _ in identities)
        self.fragments: set[str] = set()
        for _, _, term in identities:
            leaf = re.split(r"[\\/]", term.rstrip("\\/"))[-1] if ("/" in term or "\\" in term) else term
            self.fragments.update(f for f in [normalized(leaf), *(normalized(w) for w in re.split(r"[\s._+@-]+", leaf))] if len(f) >= 4 or f == normalized(leaf))
        self.fragments.discard("")
        #: term-rule findings by (rule, fingerprint): what an acceptance record compares (scripts/release/privacy_acceptance.py)
        self.term_fingerprints: dict[tuple[str, str], int] = {}
        #: the same findings with their raw locations (rule, location, line, fingerprint): in memory only, never printed or written by the scan;
        #: the exact pins (PX-1) act on them, and publish.py denylist-report shows them to the owner locally
        self.term_locations: dict[tuple[str, str, int, str], int] = {}
        #: with the denylist loaded, the label each published file is printed as (asset_labels, or sha256 of the bytes scan_file read)
        self.asset_ids: dict[str, str] = {}
        self.not_opened: list[str] = []
        self.files = 0
        self.members = 0
        self.expanded = 0

    def _allowed(self, allowed, m: re.Match, data: bytes) -> bool:
        if allowed is None:
            return False
        return allowed(m, data, self.public) if allowed is _email_ok else allowed(m, data)

    # ------------------------------------------------------------------------------------------------------------ reporting
    def _names_someone(self, text: str) -> bool:
        n = normalized(text.encode("utf-8", "replace").decode("utf-8", "replace"))
        return any(f in n for f in self.fragments)

    def _hide(self, text: str) -> str:
        """Take the identifying parts out of a location "published-file!member!member [annotation]": the real member path is kept, except that
        starting at the first part that names someone, the path is withheld; a published file that names someone is file-N."""
        out = []
        for index, part in enumerate(text.split("!")):
            base, annotation = _ANNOTATIONS.match(part).groups()
            if self._names_someone(base):
                if not index:
                    out.append(f"file-{self.files}" + annotation)
                    continue
                kept = []
                for component in re.split(r"([\\/])", base):
                    if self._names_someone(component):
                        break
                    kept.append(component)
                out.append("".join(kept) + WITHHELD)
                break
            out.append(base + annotation)
        return "!".join(out)

    def safe(self, text: str) -> str:
        """A location with every identity and home path taken out, so a report can be printed in a public log."""
        return self._clean(self._hide(text).encode("utf-8", "surrogateescape"))

    def _clean(self, b: bytes) -> str:
        for _, r, _t in self.identities:
            b = r.sub(b"[redacted]", b)
        for rule, (r, allowed) in GENERIC_RULES.items():
            if rule.startswith(_LOCATION_RULES):
                data = b
                b = r.sub(lambda m: m.group(0) if self._allowed(allowed, m, data) else b"[redacted]", data)
        for r in list(SECRET_RULES.values()) + list(EVIDENCE_SECRET_RULES.values()):
            b = r.sub(b"[redacted]", b)
        return "".join(c if c.isprintable() else "?" for c in b.decode("utf-8", "replace"))[:300]

    def location_fingerprint(self, rule: str, inner: str, line: int) -> str:
        """The keyed fingerprint of a term-rule finding's location inside its published file (module text, "NOTHING PRIVATE REACHES A LOG")."""
        terms = tuple(sorted({" ".join(t.split()).casefold() for r, _, t in self.identities if r == rule}))
        message = f"{rule}\n{inner}\n{line}".encode("utf-8", "surrogateescape")
        return hmac.new(_location_key(terms), message, hashlib.sha256).hexdigest()[:32]

    def add(self, rule: str, where: str, line: int = 0, count: int = 1) -> None:
        if rule in TERM_RULES:                 # never the member or the line: they point at the term in a public file
            published, inner = split_location(where)
            fp = self.location_fingerprint(rule, inner, line)
            self.term_fingerprints[(rule, fp)] = self.term_fingerprints.get((rule, fp), 0) + count
            raw = (rule, where, line, fp)
            self.term_locations[raw] = self.term_locations.get(raw, 0) + count
            key = self._term_key(rule, published, fp)
        else:
            key = (rule, self.public_location(where), 0 if self.private else line)
        self.findings[key] = self.findings.get(key, 0) + count

    def public_location(self, where: str) -> str:
        """A location as it may be printed. With the private denylist loaded no member path and no line is printed at all, for every rule:
        withholding only the paths that hold a listed term would show anyone who compares the public log with a run of their own which path
        holds one, and printing them would print the term. The published file is printed as its label (asset_label), never by its name."""
        if not self.private:
            return self.safe(where)
        published, inner = split_location(where)
        if "!" in where:
            return f"{self.asset_label(published)}!{MEMBER_NOT_NAMED}"
        return f"{self.asset_label(published)} {inner}".rstrip()          # a pass over the published file itself: its annotation, if any

    def register_assets(self, labels: dict[str, str]) -> None:
        """The labels of the files about to be scanned (publish.py: asset_labels of the release, and its own fixed names)."""
        self.asset_ids.update(labels)

    def asset_label(self, name: str) -> str:
        """How a published file is printed. Without the denylist: its name, cleaned by safe(). With it: its registered label, which depends only
        on its bytes or public id. A name nobody registered is not a scanned file (a path this module or publish.py made up): public_text()."""
        if not self.private:
            return self.safe(name)
        return self.asset_ids.get(name) or self.public_text(name)

    def public_text(self, text: str) -> str:
        """Free text (a refusal, a problem) as it may be printed. With the denylist loaded every registered file name in it becomes its label
        first, so no file is named; whatever else is left is cleaned of every identity, home path and secret."""
        if not self.private:
            return self.safe(text)
        for name in sorted(self.asset_ids, key=len, reverse=True):
            if name:
                text = text.replace(name, self.asset_ids[name])
        return self._clean(text.encode("utf-8", "surrogateescape"))

    def _term_key(self, rule: str, published: str, fp: str) -> tuple[str, str, int]:
        return (rule, f"{self.asset_label(published)}!<{_TERM_KIND[rule]} location {fp}>", 0)

    def _drop_term(self, raw: tuple) -> int:
        """Remove one term-rule finding (by its raw location) everywhere it is counted; returns its count."""
        rule, where, _line, fp = raw
        n = self.term_locations.pop(raw)
        key = self._term_key(rule, split_location(where)[0], fp)
        for table, k in ((self.findings, key), (self.term_fingerprints, (rule, fp))):
            table[k] -= n
            if table[k] <= 0:
                del table[k]
        return n

    def fresh(self) -> "Scanner":
        """A scanner with the same identities, allowances and pins and no findings (publish.py scans each release asset on its own)."""
        s = Scanner(self.identities, self.passage, self.require_open, self.public, notes_pins=self.notes_pins, file_pins=self.file_pins,
                    notices_pins=self.notices_pins, today=self.today, image=self.image)
        s.files = self.files
        s.asset_ids = dict(self.asset_ids)
        return s

    def merge(self, other: "Scanner") -> None:
        """Take over the findings of a scanner made by fresh() after it scanned (its file count already includes ours)."""
        for name in ("findings", "pins_applied", "term_fingerprints", "term_locations"):
            mine = getattr(self, name)
            for k, v in getattr(other, name).items():
                mine[k] = mine.get(k, 0) + v
        self.not_opened += other.not_opened
        self.asset_ids.update(other.asset_ids)
        self.files = max(self.files, other.files)
        self.members += other.members
        self.expanded += other.expanded

    def rule_counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for (rule, _, _), n in self.findings.items():
            out[rule] = out.get(rule, 0) + n
        return dict(sorted(out.items()))

    def denylist_locations(self) -> dict[str, int]:
        """{fingerprint: count} of the identity.denylist findings."""
        return dict(sorted((fp, n) for (rule, fp), n in self.term_fingerprints.items() if rule == "identity.denylist"))

    def unscannable(self, where: str, why: str) -> None:
        self.add("unscannable." + why, where)

    # ------------------------------------------------------------------------------------------------------------ rules
    def _matches(self, rule: str, pattern: re.Pattern, allowed, data: bytes, lower: bytes, anchors: tuple, where: str, lines: bool) -> None:
        pos, line = 0, 1
        for lo, hi in anchor_spans(lower, anchors):
            for m in pattern.finditer(data, lo, min(hi, len(data))):
                if self._allowed(allowed, m, data):
                    continue
                if lines:
                    line += data.count(b"\n", pos, m.start())
                    pos = m.start()
                self.add(rule, where, line if lines else 0)

    # ------------------------------------------------------------------------------------------------------------ exact pins
    def pins_current(self) -> bool:
        """False from PINS_REVIEW_BY on: then no pin applies and everything the pins covered is a finding again."""
        return self.today < datetime.date.fromisoformat(PINS_REVIEW_BY)

    def allow_pinned_notes(self, tag: str, release_id, page: bytes) -> int:
        """PX-1. After a release's notes page was scanned as NOTES_LOCATION: drop the identity findings the exact pin for this tag, release id and
        page allows, and nothing else. Returns how many findings were dropped (0: no pin matched, so everything stays a finding)."""
        if not self.pins_current():
            return 0
        digest = hashlib.sha256(page).hexdigest()
        removed = 0
        for pin in self.notes_pins:
            if pin.tag != tag or pin.release_id != release_id or pin.page_sha256 != digest:
                continue
            for raw in list(self.term_locations):
                rule, where, line, _fp = raw
                if rule in NOTES_PIN_RULES and where == NOTES_LOCATION and line in pin.lines:
                    removed += self._drop_term(raw)
        if removed:
            self.pins_applied["PX-1"] = self.pins_applied.get("PX-1", 0) + removed
        return removed

    def _file_pin_spans(self, data: bytes, where: str, raw: bool, profile: str = "evidence") -> list[tuple[int, int]]:
        """PX-3/PX-5: the spans of a pinned paragraph in this member (raw=False) or in this tar's bytes (raw=True); [] when no pin matches.
        Image layers: `where` is "<layer>.layer!decompressed" for the tar and "<layer>.layer!decompressed!<member path>" for a member of it.
        Desktop installers (PX-5 (b), (c)): `where` starts with the published installer's name; the member path must end in the pin's member."""
        if not self.pins_current():
            return []
        parts = where.split("!")
        spans: list[tuple[int, int]] = []
        if self.image:                                       # a named image: only its LICENCE_FILE_PINS, never a desktop notices pin
            if self.file_pins and parts[0].endswith(".layer") and parts[1:2] == ["decompressed"] and len(parts) == (2 if raw else 3):
                for pin in self.file_pins:
                    if pin.image == self.image and (raw or parts[2] == pin.member):
                        found = pin_spans(data, pin, whole_file=not raw)
                        if found:
                            self.pins_applied[pin.pin] = self.pins_applied.get(pin.pin, 0) + len(found)
                        spans += found
        elif profile == "installer" and self.notices_pins and len(parts) >= 2 and parts[0].lower().endswith(DESKTOP_INSTALLER_SUFFIXES):
            path = parts[-1].replace("\\", "/")
            for pin in self.notices_pins:
                if not (raw or path.endswith("/" + pin.member) or path == pin.member):
                    continue
                found = pin_spans(data, pin, whole_file=not raw)
                if found:
                    self.pins_applied[pin.pin] = self.pins_applied.get(pin.pin, 0) + len(found)
                spans += found
        return spans

    def _notices_passage_ok(self, where: str, profile: str) -> bool:
        """PX-6: True only for the content of a licence/notices file, either a member (at any depth) of a published desktop installer or a
        published file that is itself so named; never an image (layer), evidence or anything inside it, another member, or an annotated pass
        (the raw bytes of a container, a member name, a tar header, UTF-16 strings of a binary); and never from PINS_REVIEW_BY on."""
        if self.image or not NOTICES_PASSAGE_SHA256 or not self.pins_current():
            return False
        parts = where.split("!")
        if _ANNOTATIONS.match(parts[-1]).group(2):
            return False
        if re.split(r"[\\/]", parts[-1])[-1].lower() not in NOTICE_NAMES:
            return False
        if len(parts) == 1:                                  # the published file itself
            return True
        return profile == "installer" and parts[0].lower().endswith(DESKTOP_INSTALLER_SUFFIXES)

    def apply(self, data: bytes, where: str, profile: str, licence_ok: bool, text: bool, only_identity: bool = False, blank=()) -> None:
        lower = data.lower()
        ident, ident_lower = data, lower
        if blank:                                            # an exact pin (PX-3, PX-5): identity rules do not see these bytes; secret rules still do
            ident = blanked(data, blank)
            ident_lower = ident.lower()
        if licence_ok and self.passage:                      # the allowance exists only while LICENSE.md carries a pinned wording
            stripped = without_licence_passage(ident)
            if stripped is not ident:
                ident, ident_lower = stripped, stripped.lower()
        if self.passage and self._notices_passage_ok(where, profile):     # PX-6: licence/notices files only, identity rules only
            stripped, n = licence_passage_blanked(ident, NOTICES_PASSAGE_SHA256)
            if n:
                self.pins_applied["PX-6"] = self.pins_applied.get("PX-6", 0) + n
                ident, ident_lower = stripped, stripped.lower()
        for rule, r, term in self.identities:
            self._matches(rule, r, None, ident, ident_lower, (term.split()[0].encode("utf-8").lower(),), where, text)
        if only_identity:
            return

        def check(rule, pattern, allowed=None):
            self._matches(rule, pattern, allowed, data, lower, ANCHORS[rule], where, text)

        for rule, r in SECRET_RULES.items():
            check(rule, r)
        if profile == "installer":
            if text:
                check("secret.private-key", KEY_WITH_BODY)
            return
        check("secret.private-key", KEY_HEADER)
        for rule, r in EVIDENCE_SECRET_RULES.items():
            check(rule, r)
        for rule, (r, allowed) in GENERIC_RULES.items():
            check(rule, r, allowed)

    def apply_all_encodings(self, data: bytes, where: str, profile: str, licence_ok: bool, blank=()) -> bool:
        """Apply the rules to the bytes and to the UTF-16 text in them. Returns True when the data is text. `blank` (spans of `data`, an exact pin)
        applies to the bytes as they are, never to the UTF-16 views."""
        if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
            try:
                decoded = data.decode("utf-16").encode("utf-8")
            except UnicodeError:
                decoded = None
            if decoded is not None and b"\x00" not in decoded:
                self.apply(decoded, where, profile, licence_ok, text=True)
                return True
        text = b"\x00" not in data
        self.apply(data, where, profile, licence_ok, text=text, blank=blank)
        if not text:
            # UTF-16LE strings inside binaries (Windows paths in particular): every run of ASCII characters stored two bytes wide
            runs = [m.group(0)[::2] for m in re.finditer(rb"(?:[\t\r\n\x20-\x7e]\x00){6,}", data)]
            if runs:
                self.apply(b"\n".join(runs), where + " [utf-16le strings]", profile, licence_ok, text=False)
            for rule, _r, term in self.identities:                                      # non-ASCII identity terms
                if not term.isascii() and term.encode("utf-16-le") in data:
                    self.add(rule, where + " [utf-16le]")
        return text

    # ------------------------------------------------------------------------------------------------------------ walking
    def member(self, data: bytes, where: str, name: str, profile: str, depth: int) -> None:
        self.members += 1
        self.expanded += len(data)
        if self.expanded > MAX_TOTAL or len(data) > MAX_MEMBER:
            self.unscannable(where, "too-large")
            return
        leaf = re.split(r"[\\/!]", name)[-1].lower()
        licence_ok = profile == "installer" or leaf in NOTICE_NAMES
        if depth > MAX_DEPTH:
            self.unscannable(where, "nested-too-deep")
            return
        if profile == "installer" and depth == 0:                                        # the published installer file itself
            self.open_installer(data, where, leaf)
            return
        kind = sniff(data, leaf)
        if kind == "misnamed":
            # evidence: what claims to be an archive and cannot be opened is a failure. Inside installers it is a third-party plain file with
            # such a name (dpkg keeps "builtins.7.gz" as a text record): it is read as the ordinary file it is, with the installer rules.
            kind = None if profile == "installer" else "unsupported"
        if kind:
            # the container's own bytes: comments, headers and anything appended are seen by the identity rules
            self.apply(data, where + " [raw]", profile, licence_ok, text=False, only_identity=True,
                       blank=self._file_pin_spans(data, where, raw=True, profile=profile) if kind == "tar" else ())
            try:
                getattr(self, "open_" + kind)(data, where, profile, depth)
            except Exception as e:  # noqa: BLE001 - any failure to open is a finding or a NOT OPENED, never silence
                self.cannot_open(where, profile, f"corrupt-or-unsupported-{kind}-{type(e).__name__}")
            return
        if _PYI_MAGIC in data and self.open_pyinstaller(data, where, profile, depth):
            self.apply(data, where + " [raw]", profile, licence_ok, text=False, only_identity=True)
            return
        text = self.apply_all_encodings(data, where, profile, licence_ok, blank=self._file_pin_spans(data, where, raw=False, profile=profile))
        if not text and profile == "evidence":
            self.unscannable(where, "unknown-binary")

    def named(self, name: str, where: str, profile: str) -> None:
        self.apply(name.encode("utf-8", "surrogateescape"), where + " [member name]", profile, False, text=False)

    def cannot_open(self, where: str, profile: str, why: str) -> None:
        if profile == "evidence":
            self.unscannable(where, why.lower())
            return
        self.not_opened.append(f"{self.public_location(where)}: {why}")                            # `why` holds an exception TYPE at most
        if self.require_open:
            self.unscannable(where, "installer-not-opened")

    def open_zip(self, data, where, profile, depth):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if z.comment:
                self.apply(z.comment, where + " [zip comment]", profile, False, text=False)
            for info in z.infolist():
                at = f"{where}!{info.filename}"
                self.named(info.filename, at, profile)
                if info.comment:
                    self.apply(info.comment, at + " [zip comment]", profile, False, text=False)
                if info.is_dir():
                    continue
                if info.flag_bits & 1:
                    self.cannot_open(at, profile, "encrypted-zip-member")
                    continue
                if info.file_size > MAX_MEMBER:
                    self.unscannable(at, "too-large")
                    continue
                self.member(z.read(info), at, info.filename, profile, depth + 1)

    def open_tar(self, data, where, profile, depth):
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as t:
            count = 0
            for mi in t:
                count += 1
                at = f"{where}!{mi.name}"
                self.named(mi.name, at, profile)
                if mi.linkname:
                    self.named(mi.linkname, at + " [link target]", profile)
                # the owner of a file on the build machine is that machine's account name
                if profile == "evidence" or depth <= 2:
                    for owner in (mi.uname, mi.gname):
                        if owner and not _owner_ok(owner.encode("utf-8", "surrogateescape")):
                            self.add("identity.archive-owner", at)
                            break
                header = f"{mi.uname}\n{mi.gname}\n{json.dumps(mi.pax_headers)}".encode("utf-8", "surrogateescape")
                self.apply(header, at + " [tar header]", profile, False, text=False, only_identity=True)
                if mi.isfile():
                    if mi.size > MAX_MEMBER:
                        self.unscannable(at, "too-large")
                        continue
                    self.member(t.extractfile(mi).read(), at, mi.name, profile, depth + 1)
            if not count and data.strip(b"\x00"):
                raise tarfile.TarError("no member could be read")

    def _stream(self, decompressed: bytes, where: str, profile: str, depth: int):
        name = re.sub(r"\.(gz|xz|bz2|zst|tgz)$", "", re.split(r"[\\/!]", where)[-1])
        self.member(decompressed, where + "!decompressed", name, profile, depth + 1)

    def open_gzip(self, data, where, profile, depth):
        if len(data) > 10 and data[3] == 8:                                             # the gzip header may keep the original file name
            self.named(data[10:data.index(b"\x00", 10)].decode("latin-1"), where, profile)
        self._stream(gzip.decompress(data), where, profile, depth)

    def open_xz(self, data, where, profile, depth):
        self._stream(lzma.decompress(data), where, profile, depth)

    def open_bzip2(self, data, where, profile, depth):
        self._stream(bz2.decompress(data), where, profile, depth)

    def open_zstd(self, data, where, profile, depth):
        try:
            from compression import zstd                                                # Python 3.14+
            out = zstd.decompress(data)
        except ImportError:
            tool = shutil.which("zstd")
            if not tool:
                raise RuntimeError("no zstd decoder") from None
            q = subprocess.run([tool, "-dc"], input=data, capture_output=True, timeout=1800)
            if q.returncode:
                raise RuntimeError("zstd failed") from None
            out = q.stdout
        self._stream(out, where, profile, depth)

    def open_ar(self, data, where, profile, depth):
        pos, count = 8, 0
        while pos + 60 <= len(data):
            header = data[pos:pos + 60]
            if header[58:60] != b"`\n":
                raise ValueError("bad ar header")
            name = header[:16].decode("latin-1").rstrip().rstrip("/")
            size = int(header[48:58].decode("ascii").strip())
            if pos + 60 + size > len(data):
                raise ValueError("truncated ar member")
            self.named(name, where, profile)
            self.member(data[pos + 60:pos + 60 + size], f"{where}!{name}", name, profile, depth + 1)
            pos += 60 + size + (size & 1)
            count += 1
        if not count:
            raise ValueError("empty ar archive")

    def open_unsupported(self, data, where, profile, depth):
        raise RuntimeError("no reader for this archive format")

    def open_pyinstaller(self, data: bytes, where: str, profile: str, depth: int) -> bool:
        """A PyInstaller one-file executable: its entries are zlib streams, so a byte search of the executable sees nothing."""
        i = data.rfind(_PYI_MAGIC)
        try:
            pkg_len, toc_pos, toc_len, _ = struct.unpack_from("!IIII", data, i + 8)
            start = i + 88 - pkg_len
            if pkg_len <= 0 or start < 0 or toc_len <= 0 or start + toc_pos + toc_len > len(data):
                return False
            toc, k, entries = data[start + toc_pos: start + toc_pos + toc_len], 0, []
            while k < len(toc):
                el, dp, dl, _ul, compressed, _tc = struct.unpack_from("!IIIIBc", toc, k)
                if el < 18:
                    return False
                entries.append((toc[k + 18:k + el].split(b"\0")[0].decode("utf-8", "replace"), data[start + dp:start + dp + dl], compressed))
                k += el
        except (struct.error, ValueError):
            return False
        for name, raw, compressed in entries:
            at = f"{where}!{name}"
            try:
                blob = zlib.decompress(raw) if compressed == 1 else raw
                if blob[:4] == b"PYZ\0":
                    table = marshal.loads(blob[struct.unpack_from("!I", blob, 8)[0]:])   # plain data: (name, (type, position, length))
                    for module, (_, pos, length) in (table.items() if isinstance(table, dict) else table):
                        body = zlib.decompress(blob[pos:pos + length]) if length else b""
                        self.members += 1
                        self.apply_all_encodings(body, f"{at}!{module}", profile, profile == "installer")
                else:
                    self.member(blob, at, name, profile, depth + 1)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(at, profile, "pyinstaller-entry-" + type(e).__name__)
        self.apply_all_encodings(data[:start], where + " [bootloader]", profile, profile == "installer")
        return bool(entries)

    # ------------------------------------------------------------------------------------------------------------ installers
    def open_installer(self, data: bytes, where: str, leaf: str) -> None:
        self.apply_all_encodings(data, where + " [raw]", "installer", True)
        if sniff(data, leaf) in ("ar", "zip", "tar", "gzip", "xz"):                      # a .deb, .msix: no external tool needed
            try:
                getattr(self, "open_" + sniff(data, leaf))(data, where, "installer", 0)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(where, "installer", "corrupt-" + type(e).__name__)
            return
        with tempfile.TemporaryDirectory(prefix="privacy-scan-") as t:
            src = Path(t) / ("input" + os.path.splitext(leaf)[1])
            out = Path(t) / "out"
            out.mkdir()
            src.write_bytes(data)
            links: list[str] = []
            try:
                opened = extract_installer(src, out, leaf, data, links)
            except Exception as e:  # noqa: BLE001
                self.cannot_open(where, "installer", "extraction-" + type(e).__name__)
                return
            if not opened:
                self.cannot_open(where, "installer", "no tool here could open this installer")
                return
            for link in links:
                self.named(link, where + " [refused link]", "installer")
            self.walk_extracted(opened, where)

    def walk_extracted(self, base: Path, where: str) -> None:
        for root, dirs, files in os.walk(base):
            for n in sorted(dirs + files):
                p = Path(root) / n
                rel = p.relative_to(base).as_posix()
                at = f"{where}!{rel}"
                self.named(rel, at, "installer")
                if p.is_symlink():
                    self.named(os.readlink(p), at + " [link target]", "installer")
                elif p.is_file():
                    try:
                        blob = p.read_bytes()
                    except OSError as e:
                        self.cannot_open(at, "installer", "unreadable-" + type(e).__name__)
                        continue
                    self.member(blob, at, rel, "installer", 1)

    # ------------------------------------------------------------------------------------------------------------ entry points
    def scan_file(self, path: Path, label: str) -> None:
        self.files += 1
        if self.private and label not in self.asset_ids:    # printed by its bytes, not its name (asset_label)
            self.asset_ids[label] = _file_label(path, self.files)
        profile = "installer" if label.lower().endswith(INSTALLER_SUFFIXES) else "evidence"
        self.apply(label.encode("utf-8", "surrogateescape"), label + " [file name]", profile, False, text=False)
        if path.is_symlink() or not path.is_file():
            self.unscannable(label, "not-a-regular-file")
            return
        try:
            data = path.read_bytes()
        except (OSError, MemoryError) as e:
            self.unscannable(label, "unreadable-" + type(e).__name__.lower())
            return
        try:
            self.member(data, label, label, profile, 0)
        except Exception as e:  # noqa: BLE001 - the type only: a message can quote the content
            self.unscannable(label, "scanner-error-" + type(e).__name__.lower())

    def scan_path(self, path: Path) -> None:
        """A file, or every file under a directory. Labels are relative to the argument, so the local path of the checkout is not reported."""
        if path.is_dir() and not path.is_symlink():
            found = sorted(p for p in path.rglob("*") if p.is_symlink() or not p.is_dir())
            if not found:
                self.unscannable(path.name or "directory", "empty-directory")
            for p in found:
                self.scan_file(p, p.relative_to(path).as_posix())
        else:
            self.scan_file(path, path.name)

    def report(self) -> dict:
        return {"schema": "redevops.privacy-scan/1", "files": self.files, "members": self.members,
                "findings": [{"rule": r, "location": w, "line": n, "count": c} for (r, w, n), c in sorted(self.findings.items())],
                "installers_not_opened": self.not_opened, "exact_pins_applied": dict(self.pins_applied)}


def sniff(data: bytes, leaf: str) -> str | None:
    if data[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return "zip"
    if data[:3] == b"\x1f\x8b\x08":
        return "gzip"
    if data[:6] == b"\xfd7zXZ\x00":
        return "xz"
    if data[:3] == b"BZh" and data[4:10] == b"1AY&SY":
        return "bzip2"
    if data[:4] == b"\x28\xb5\x2f\xfd":
        return "zstd"
    if data[:8] == b"!<arch>\n" and not leaf.endswith((".a", ".lib")):
        return "ar"
    if data[257:262] == b"ustar":
        return "tar"
    if data[:6] in (b"7z\xbc\xaf\x27\x1c", b"Rar!\x1a\x07"):
        return "unsupported"
    if leaf.endswith((".zip", ".whl", ".tar", ".tgz", ".gz", ".xz", ".zst", ".bz2", ".7z")) and data:
        return "misnamed"                                                                # named like an archive, and not one we recognise
    return None


def _run(*args: str) -> bool:
    try:
        return subprocess.run(args, capture_output=True, timeout=1800).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _file_count(d: Path) -> int:
    return sum(len(f) for _, _, f in os.walk(d))


_REFUSED_LINK = re.compile(r"^ERROR: Dangerous (?:symbolic )?link path was ignored : (.*?) : (.*)$", re.M)


def refused_links(returncode: int, output: str) -> list[str] | None:
    """What a 7-Zip run left out. []: nothing. A list: only links it refused to create (a disk image's usual /Applications shortcut), as
    "name : target", for the caller to scan. None: anything else went wrong, and the container does NOT count as opened."""
    if returncode == 0:
        return []
    links = _REFUSED_LINK.findall(output)
    errors = [ln for ln in output.splitlines() if ln.startswith("ERROR")]
    counted = re.search(r"^Sub items Errors: (\d+)", output, re.M)
    if returncode == 2 and links and len(errors) == len(links) and counted and int(counted.group(1)) == len(links):
        return [f"{name} : {target}" for name, target in links]
    return None


def _seven(*args: str) -> list[str] | None:
    try:
        q = subprocess.run(args, capture_output=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return refused_links(q.returncode, (q.stdout + b"\n" + q.stderr).decode("utf-8", "replace"))


def extract_installer(src: Path, out: Path, leaf: str, data: bytes, links: list[str]) -> Path | None:
    """Unpack an installer with whatever tool is present. None: it could not be opened (never a silent success). `links` receives
    the links a tool refused to create."""
    seven = shutil.which("7zz") or shutil.which("7z")
    if leaf.endswith(".dmg") and sys.platform == "darwin" and shutil.which("hdiutil"):
        mnt = out.parent / "mnt"
        mnt.mkdir()
        if _run("hdiutil", "attach", "-readonly", "-nobrowse", "-noverify", "-noautoopen", "-mountpoint", str(mnt), str(src)):
            try:
                shutil.copytree(mnt, out / "image", symlinks=True, ignore=shutil.ignore_patterns(".fseventsd", ".Trashes"))
            finally:
                _run("hdiutil", "detach", str(mnt), "-quiet")
            return out
        return None
    if leaf.endswith(".msi") and shutil.which("msiextract"):
        return out if _run("msiextract", "-C", str(out), str(src)) and _file_count(out) else None
    if leaf.endswith((".appimage", ".snap")):
        for off in [m.start() for m in re.finditer(rb"hsqs", data)][:8]:
            sq = src.with_name("filesystem.squashfs")
            sq.write_bytes(data[off:])
            shutil.rmtree(out, ignore_errors=True)
            out.mkdir()
            if shutil.which("unsquashfs"):
                if _run("unsquashfs", "-no-progress", "-f", "-d", str(out / "root"), str(sq)) and _file_count(out):
                    return out
            elif seven:
                left_out = _seven(seven, "x", "-y", "-snl", "-o" + str(out), str(sq))
                if left_out is not None and _file_count(out):
                    links += left_out
                    return out
        return None
    if seven and leaf.endswith((".exe", ".msi", ".rpm", ".msix", ".pkg", ".dmg")):
        left_out = _seven(seven, "x", "-y", "-o" + str(out), str(src))
        names = [f for _, _, fs in os.walk(out) for f in fs]
        # any executable "extracts" to its PE sections (.text, .rsrc ...): that is not an opened installer
        if left_out is None or not any(not n.startswith((".", "[")) for n in names):
            return None
        links += left_out
        return out
    return None


def build_scanner(denylist: list[str], license_file: Path, require_open: bool, env: dict | None = None,
                  account: str | None = None, home: str | None = None) -> Scanner:
    own = env is None
    env = dict(os.environ) if own else env
    if account is None:
        try:
            account = getpass.getuser()
        except Exception:  # noqa: BLE001
            account = ""
    if home is None:
        home = os.path.expanduser("~")
        home = "" if home == "~" else home
    scanner = Scanner(identity_rules(denylist, env, account, home), license_passage(license_file), require_open, public_emails(env))
    if own:
        for name in ("PRIVACY_DENYLIST", "PRIVACY_DENYLIST_FILE"):                    # no tool started later inherits them
            os.environ.pop(name, None)
    return scanner


def require_denylist(scanner: Scanner) -> None:
    if not scanner.private:
        raise ConfigError("no private denylist was supplied and one is required here (PRIVACY_DENYLIST or PRIVACY_DENYLIST_FILE)")


class _QuietParser(argparse.ArgumentParser):
    def error(self, message):                       # argparse would quote the offending argument: it could be a term typed in the wrong place
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: usage error (the arguments are not repeated; see --help)\n")


def encode_denylist(path: Path) -> int:
    if sys.stdout.isatty() or os.environ.get("GITHUB_ACTIONS") == "true":
        print("privacy scan: encode-denylist writes only into a pipe, never to a terminal or a CI log:\n"
              "  privacy_scan.py encode-denylist FILE | gh secret set PRIVACY_DENYLIST", file=sys.stderr)
        return 2
    identity_rules([str(path)], {}, "", "")                                            # the same validation the scan applies
    sys.stdout.write("b64:" + base64.b64encode(path.read_bytes()).decode("ascii"))
    return 0


def print_report(s: Scanner) -> int:
    for (rule, where, line), count in sorted(s.findings.items()):
        print(f"FINDING {rule}  {where}{':' + str(line) if line else ''}  (x{count})")
    for n in s.not_opened:
        print(f"NOT OPENED {n}")
    for pin, n in sorted(s.pins_applied.items()):                       # an allowance is always visible, with where its reason is written
        what = "finding(s) allowed" if pin == "PX-1" else "span(s) blanked for the identity rules"
        print(f"EXACT PIN {pin}: {n} {what} (hash-pinned, review by {PINS_REVIEW_BY}; reason and scope: the module text of scripts/release/privacy_scan.py)")
    total = sum(s.findings.values())
    print(f"privacy scan: {s.files} files, {s.members} members, {total} findings, {len(s.not_opened)} installer containers not opened, "
          f"{len(s.identities)} run-time identity terms -> {'REFUSED' if total or not s.files else 'PASS'}")
    return 1 if total or not s.files else 0


def _release_state_refusal(channel: str | None, plan: list[tuple[str, Path]]) -> int:
    """An installer is staged only for a named public channel whose release state it carries (packaging/release_state.py): a private
    candidate is never staged for publication, and a release candidate never for a release; with a channel, signing evidence that records
    private-candidate signing is refused too. Files that are not installers need no channel. Prints why and returns the exit code."""
    spec = importlib.util.spec_from_file_location("_privacy_scan_release_state", ROOT / "packaging" / "release_state.py")
    rs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rs)
    installers = [(name, src) for name, src in plan if rs.is_installer_name(name) or rs.is_installer_name(src.name)]
    evidence = [(name, src) for name, src in plan if rs.is_evidence_name(name)]
    if not installers and (not evidence or channel is None):
        return 0                               # signing evidence alone is checked whenever a channel is named; an installer needs one
    if channel not in rs.CHANNELS:
        print(f"privacy scan: an installer is staged: --channel must name the public channel it goes to ({', '.join(sorted(rs.CHANNELS))})",
              file=sys.stderr)
        return 2
    code = 0
    for name, src in evidence:                 # a public label is published only with the evidence of distribution-mode signing
        try:
            problem = rs.signing_evidence_problem(src.read_bytes())
        except OSError:
            print(f"privacy scan: {name}: cannot be read", file=sys.stderr)
            code = max(code, 2)
            continue
        if problem:
            print(f"release state: {name}: REFUSED: {problem}")
            code = max(code, 3)
    datas = []
    for _, src in evidence:
        try:
            datas.append(src.read_bytes())
        except OSError:
            pass                                   # reported above
    names = []                                 # the staged name and the source name: each signed one needs its own platform's evidence
    for name, src in installers:
        names += [n for n in dict.fromkeys((name, src.name)) if rs.installer_platform(n)] or [name]
    for problem in rs.platform_evidence_problems(names, datas):
        print(f"release state: REFUSED: {problem}: a signed installer is staged only with the evidence of its own platform's signing run (EVIDENCE*.txt)")
        code = max(code, 3)
    for name, src in installers:
        try:
            state = rs.state_of(src)
        except rs.Refused as r:
            print(f"privacy scan: {name}: its release state cannot be read: {r}", file=sys.stderr)
            code = max(code, r.code)
            continue
        problem = rs.channel_problem(state, channel)
        print(f"release state: {name}: {rs.LABELS[state].lower()}{'' if problem is None else ' - REFUSED: ' + problem}")
        if problem:
            code = 3
    return code


def _command(argv) -> int:
    ap = _QuietParser(prog="privacy_scan.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True, parser_class=_QuietParser)
    enc = sub.add_parser("encode-denylist")
    enc.add_argument("file", type=Path)
    sc = sub.add_parser("scan")
    sc.add_argument("paths", nargs="+", type=Path)
    st = sub.add_parser("stage")
    st.add_argument("--into", type=Path, required=True)
    st.add_argument("--channel", help="the public channel the files go to (packaging/release_state.py); required when an installer is staged")
    st.add_argument("files", nargs="+")
    st.add_argument("--source-manifest", type=Path, help="the release manifest: required when an installer is staged (the source gate runs on it first)")
    st.add_argument("--source-groups", help="the manifest's groups of the files staged, comma-separated (for example macos-dmg)")
    for p in (sc, st):
        p.add_argument("--denylist", action="append", default=[])
        p.add_argument("--license-file", type=Path, default=ROOT / "LICENSE.md")
        p.add_argument("--require-open", action="store_true", help="an installer whose contents cannot be opened is a failure")
        p.add_argument("--require-denylist", action="store_true", help="refuse to run without a private denylist")
        p.add_argument("--json", type=Path)
    a = ap.parse_args(argv)
    try:
        if a.cmd == "encode-denylist":
            return encode_denylist(a.file)
        s = build_scanner(a.denylist, a.license_file, a.require_open)
        if a.require_denylist:
            require_denylist(s)
    except ConfigError as e:
        print(f"privacy scan: misconfigured: {e}", file=sys.stderr)
        return 2
    plan: list[tuple[str, Path]] = []
    if a.cmd == "scan":
        for p in a.paths:
            s.scan_path(p)
    else:
        for arg in a.files:
            name, eq, src = arg.partition("=")
            if not eq or os.sep in name or "/" in name:
                name, src = "", arg
            source = Path(src)
            published = (name or source.name).replace(" ", ".")                          # GitHub publishes spaces as dots
            if published in [x[0] for x in plan] or published in ("", ".", ".."):
                print("privacy scan: two files would be published under one name", file=sys.stderr)
                return 2
            plan.append((published, source))
            s.scan_file(source, published)
        if a.into.exists() and any(a.into.iterdir()):
            print("privacy scan: --into must be a new or empty directory", file=sys.stderr)
            return 2
    if a.json:                                      # before the verdict: a report that cannot be written must not follow a printed PASS
        a.json.write_text(json.dumps(s.report(), indent=1) + "\n", encoding="utf-8")
    rc = print_report(s)
    if a.cmd == "stage":
        if rc:
            print("nothing was staged")
            return rc
        rc = _release_state_refusal(a.channel, plan)
        if rc:
            print("nothing was staged")
            return rc
        refused = stage_source_problems(plan, a.source_manifest, a.source_groups)
        for problem in refused:
            print(f"SOURCE GATE REFUSED: {problem}", file=sys.stderr)
        if refused:
            print("nothing was staged")
            return 1
        a.into.mkdir(parents=True, exist_ok=True)
        for published, source in plan:
            shutil.copyfile(source, a.into / published)
        print(f"staged {len(plan)} files")
    return rc


#: desktop installers (release manifest role installer): staging one by hand needs the source gate (release_manifest.py source-check) to pass first
DESKTOP_INSTALLERS = (".dmg", ".msi", ".exe", ".deb", ".appimage", ".snap", ".rpm", ".pkg", ".msix")


def installer_by_content(path: Path) -> bool:
    """A desktop installer recognised by its bytes, whatever it is called: deb, rpm, msi (OLE), a PE executable, a xar package, a squashfs (snap), an AppImage
    (ELF with the AppImage type 2 magic), a dmg (koly trailer), an msix (a zip with AppxManifest.xml)."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            head = f.read(4096)
            f.seek(max(0, size - 512))
            tail = f.read(512)
    except OSError:
        return False
    if head.startswith((b"!<arch>\ndebian-binary", b"\xed\xab\xee\xdb", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"xar!", b"hsqs")):
        return True
    if head[:4] == b"\x7fELF" and head[8:11] == b"AI\x02":
        return True
    if head[:2] == b"MZ" and len(head) >= 64:
        off = int.from_bytes(head[60:64], "little")
        if off + 4 <= len(head) and head[off:off + 4] == b"PE\x00\x00":
            return True
    if size >= 512 and tail[:4] == b"koly":
        return True
    if head[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(path) as z:
                return any(n.lower() == "appxmanifest.xml" for n in z.namelist())
        except (OSError, zipfile.BadZipFile):
            return False
    return False


def stage_source_problems(plan: list, manifest, groups) -> list:
    """Owner ruling 2026-12-25 on the hand-staged path (the notarized dmg): an installer is staged only when it is a role installer of the named groups of
    the release manifest with the same sha256, under that artifact's asset name, and the source gate passes on the files to be staged
    (scripts/release/release_manifest.py source_problems: SOURCE-OFFER.md naming the group's commit, THIRD_PARTY_NOTICES.txt, an empty
    NOTICES_MISSING.json; inventories and sources for AppImage and snap). An installer is recognised by its name, by its bytes (installer_by_content), and
    by its sha256 when the manifest names it as an installer under another name. Used by `stage` and by publish.py."""
    installers = [(n, src) for n, src in plan if n.lower().endswith(DESKTOP_INSTALLERS) or installer_by_content(Path(src))]
    if manifest is None:
        return [f"{len(installers)} installers to stage: name the release manifest and its groups (--source-manifest, --source-groups); the source gate runs first"] \
            if installers else []
    import importlib.util
    spec = importlib.util.spec_from_file_location("release_manifest", Path(__file__).resolve().parent / "release_manifest.py")
    rm = sys.modules.get("release_manifest")
    if rm is None:
        rm = importlib.util.module_from_spec(spec)
        sys.modules["release_manifest"] = rm
        spec.loader.exec_module(rm)
    try:
        doc = rm.load(manifest)
        names = rm.parse_groups(groups or "")
        missing = [g for g in names if g not in doc["groups"]]
        if not names or missing:
            return [f"the manifest has no group {missing or '(none named)'}"]
    except rm.Refused as e:
        return [f"release manifest: {e}"]
    want = {(rm.asset_name(a), a.get("sha256")) for g in names for a in doc["groups"][g].get("artifacts") or [] if isinstance(a, dict) and a.get("role") == "installer"}
    # any installer of the whole manifest, by sha256: staged under another name (App.dmg.bin), it would skip the gates that go by name
    every = {}
    for g in doc["groups"].values():
        for a in (g or {}).get("artifacts") or [] if isinstance(g, dict) else []:
            if isinstance(a, dict) and a.get("role") == "installer" and a.get("sha256"):
                every.setdefault(a["sha256"], set()).add(rm.asset_name(a))
    shas = {n: rm.sha256_file(src) for n, src in plan}
    out = [f"{n}: the manifest's installer {sorted(every[h])[0]} staged under another name; it is published only under its asset name"
           for n, h in shas.items() if h in every and n not in every[h]]
    named = {n for n, _ in installers} | {n for n, h in shas.items() if h in every}
    out += [f"{n}: not an installer of {', '.join(names)} with this sha256 in the manifest" for n in sorted(named) if (n, shas[n]) not in want]
    with tempfile.TemporaryDirectory(prefix="stage-source-gate-") as td:
        for n, src in plan:
            (Path(td) / n).symlink_to(Path(src).resolve())
        out += [p for g in names for p in rm._gate().installer_suffix_problems(g, doc["groups"][g])]
        out += rm.source_problems(doc, names, Path(td))
    return out


def _type_only(kind) -> None:
    print(f"privacy scan: internal error ({kind.__name__}); the check did not complete -> REFUSED (no detail is printed: an error text can "
          "quote a path or a name)", file=sys.stderr)


def main(argv=None) -> int:
    """Every way out of the check is controlled: nothing that went wrong may describe what it was looking at."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            return _command(argv)
        except (SystemExit, KeyboardInterrupt):
            raise
        except BaseException as e:  # noqa: BLE001
            _type_only(type(e))
            return 2


if __name__ == "__main__":
    sys.excepthook = lambda kind, value, trace: _type_only(kind)
    sys.unraisablehook = lambda unraisable: None
    sys.exit(main())
