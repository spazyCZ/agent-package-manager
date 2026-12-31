# HTTP registries

An HTTP registry is a server that speaks the open registry API (`/api/v1`). AAM can search it,
install from it, update packages from it and publish to it.

## Add a registry

```bash
aam registry add corp https://registry.example.com --token-env CORP_TOKEN
```

The token is an API token. Put it in the environment, not in a file:

```bash
export CORP_TOKEN=...      # never commit this
aam search review
aam install @acme/review --platform claude-code
```

A registry that allows anonymous reads needs no token. If it answers `401`, AAM says that the
registry requires a token; `403` means the token is valid but not allowed to do that.

## Publish

```bash
aam pkg pack
aam pkg publish --registry corp
```

The token must be allowed to publish. AAM checks that the registry stored exactly the bytes it sent. A
published version cannot be replaced; raise the version instead. If the registry checks or approves versions
first, AAM says that the version is not visible yet.

## Manifests

AAM reads `package.agent.json` (UAAPS) and `aam.yaml`; when a package has both, `package.agent.json` is used.
From `package.agent.json` AAM deploys skills and agents. Commands, rules, hooks and MCP servers are not deployed:
a required one stops the install (hooks are required unless `componentRequirements` says otherwise), an
optional one is reported and skipped.

A dependency may name its registry: `{"version": "^2.0", "registry": "corp"}`. The value is the name or URL of a
configured registry. The registry API lists dependencies without their registry, so AAM compares the choice with
the package's own manifest and stops if they differ.

## Where the token comes from

AAM looks, in this order, at:

1. the environment variable named by `token_env`;
2. `token` in the registry entry of the configuration file (discouraged; keep that file private);
3. the token stored by `aam login --registry corp` in `~/.aam/auth.json` (mode `0600`).

```yaml
registries:
  - name: corp
    url: https://registry.example.com
    type: http
    token_env: CORP_TOKEN
    organization: my-org              # optional
    organization_header: X-Registry-Scope   # optional; this is the default name
```

## What is sent where

- The token is sent as `Authorization: Bearer ...` to the registry's own origin only.
- If the registry redirects to another host, the token and the organization header are dropped.
- AAM refuses to send a token over plain `http://`, except to `localhost` and loopback addresses.
- The token never appears in URLs, logs or error messages.
- Requests carry `User-Agent: aam/<version>`.

## Organization

Many registries know the organization from the token and need nothing more. If yours serves several
organizations for one token, set `organization` (and, if the registry uses another header name,
`organization_header`). By default nothing is sent.

## Verified downloads

A download is accepted only if the SHA-256 of the received bytes equals both the registry's
`X-Checksum-SHA256` header and the checksum in the version's metadata. If either is missing or
different, the install stops, and no file, staging folder or lock entry is left behind.

## Updating

See [`aam update`](../cli/update.md). In short: AAM records, per harness, a checksum of every file it
writes. An update replaces only files you did not edit, saves your versions before it ever overwrites
them (`--force`), and never selects a yanked version.

## Harness names

The harnesses are `claude-code`, `codex`, `copilot` and `cursor`. `claude` is still accepted as an
alias on the command line and in older config and lock files; AAM writes `claude-code`.

## Safety rules

- A token in a configuration file is never printed: `aam config get registries`, `aam config list`,
  `aam registry list`, error messages and verbose logs show no token. Saving the file keeps it.
- A redirect whose URL carries credentials (user name, `token=`/`api_key=` in the query, the token itself)
  is refused. A registry URL with a user name or password is refused.
- Server answers are never copied into messages unfiltered; `-v` does not switch on request logging of
  the HTTP library.
- Archives are unpacked with limits: at most 10,000 entries, 200 MB expanded in total, 50 MB per file and
  32 path levels; links, devices and duplicate entries are refused. Anything beyond that stops the
  install, and nothing is left behind.
- AAM writes only inside the project and refuses to follow a symbolic link below the project folder (for
  example a symlinked `.claude`) or in `.aam/backups`; it stops before changing anything.
- An install or update is all or nothing: the files, the unpacked package and the lock file are
  restored if any step fails, and the lock file is replaced atomically, last.
