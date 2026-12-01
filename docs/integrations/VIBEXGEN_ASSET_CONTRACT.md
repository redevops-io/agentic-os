# The VibeXGen asset contract `aos.vibexgen-asset/v1` (as the publishing workflow reads it)

This is the contract of the media service that W3 reads (`agentic_os.integration.publishing.OperatorAssetSource`, `agentic_os.governed_writes.media.VibexgenOperator.describe/download`). The media service is a separate application; this page states only what this repository relies on.

What a VibeXGen file is, who owns it, and the one way a finished file leaves the app. One implementation answers both of the service's front doors (its operator service and its local editor); the doors only translate HTTP. The contract is versioned: **additive fields stay in v1, anything else is v2**. A reader refuses a document whose `schema` it does not know.

## The two doors

| | Operator service (the operator service) | Editor (the editor) |
|---|---|---|
| describe | `GET /assets/{id}/describe` | `GET /api/assets/{id}/describe` |
| download of a finished export | `GET /assets/{id}/download` | `GET /api/assets/{id}/deliverable` |
| who may ask | `Authorization: Bearer <VIBEXGEN_DOWNLOAD_TOKEN>` (32+ characters); without the token set the routes do not exist | this run's session (HttpOnly, SameSite=Strict cookie, or `X-Vibexgen-Session`); loopback hosts only |
| tenant | `X-Vibexgen-Tenant: <name>` (one header; a name is letters, digits and `._:@-`, 1 to 128 characters) | none: the editor's files have no owner |
| listens on | `127.0.0.1` unless `VIBEXGEN_BIND_HOST` says otherwise | `127.0.0.1` |

The editor's `/api/assets/{id}/download` (its own preview) is unchanged except that it too needs the session: no asset is served by a bare id.

## describe

200, `Cache-Control: no-store`. Every value is read from the bytes at this call, never a cached one.

* `asset_id`, `owner` (null for a file no tenant made), `kind`, `media_type`, `bytes`, `sha256`, `created_at`.
* `ai_generated`: from lineage (any ancestor made by a model), never from a caller.
* `ai_label`: `required`, `mode` (`burn` | `none`), `text`, **`asserted_by_exporter`** (what the exporter recorded), **`verified`** (the label was found in the output: the service's label check renders the same label on a flat picture and checks, in frames at 10%, 50% and 90%, that the label's white text is bright and its black outline dark where the template says; the result is
  recorded with the exporter's other facts, sealed, and valid only while the bytes hash to the recorded value), `verification_method` (null unless verified), `verified_how`. Nothing reports
  `verified` without that check. It is a template check, not OCR, and samples frames.
* `export`: `state` (`finished_export` | `intermediate` | `export_unverified` | `not_an_export`), `target`, `downloadable` (true only for `finished_export`), `reason`.
* `integrity`: `recorded_sha256` (what the exporter recorded), `matches`, `record` (`sealed` | `unsealed` | `tampered` | `none`). The provenance record is sealed with an HMAC over all of its fields,
  including the output hash (a key from its configuration, else a random key made once in its workspace): a record edited outside the app is `tampered` (the file is unreachable by anyone), one written before sealing is `unsealed` (never downloadable).
* `provenance`: `tool`, `parents`, `instruction_sha256` (the hash of the prompt or instruction, not the text), `model` (`name`, `licence`, and from the licence registry `licence_id`, `commercial_use`,
  `non_commercial_opt_in`; null when no model took part in this step), `tool_versions` (`vibexgen`, `ffmpeg`), `ffmpeg` (`encoder`: the H.264 encoder this process selected for a video it wrote; `drawtext`: the label was drawn with it),
  `lineage` (ancestors, nearest first, ids and facts only: `asset_id`, `tool`, `model`, `instruction_sha256`, `library_item`).

Not found, a malformed id, another tenant's asset, a tenant name that cannot be one, a planted link, a sidecar or a path trick: **404 `{"error": "no such asset"}`**, the same body every time.
Without the token or session: 401 before anything else (constant-time compare). An id containing `/` is no route at all (the framework's own 404, the same for a real id and an unreal one).

## download

Only `export.downloadable` assets leave; otherwise 403 (after the ownership check). The server opens the file once, copies it to a private snapshot while hashing, compares with the recorded hash
(different: **409**, nothing sent) and sends the snapshot, so a file replaced, truncated or appended to during the transfer changes nothing about the response. Headers: `X-Content-SHA256`,
`Content-Length`, `Content-Type`, `Cache-Control: no-store`, `Accept-Ranges: none`, `X-Content-Type-Options: nosniff`, `Content-Disposition: attachment`. A `Range` header is ignored (the whole file, 200). HEAD is 405.

## Golden documents

Normalised: ids, hashes, times, the platform's encoder and the ffmpeg version are placeholders. The same files are asserted at both doors (its golden test files).

### An AI-generated image export with its label burned in and verified
```json
{
  "ai_generated": true,
  "ai_label": {
    "asserted_by_exporter": true,
    "mode": "burn",
    "required": true,
    "text": "AI-generated",
    "verification_method": "template-match/sampled-frames/v1",
    "verified": true,
    "verified_how": "the label was found in sampled frames of the output (template-match/sampled-frames/v1), recorded sealed with this file's SHA-256"
  },
  "asset_id": "<ASSET-1>",
  "bytes": "<BYTES>",
  "created_at": "<TIME>",
  "export": {
    "downloadable": true,
    "reason": "",
    "state": "finished_export",
    "target": "instagram_post"
  },
  "integrity": {
    "matches": true,
    "record": "sealed",
    "recorded_sha256": "<SHA256-1>"
  },
  "kind": "image",
  "media_type": "image/png",
  "owner": null,
  "provenance": {
    "ffmpeg": {
      "drawtext": true,
      "encoder": null
    },
    "instruction_sha256": null,
    "lineage": [
      {
        "asset_id": "<ASSET-2>",
        "instruction_sha256": "<SHA256-2>",
        "library_item": null,
        "model": {
          "licence": "not declared",
          "name": "fake-image"
        },
        "tool": "t2i"
      }
    ],
    "model": null,
    "parents": [
      "<ASSET-2>"
    ],
    "tool": "export",
    "tool_versions": {
      "ffmpeg": "<FFMPEG-VERSION>",
      "vibexgen": "0.1.0"
    }
  },
  "schema": "aos.vibexgen-asset/v1",
  "sha256": "<SHA256-1>"
}
```

### A human-made video export
```json
{
  "ai_generated": false,
  "ai_label": {
    "asserted_by_exporter": false,
    "mode": "none",
    "required": false,
    "text": "AI-generated",
    "verification_method": null,
    "verified": false,
    "verified_how": "no label asserted"
  },
  "asset_id": "<ASSET-1>",
  "bytes": "<BYTES>",
  "created_at": "<TIME>",
  "export": {
    "downloadable": true,
    "reason": "",
    "state": "finished_export",
    "target": "square_video"
  },
  "integrity": {
    "matches": true,
    "record": "sealed",
    "recorded_sha256": "<SHA256-1>"
  },
  "kind": "video",
  "media_type": "video/mp4",
  "owner": null,
  "provenance": {
    "ffmpeg": {
      "drawtext": false,
      "encoder": "<H264-ENCODER>"
    },
    "instruction_sha256": null,
    "lineage": [
      {
        "asset_id": "<ASSET-2>",
        "instruction_sha256": null,
        "library_item": null,
        "model": null,
        "tool": null
      }
    ],
    "model": null,
    "parents": [
      "<ASSET-2>"
    ],
    "tool": "export",
    "tool_versions": {
      "ffmpeg": "<FFMPEG-VERSION>",
      "vibexgen": "0.1.0"
    }
  },
  "schema": "aos.vibexgen-asset/v1",
  "sha256": "<SHA256-1>"
}
```

### An upload (not an export)
```json
{
  "ai_generated": false,
  "ai_label": {
    "asserted_by_exporter": false,
    "mode": "none",
    "required": false,
    "text": "AI-generated",
    "verification_method": null,
    "verified": false,
    "verified_how": "no label asserted"
  },
  "asset_id": "<ASSET-1>",
  "bytes": "<BYTES>",
  "created_at": null,
  "export": {
    "downloadable": false,
    "reason": "this file was uploaded or imported; it is not an export",
    "state": "not_an_export",
    "target": null
  },
  "integrity": {
    "matches": false,
    "record": "none",
    "recorded_sha256": null
  },
  "kind": "video",
  "media_type": "video/mp4",
  "owner": null,
  "provenance": {
    "ffmpeg": null,
    "instruction_sha256": null,
    "lineage": [],
    "model": null,
    "parents": [],
    "tool": null,
    "tool_versions": {
      "ffmpeg": null,
      "vibexgen": null
    }
  },
  "schema": "aos.vibexgen-asset/v1",
  "sha256": "<SHA256-1>"
}
```

### An intermediate file
```json
{
  "ai_generated": false,
  "ai_label": {
    "asserted_by_exporter": false,
    "mode": "none",
    "required": false,
    "text": "AI-generated",
    "verification_method": null,
    "verified": false,
    "verified_how": "no label asserted"
  },
  "asset_id": "<ASSET-1>",
  "bytes": "<BYTES>",
  "created_at": "<TIME>",
  "export": {
    "downloadable": false,
    "reason": "only a finished export can leave: export it for a platform first",
    "state": "intermediate",
    "target": null
  },
  "integrity": {
    "matches": true,
    "record": "sealed",
    "recorded_sha256": "<SHA256-1>"
  },
  "kind": "video",
  "media_type": "video/mp4",
  "owner": null,
  "provenance": {
    "ffmpeg": {
      "drawtext": false,
      "encoder": "<H264-ENCODER>"
    },
    "instruction_sha256": "<SHA256-2>",
    "lineage": [
      {
        "asset_id": "<ASSET-2>",
        "instruction_sha256": null,
        "library_item": null,
        "model": null,
        "tool": null
      }
    ],
    "model": null,
    "parents": [
      "<ASSET-2>"
    ],
    "tool": "trim",
    "tool_versions": {
      "ffmpeg": "<FFMPEG-VERSION>",
      "vibexgen": "0.1.0"
    }
  },
  "schema": "aos.vibexgen-asset/v1",
  "sha256": "<SHA256-1>"
}
```

## Shared schema

The intended home of this schema is `runtime-contracts` as `vibexgen.asset/1`; this document and the goldens are what a public pull request would carry (not opened). `aos.vibexgen-asset/v1`
is the name in use until then.
