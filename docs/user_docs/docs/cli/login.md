# aam login, logout, whoami

**Configuration**

## Synopsis

```bash
aam login --registry NAME_OR_URL [--token-env VAR]
aam logout --registry NAME_OR_URL
aam whoami --registry NAME_OR_URL
```

## Description

`aam login` stores an API token for a registry in `~/.aam/auth.json` (mode `0600`, created with that mode).
The token is read from a hidden prompt, or from the environment variable given by `--token-env`; it is never
taken from the command line. `aam whoami` shows whether a token is stored (only its last two characters).
`aam logout` removes it.

A token set with `token_env` in the registry entry takes precedence over the stored one.
See [HTTP registries](../concepts/http-registries.md).
