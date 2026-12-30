#!/usr/bin/env python3
"""Check the files `gh release download` wrote against what the release API says about each asset: its size and its sha256 digest. Standard library (and `gh`).

    gh_release_verify.py --repo OWNER/NAME --tag TAG --dir DIR [--digest-unavailable-ok "how the file is verified instead"]

For every asset of the release whose file is in DIR: the size must equal the API's `size` and the sha256 must equal the API's `digest`. A file that does not is DELETED (a
partial or wrong file is never left where the next step would read it). An asset with no digest in the API fails unless the call site declares, in words, what verifies it
instead (--digest-unavailable-ok); then the size alone is checked here. Nothing in DIR that is not an asset of the release is touched.

A DRAFT release (release-publish's github-release channel keeps the release a draft until the owner publishes it) is not returned by releases/tags/TAG, while
`gh release download` finds it by its pending tag. So when that endpoint answers 404, the release list is read (it holds drafts for a token with push access) and
the one draft of that tag is used; none, or more than one, and the check cannot be made (78).

Exit status: 0 every file present is complete and verified; 76 a size or digest mismatch (the files were deleted); 77 the API gives no digest and no other means was declared;
75 the release API itself answered a server error; 78 anything else that stops the check (the API could not be read, no file of the release is in DIR)."""
import argparse
import hashlib
import json
import os
import subprocess
import sys


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def draft_release(repo: str, tag: str) -> subprocess.CompletedProcess:
    """The one draft release of `tag`, from the paginated release list, as a CompletedProcess whose stdout is that release's JSON (returncode 1 and a reason
    in stderr when the list cannot be read, or when it holds no draft or more than one draft of that tag)."""
    p = subprocess.run(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"], capture_output=True, text=True)
    if p.returncode != 0:
        return p
    try:
        pages = json.loads(p.stdout)
        found = [r for page in pages for r in page if isinstance(r, dict) and r.get("tag_name") == tag and r.get("draft") is True]
    except (ValueError, TypeError):
        return subprocess.CompletedProcess(p.args, 1, "", "the release list cannot be read")
    if len(found) != 1:
        return subprocess.CompletedProcess(p.args, 1, "", f"no published release of {tag}, and {len(found)} draft releases of it (one is needed)")
    return subprocess.CompletedProcess(p.args, 0, json.dumps(found[0]), "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--digest-unavailable-ok", default="", help="name how a file with no API digest is verified instead (it is then checked for size only here)")
    a = ap.parse_args(argv)
    p = subprocess.run(["gh", "api", f"repos/{a.repo}/releases/tags/{a.tag}"], capture_output=True, text=True)
    if p.returncode != 0 and "HTTP 404" in p.stderr:          # a draft has no release by tag yet: the one draft of that tag in the release list
        p = draft_release(a.repo, a.tag)
    if p.returncode != 0:
        print(f"gh_release_verify: cannot read the release: {(p.stdout + p.stderr).strip()[:200]}", file=sys.stderr)
        return 75 if "HTTP 5" in p.stderr else 78
    try:
        assets = json.loads(p.stdout)["assets"]
    except (ValueError, KeyError, TypeError):
        print("gh_release_verify: the release answer has no asset list", file=sys.stderr)
        return 78
    seen, bad, nodigest = 0, [], []
    for asset in assets:
        path = os.path.join(a.dir, asset["name"])
        if not os.path.isfile(path):
            continue
        seen += 1
        digest = asset.get("digest") or ""
        size = os.path.getsize(path)
        if size != asset.get("size"):
            bad.append(f"{asset['name']}: {size} bytes, the release says {asset.get('size')}")
        elif not digest.startswith("sha256:"):
            if a.digest_unavailable_ok:
                continue                                           # the size matched; the call site has named what checks the content
            nodigest.append(asset["name"])
            bad.append(f"{asset['name']}: the release gives no sha256 digest and the call site declares no other means")
        elif sha256_file(path) != digest[len("sha256:"):]:
            bad.append(f"{asset['name']}: the sha256 is not the release's ({digest[:19]}...)")
        else:
            continue
        os.remove(path)                                           # never leave a partial or wrong file where the next step would read it
    if not seen:
        print("gh_release_verify: no file of this release is in the folder: nothing was verified", file=sys.stderr)
        return 78
    if bad:
        for line in bad:
            print("gh_release_verify: " + line, file=sys.stderr)
        return 77 if nodigest and len(nodigest) == len(bad) else 76
    print(f"gh_release_verify: {seen} file(s) complete and verified against the release's size and sha256", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
