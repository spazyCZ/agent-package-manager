# aam install

**Package Management**

## Synopsis

```bash
aam install PACKAGE [OPTIONS]
```

## Description

Install a package and its dependencies from a registry, local directory, or archive file. Resolves all dependencies recursively, downloads missing packages, extracts them to `.aam/packages/`, and deploys artifacts to the target platform.

Use this command to add new packages to your project or reinstall existing packages.

## Arguments

| Argument | Required | Description |
|----------|----------|-------------|
| PACKAGE | Yes | Package specifier (see formats below) |

### Package Specifier Formats

- `name` - Install latest version from registry (e.g., `my-agent`)
- `name@version` - Install specific version (e.g., `my-agent@1.0.0`)
- `@scope/name` - Scoped package from registry (e.g., `@author/my-agent`)
- `@scope/name@version` - Scoped package with version (e.g., `@author/my-agent@1.2.0`)
- `source-name/artifact` - Install from a specific git source (e.g., `anthropics/skills/skill-creator`)
- `./path/` - Install from local directory
- `file.aam` - Install from archive file

**Installing from a specific source:** Use the qualified name `source-name/artifact` as a single argument. The source name appears in `aam search` (Source column) and `aam list --available` (group header). For sources with a scan path, the format is `owner/repo:path/artifact` (e.g., `openai/skills:.curated/code-review`). There is no `-s` or `--source` option for `aam install` — the source is specified in the package argument.

## Options

| Option | Short | Default | Description |
|--------|-------|---------|-------------|
| `--registry NAME` | | see below | Install the package from this configured registry |
| `--platform` | | config | Deploy to specific platform only |
| `--no-deploy` | | false | Download only, skip deployment |
| `--force` | `-f` | false | Reinstall even if already present. Files you edited are never overwritten silently (see below) |
| `--skip-modified` | | false | With `--force`: replace clean files, leave the files you edited |
| `--overwrite-modified` | | false | With `--force`: save the files you edited under `.aam/backups/`, then overwrite them |
| `--dry-run` | | false | Preview installation without changes |
| `--global` | `-g` | false | Install to global `~/.aam/` directory |

### Which registry is used

A package comes from one registry: `--registry`, else the registry its scope is mapped to, else the default
one. There is no fallback to another registry. See [Registries](../concepts/registries.md).

### Dependencies

Dependencies are installed with the package, or nothing is installed. A dependency that is already installed
in a fitting version is kept (shown as `=`). The install stops when two packages need incompatible versions,
or when a dependency is installed from a different registry than the one it must come from.

## Examples

### Example 1: Install Latest Version

```bash
aam install my-agent
```

**Output:**
```
Resolving my-agent@*...
  + my-agent@1.2.0
  + dependency-package@2.0.1

Installed 2 packages
```

### Example 2: Install Specific Version

```bash
aam install @author/my-agent@1.0.0
```

**Output:**
```
Resolving @author/my-agent@1.0.0...
  + @author/my-agent@1.0.0

Installed 1 package
```

### Example 3: Install from Local Directory

```bash
aam install ./my-package/
```

**Output:**
```
Installing my-package@1.0.0 from /path/to/my-package...

✓ Installed my-package@1.0.0
```

### Example 4: Install from Archive

```bash
aam install my-package-1.0.0.aam
```

**Output:**
```
Installing from archive: my-package-1.0.0.aam...

✓ Installed my-package@1.0.0
```

### Example 5: Install from a Specific Git Source

When multiple sources provide an artifact with the same name, use the qualified name to pick a specific source. The format is `source-name/artifact` (one argument).

```bash
# Install skill-creator from the anthropics/skills source
aam install anthropics/skills/skill-creator

# For sources with a scan path (e.g., openai/skills:.curated)
aam install openai/skills:.curated/code-review
```

**Output:**
```
Searching sources for 'anthropics/skills/skill-creator'...
  Found skill-creator (skill) in source anthropics/skills

✓ Installed skill-creator from source anthropics/skills @ abc1234
```

To discover qualified names: run `aam search <query>` and note the Source column, or `aam list --available` and combine the source name (group header) with the artifact name. Use `aam info source/artifact` to see the exact install command.

### Example 6: Install Without Deployment

```bash
aam install my-agent --no-deploy
```

Downloads and extracts the package but does not deploy artifacts to any platform. Useful for pre-downloading packages or inspecting contents.

### Example 7: Force Reinstall

```bash
aam install my-agent --force
```

Reinstalls the package even if it's already installed. Useful for:

- Recovering from corrupted installations
- Updating deployment after manual changes
- Testing installation process

### Example 8: Preview Installation

```bash
aam install my-agent --dry-run
```

**Output:**
```
Dry run mode — no changes will be made

Resolving my-agent@*...
  + my-agent@1.2.0
  + dependency-package@2.0.1

[Dry run — no packages installed]
```

### Example 9: Install to Specific Platform

```bash
aam install my-agent --platform cursor
```

Deploys artifacts only to Cursor, ignoring other configured platforms.

### Example 10: Global Install

```bash
aam install my-agent -g
```

**Output:**
```
Operating in global mode (~/.aam/)

Resolving my-agent@*...
  + my-agent@1.2.0

✓ Installed 1 packages
```

Installs the package to `~/.aam/packages/` so it is available user-wide, similar to `npm install -g`. The global lock file at `~/.aam/aam-lock.yaml` is updated instead of the project-local one.

## Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success - package installed |
| 1 | Error - package not found, validation failed, or network error |

## Installation Flow

When you run `aam install`:

1. Parse the package specifier
2. Check if package is already installed (unless `--force`)
3. Resolve package version from registry or local source
4. Recursively resolve all dependencies
5. Download missing packages
6. Extract packages to `.aam/packages/`
7. Deploy artifacts to platform (unless `--no-deploy`)
8. Update lock file (`.aam/aam-lock.yaml`)

## Related Commands

- [`aam uninstall`](uninstall.md) - Remove an installed package
- [`aam list`](list.md) - List installed packages
- [`aam info`](info.md) - Show package details
- [`aam search`](search.md) - Find packages in registries

## Notes

### Dependency Resolution

AAM uses semantic versioning for dependency resolution:

- `^1.0.0` means `>=1.0.0 <2.0.0` (compatible versions)
- `~1.0.0` means `>=1.0.0 <1.1.0` (approximate versions)
- `>=1.0.0` means any version equal to or greater than 1.0.0

### Lock File

The lock file (`.aam/aam-lock.yaml`) records exact versions installed. This ensures reproducible installations across different environments.

### Global Installs

When using `-g` / `--global`, packages are installed to `~/.aam/packages/` instead of the project-local `.aam/packages/`. The global lock file `~/.aam/aam-lock.yaml` tracks globally installed packages. This is useful for packages you want available across all projects without adding them to each project individually.

### Registry Configuration

If no registries are configured, you'll see:

```
Error: No registries configured. Run 'aam registry init' to create one, then 'aam registry add' to register it.
```

### Already Installed

If the package is already installed:

```
my-package@1.0.0 is already installed. Use --force to reinstall.
```


## Reinstalling over local edits

Registry installs record, per harness, the SHA-256 of every file written. `aam install --force` compares
those records with the files on disk. If you edited (or deleted) a file, the command lists it and stops
with a non-zero exit code; nothing is overwritten. Add `--skip-modified` to replace only the other files,
or `--overwrite-modified` to save your versions in `.aam/backups/<package>/<timestamp>/` first.
To move to a newer version use [`aam update`](update.md).

## Which installs are protected

The safety described here (detecting files you edited, backups under `.aam/backups/`, all-or-nothing
rollback) applies to packages **installed from an HTTP registry**. Packages from git sources,
local folders or `.aam` archives are still installed and upgraded the old way: the new files overwrite
the old ones without a backup. To protect local edits to those, commit them (or copy them aside)
before running `aam install --force` or `aam upgrade`; `aam diff` and `aam verify` show what changed.
