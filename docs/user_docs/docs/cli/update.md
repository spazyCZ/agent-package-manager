# aam update

**Package Management**

## Synopsis

```bash
aam update [PACKAGE...] [OPTIONS]
```

## Description

Move packages installed from a registry to a newer version. Without arguments every registry package
is considered. The default target is the registry's `latest` tag; a yanked version is never chosen.

The install record keeps, per harness, the SHA-256 of every file AAM wrote. Before replacing anything,
`aam update` compares that record with the files on disk and prints a plan: the versions, the files to
add, change and remove, and the files you edited or deleted (with a short diff against the new version).

A package/harness pair in which **any recorded file was edited or deleted** is **refused**, even if the new
version would not change that file: nothing in the pair is written, your files stay byte for byte as they
are, and the command exits with a non-zero code. Other pairs are still updated.
Files outside the record are never touched.

## Options

| Option | Default | Description |
|--------|---------|-------------|
| `--dry-run` | false | Show the plan, change nothing |
| `--json` | false | Print the plan and result as JSON |
| `--skip-modified` | false | Update only clean files; leave the files you edited |
| `--force` | false | Save the files you edited under `.aam/backups/<package>/<timestamp>/`, then overwrite |
| `--platform NAME` | all recorded | Limit to one harness (`claude` is accepted for `claude-code`) |
| `--to VERSION` | latest tag | Move to this exact version (one package only) |
| `--allow-major` | false | Allow a change of major version |
| `--adopt` | false | Record the files now on disk as the baseline; change no file |
| `--global`, `-g` | false | Use the global `~/.aam/` workspace |

`--skip-modified` and `--force` exclude each other. A pair updated with `--skip-modified` keeps its old
version number, so a later `aam update` (or `--force`) still sees what was left out.

## Examples

```bash
aam update --dry-run                 # what would happen
aam update                           # update everything that is safe
aam update @acme/review --skip-modified
aam update @acme/review --force      # your edits are copied to .aam/backups/ first
aam update @acme/review --to 1.4.0
aam update @acme/review --allow-major
```

## Packages without a record

Packages installed by an older AAM have no file checksums, so AAM cannot tell which files you edited.
Such a pair is refused unless you use `--force`. To keep your files and start tracking them, run
`aam update PACKAGE --adopt` (add `--platform` if the package was installed for one harness), then update.

## Atomic

The download is verified first, the new files are built in a staging folder, and only then are they
written. If anything fails, every file is put back and the lock file is not changed; the lock file is
written last.

See also [`aam outdated`](outdated.md), [`aam upgrade`](upgrade.md) and [HTTP registries](../concepts/http-registries.md).

## Which installs are protected

The safety described here (detecting files you edited, backups under `.aam/backups/`, all-or-nothing
rollback) applies to packages **installed from an HTTP registry**. Packages from git sources,
local folders or `.aam` archives are still installed and upgraded the old way: the new files overwrite
the old ones without a backup. To protect local edits to those, commit them (or copy them aside)
before running `aam install --force` or `aam upgrade`; `aam diff` and `aam verify` show what changed.
