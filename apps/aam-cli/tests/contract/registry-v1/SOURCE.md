# Pinned registry OpenAPI (read-only copy)

Open AAM Registry API v1, draft `1.0.0-draft.1` (label: commit fca734f of the draft; the label was
given with the export, the hash was not verified). The three files are used unchanged; do not edit
them here. Re-sync them when the contract is published, and update the hashes below.

| File | SHA-256 |
|---|---|
| `openapi.yaml` | `ffb25d16b3ac94eb43f11bbceb908d1b84ca4a9997c0636730a7d1586901c21f` |
| `common.yaml` | `511d032c571c5acfff5c8239aff9d95d679b867acd961be354b410d4414b279c` |
| `schemas.yaml` | `47918b90f26ad517b5a032b3104beef0e2a2ceb4e19d8239e5e2add88889a1ec` |

`tests/unit/test_contract_openapi.py::test_pinned_files_match_their_recorded_hashes` fails if a file
changes without this table being updated. The contract has no harness enum yet; the shared harness
fixture (`../harness-names.json`) is checked against the client in the same test module.

## Limits of this pin

The label above was supplied with the export and was **not verified** against an upstream commit.
The hashes establish copy integrity (the files are the ones that were pinned), not authoritative
provenance, and nothing here notices a change that happens upstream after the copy was taken: a
re-sync is a manual step. The contract check validates the client's exchanges (operations,
query parameters, statuses, response header values, media types, JSON bodies) against these files.
