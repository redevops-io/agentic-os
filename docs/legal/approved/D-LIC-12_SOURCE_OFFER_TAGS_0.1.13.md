redevops-legal-decision: 1
decision: D-LIC-12
option: o
slot: LEGAL.SOURCE_OFFER sha256 6adf88a4b709001e5cde5f7422bb09c290f10e8740000a340b1064688aacd34f

# OWNER DECISION: SOURCE-OFFER TEXT, SIBLING TAG UPDATED TO WHAT THE RELEASE SHIPS (D-LIC-12, OPTION o UNCHANGED)

> **DRAFT - NOT AUTHORIZED.** This document is a draft prepared by an agent at the owner's instruction of 2026-12-23. It authorizes nothing by itself,
> including after it has been read or copied. It becomes the owner's decision only if the owner signs these exact bytes, and the text file named below,
> with the legal-decision key, and the release gate verifies both signatures (section 4). **No counsel was consulted and none approved anything in it.**
> It is not a legal opinion and contains no counsel reference. The banner stays in the signed bytes on purpose: the signature, not the banner, is the decision.

## 1. What is decided, and what it supersedes

* **Decision:** D-LIC-12, "Source availability for the object code (AGPL section 6)", option **o**, unchanged: source availability by AGPL section 6(d), from the
  same place as the object code, with the repository, release commit and tags named in the source-offer text (About slot LEGAL.SOURCE_OFFER).
* **Superseded:** only the approved text of the slot LEGAL.SOURCE_OFFER, `docs/legal/approved/source-offer.en.txt`
  (sha256 `575daba462bb5766106ce139c6f6e74c40a8ea62241bbba33943f51c246ae6cd`), authorized by the slot line of the signed
  `docs/legal/approved/OWNER_DECISION_WITHOUT_COUNSEL_0.6.0.md` (sha256 `a2f672e76b8577815fa6a231bcb8bfb9cb1d18843ceacc3957c66663b0fe85c0`).
  Every decision in that record stands, pins-03 (the owner words the offer) included, and that signed document is not edited.
* **What changes:** one tag. The text named redevops-connectors **tag v0.1.1**. The desktop builds of release r0prime-v0.1.13 ship redevops-connectors
  0.1.2, built from tag **v0.1.2** (commit `ad871eb80dd74d35615cd7e99e462ac20c9903e4`, pinned in `packaging/git-pins.json`). The new text names v0.1.2. No other
  word changes.
* **Unchanged on purpose:** knowledge-frontier **tag v0.2.1**. It is the tag `packaging/git-pins.json` pins (commit `ed224d73d4ab…`); the desktop builds exclude the
  package from what they ship, and every generated SOURCE-OFFER.md states that ("This build does not contain knowledge-frontier"). Removing the sentence
  would change wording, which this record does not do.

## 2. The approved text under this decision

File `docs/legal/approved/source-offer-0.1.13.en.txt`, sha256 `6adf88a4b709001e5cde5f7422bb09c290f10e8740000a340b1064688aacd34f`.
It is byte-identical to `source-offer.en.txt` except `(tag v0.1.1)` → `(tag v0.1.2)` in its third line:

    The source code of this software is available at no charge from https://github.com/redevops-io/agentic-os. The release commit and tag this build was made from are recorded in the About record of this application.

    The sibling packages that are part of this software are at https://github.com/redevops-io/redevops-connectors (tag v0.1.2) and https://github.com/redevops-io/knowledge-frontier (tag v0.2.1).

    The third-party components shipped in this build and the place where the source of each is available are listed in SOURCE-OFFER.md of this build.

    This offer is valid for as long as this software is offered for download from the same place.

## 3. What is not stated

This record says nothing about the licence of any component, about counsel, or about any period other than the one the text itself names. It does not change a
signing key, a package identifier or a published installer, and installers built before the gate entry changes keep the text they carry.

## 4. How this becomes a decision, and what changes in the gate afterwards

Sign these exact bytes, and the text file, each with its own OpenSSH SSHSIG in the namespace `redevops-legal-decision@v1`, made with the key listed in
`packaging/legal-allowed-signers` (a version 1 record authorizes its slot text only together with the text's own signature):

    ssh-keygen -Y sign -f <your legal-decision key> -n redevops-legal-decision@v1 docs/legal/approved/D-LIC-12_SOURCE_OFFER_TAGS_0.1.13.md
    ssh-keygen -Y sign -f <your legal-decision key> -n redevops-legal-decision@v1 docs/legal/approved/source-offer-0.1.13.en.txt

which write `docs/legal/approved/D-LIC-12_SOURCE_OFFER_TAGS_0.1.13.md.sig` and `docs/legal/approved/source-offer-0.1.13.en.txt.sig`. The agent never creates,
chooses or handles that key. After both signatures exist, the entry `D-LIC-12` in `packaging/distribution-gate.json` changes in exactly these fields (nothing else;
`chosen_option` stays `o`, `counsel_reference` stays the 0.6.0 owner-decision-without-counsel reference, which this record does not replace):

* `decision_reference`: `docs/legal/approved/D-LIC-12_SOURCE_OFFER_TAGS_0.1.13.md`
* `decision_sha256`: the sha256 of the signed file (printed by `shasum -a 256`; this draft's bytes are the signed bytes, so it is the value in the pull request that carries this file)
* `decided_by`: in the form of the other owner entries, ending `record <that sha256>`; `decided_on`: the date of signing
* `slot_texts`: `{"LEGAL.SOURCE_OFFER": {"file": "docs/legal/approved/source-offer-0.1.13.en.txt", "sha256": "6adf88a4b709001e5cde5f7422bb09c290f10e8740000a340b1064688aacd34f"}}`

and, in the entry `pins-03`, only `ships_meanwhile` changes: `(docs/legal/approved/source-offer.en.txt)` becomes `(docs/legal/approved/source-offer-0.1.13.en.txt)`,
and its last sentence ("The approved text names redevops-connectors tag v0.1.1; builds contain 0.1.2 (tag v0.1.2), which the generated file states beside the text")
is removed.

Until then the gate keeps the 2026-11-12 entry and text, which still verify; builds made before the change carry the v0.1.1 text, and their SOURCE-OFFER.md states
the tag they actually contain.
