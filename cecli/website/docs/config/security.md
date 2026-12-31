---
parent: Configuration
nav_order: 15
description: Security configuration for controlling access to external resources and implementing security policies.
---
# Security Configuration

Security Configuration in cecli provides a framework for controlling access to external resources and protecting shell command execution with deterministic approval policies.

## Overview

The security configuration system currently includes three security policies under `security-config`:

1. **Command Approvals (`approvals`)** — Controls confirmation behavior and guards shell command execution across five risk categories (`catastrophe`, `git`, `remote`, `containers`, `compromise`). By default, cecli runs in **`auto`** mode with all five categories enabled when neither `--yes-always` nor `--yes-always-commands` (`--yolo`) is specified.
2. **Website Whitelisting (`allowed-domains`)** — Controls which domains can be accessed when URLs are detected in AI responses or user input.
3. **Sandboxed Shell (`mxc`)** — Optionally runs non-interactive `Shell` commands inside a Microsoft Execution Container using a policy you supply.

## Usage

Security Configuration can be activated in the following ways:

In the command line:

```
cecli ... --security-config '{"allowed-domains": ["github.com", "example.com"]}'
```

In the configuration files:

```yaml
security-config:
  allowed-domains:
    - github.com
    - example.com
  approvals:
    mode: auto
    behavior: block
    categories:
      catastrophe: true
      git: true
      remote: true
      containers: true
      compromise: true
```

## Security Settings Format

The security configuration accepts a JSON/YAML object that can contain multiple security policies.

### `approvals` (object, optional)

**Command Approvals & Guardrails** — Configures confirmation mode and deterministic shell-command protection (supporting POSIX shells, multi-command chains, and PowerShell).

#### `approvals.mode` (string, default: `"auto"`)

Controls how cecli handles routine confirmations and shell command checks:

- **`auto`** *(default)* — Auto-approves routine work without prompting, while evaluating shell commands against enabled risk categories. Flagged commands are hard-blocked by default (`behavior: block`) or prompt for explicit confirmation (`behavior: ask`).
- **`manual`** — Prompts for every confirmation; the command guard is not consulted.
- **`yolo`** — Skips all confirmations and skips command guard evaluation.

**Precedence** (highest to lowest):
1. `--approval-mode <manual|auto|yolo>`
2. `--yes-always-commands` / `--yolo` (maps to `yolo`) and `--yes-always` / `--yes` (maps to `auto`)
3. `security-config.approvals.mode`
4. Default: `auto` (when neither `--yes-always` nor `--yes-always-commands` is specified)

#### `approvals.behavior` (string, default: `"block"`)

Controls what happens in `auto` mode when the command guard flags a shell command in an enabled category:

- **`block`** *(default)* — Hard-blocks the command with an error and never prompts.
- **`ask`** — Warns with the matched rule and reason, then asks for explicit user confirmation before running the command (similar to nah's delegate behavior).

#### `approvals.categories` (mapping of category to boolean, default: all `true`)

Enables or disables each of the five protection categories in `auto` mode:

- **`catastrophe`** — System/home/outside-workspace destructive deletes, disk/filesystem wipes, fork bombs, system halts, and destructive PowerShell/filesystem mutations.
- **`git`** — Destructive git operations such as `git reset --hard`, force pushes, history rewrites, and discarding uncommitted changes.
- **`remote`** — Secret exfiltration/uploads, lookalike hosts, and destructive cloud/infrastructure/database operations.
- **`containers`** — Destructive or privileged container and cluster operations (`docker`, `podman`, `kubectl`).
- **`compromise`** — Remote script execution (`curl | sh`, multi-command download-extract-execute chains, PowerShell `iwr | iex`), hidden/encoded payloads (`base64 -d`, `powershell -EncodedCommand`), shell profile/startup persistence, and credential reads.

Setting a category to `false` disables guard prompts for that category while keeping all other categories active.

### `allowed-domains` (array of strings, optional)

**Website Whitelisting** - This is the first security policy implemented in the security configuration system. It controls which domains can be accessed when URLs are detected:

A list of domains that are allowed to be accessed. When this property is set:

- **If empty or not provided**: All domains are allowed (default behavior)
- **If provided**: Only domains matching the list are allowed

Domain matching supports:
- **Exact matches**: `"github.com"` matches exactly `github.com`
- **Subdomain matches**: `"github.com"` also matches `api.github.com`, `docs.github.com`, etc.
- **Case-insensitive**: Matching is case-insensitive

### `mxc` (object, optional)

**Sandboxed Shell Execution** — Runs non-interactive `Shell` commands inside a [Microsoft Execution Container (MXC)](https://github.com/microsoft/mxc) instead of directly on the host. Disabled by default; when the section is absent or `enabled: false`, command execution is unchanged.

MXC uses a bring-your-own-policy model: cecli does not ship, derive, or modify a sandbox policy. You supply a container request (inline or as a JSON file) and cecli injects the command into it.

#### `mxc.enabled` (boolean, default: `false`)

Enables MXC wrapping. Executor detection and request loading only happen when this is `true`.

#### `mxc.executable` (string, optional)

Path to the executor binary. When omitted, cecli looks up the platform executor on `PATH`:

| Platform | Executor |
| --- | --- |
| Windows | `wxc-exec.exe` |
| Linux | `lxc-exec` |
| macOS | `mxc-exec-mac` |

#### `mxc.bootstrap` (boolean, default: `true`)

When the executor is not already on `PATH`, cecli downloads the platform binary from the official `@microsoft/mxc-sdk` npm archive into `~/.cecli/mxc/<arch>/` and verifies the registry's SHA-512 integrity. Node.js is not required. Set this to `false` to require a preinstalled executor.

Transient TLS or connection failures are retried automatically before setup is reported as failed.

#### `mxc.version` (string, optional)

npm package version to download, for example `"1.2.0"`. Defaults to the registry's current `latest` version. Ignored when an executor is already available.

#### `mxc.request` / `mxc.request_path`

Exactly one of these is required when `enabled` is `true`:

- `request` — an inline MXC container-request object.
- `request_path` — path to a JSON request file, resolved relative to the primary workspace root.

Supplying both is a configuration error and no command runs.

If setup fails (for example, while offline), cecli reports the error and does not run shell commands until an executor is available. Manual alternatives are to install MXC and put the executor on `PATH`, set `mxc.executable` to an existing binary, or extract the npm archive yourself into `~/.cecli/mxc`.

#### Example: policy file

```yaml
security-config:
  mxc:
    enabled: true
    request_path: .cecli/mxc-policy.json
```

`.cecli/mxc-policy.json`:

```json
{
  "version": "1.0.0",
  "containment": "bubblewrap",
  "filesystem": {
    "readwritePaths": ["{root}"],
    "readonlyPaths": ["/usr", "/lib", "/bin"]
  },
  "network": { "egress": { "default": "deny" } }
}
```

#### Example: inline request

```yaml
security-config:
  mxc:
    enabled: true
    request:
      version: "1.0.0"
      filesystem:
        readwritePaths: ["{root}"]
        readonlyPaths: ["/usr", "/lib", "/bin"]
      network:
        egress: { default: deny }
```

#### How commands are injected

- cecli sets `process.commandLine` so pipes, redirects, and `&&` keep working (`/bin/sh -c ...` on POSIX, `cmd.exe /s /c "..."` on Windows).
- `process.cwd` defaults to the primary workspace root when omitted.
- All other request fields are preserved, including `process.env`, `process.inheritDefaultEnv`, `process.timeout`, `filesystem`, and `network`.
- `{root}` in any string value is replaced with the primary workspace root. This is the only supported templating.
- If `--command-prefix` is configured, MXC wraps the prefixed command so the prefix also runs inside the container.

#### Filesystem gates for file tools

When the request includes a `filesystem` object, the same paths also gate the `ReadFile` and `WriteFile` tools:

- `readonlyPaths` and `readwritePaths` are readable.
- Only `readwritePaths` are writable.
- `deniedPaths` always deny access, even if the path also appears in another list.
- Paths outside every configured list are denied.

Paths are resolved relative to the primary workspace root, and symlinks are resolved before comparison. When `mxc` is disabled or the request has no `filesystem` object, these gates are inactive. Only `ReadFile` and `WriteFile` are checked at the tool layer; other in-process file tools are not gated.

#### Interactive commands

Commands that need a real TTY (`sudo`, editors, passphrase or credential prompts, and similar) bypass MXC and run on the host. cecli prints a notice when this happens.

#### Fail-closed behavior

When `mxc.enabled` is `true`, a missing executor, unreadable or invalid request file, missing `version`, or both `request` and `request_path` produces an error and the command does not run. Configuration is validated before the approval prompt, so you are not asked to approve a command that cannot execute.

#### Limitations

- Sandbox policies are not portable across operating systems; author one per platform.
- Windows wrapping uses `cmd.exe /s /c`, so PowerShell-specific syntax inside the command is not supported.
- The first run with `mxc` enabled needs network access to download the executor unless it is already on `PATH`, cached in `~/.cecli/mxc`, or set via `mxc.executable`. cecli adds no Python dependency.
- Automatic setup extracts only the executor binary. Non-default backends that require bundled helper daemons or libraries may need a full manual MXC installation.

### Example Configuration

```json
{
  "allowed-domains": [
    "github.com",
    "docs.python.org",
    "stackoverflow.com"
  ]
}
```

## How It Works

When cecli detects URLs in AI responses or user input, it checks the security configuration before offering to open them in a browser:

1. **URL analysis**: The domain is extracted from any detected URLs
2. **Policy enforcement**: The domain is checked against the configured `allowed-domains` list
3. **Access decision**:
   - If no `allowed-domains` are configured → All domains are allowed
   - If domain matches an allowed domain → URL access is permitted
   - If domain doesn't match any allowed domain → URL access is blocked

This provides a simple yet effective way to control which external websites can be accessed during development sessions.

## Configuration Examples

### Command Line Examples

Allow only GitHub domains:

```bash
cecli --security-config '{"allowed-domains": ["github.com"]}'
```

Allow multiple trusted domains:

```bash
cecli --security-config '{"allowed-domains": ["github.com", "docs.python.org", "pypi.org"]}'
```

### YAML Configuration File Examples

In `.cecli.conf.yml` or `~/.cecli.conf.yml`:

```yaml
# Restrict to GitHub and Python documentation
security-config:
  allowed-domains:
    - github.com
    - docs.python.org
    - pypi.org
```

More comprehensive configuration (customizing approval categories or switching to `manual` mode):

```yaml
# Complete configuration with security settings
model: claude-3-5-sonnet-20241022
security-config:
  allowed-domains:
    - github.com
    - gitlab.com
    - bitbucket.org
    - docs.python.org
    - stackoverflow.com
    - pypi.org
  approvals:
    mode: auto # auto (default), manual, or yolo
    behavior: block # block (default) or ask
    categories:
      catastrophe: true
      git: true
      remote: true
      containers: true
      compromise: true
```

To require manual confirmation for every action instead of the default `auto` mode:

```yaml
security-config:
  approvals:
    mode: manual
```

Or on the command line:

```bash
cecli --approval-mode manual
```

## Use Cases

### 1. Enterprise Security

In corporate environments where access to external resources needs to be controlled:

```yaml
security-config:
  allowed-domains:
    - internal-git.company.com
    - docs.internal.company.com
    - approved-external.com
```

### 2. Educational Settings

For classroom or training environments where you want to limit distractions:

```yaml
security-config:
  allowed-domains:
    - github.com
    - docs.python.org
    - w3schools.com
```

### 3. Personal Productivity

Limit access to only essential development resources:

```yaml
security-config:
  allowed-domains:
    - github.com
    - stackoverflow.com
    - pypi.org
    - npmjs.com
```

## Integration with Other Features

### Agent Mode Integration

When using Agent Mode, security configuration works alongside other security features:

```yaml
agent: true
agent-config:
  tools_excludelist: ["shell"]
security-config:
  allowed-domains:
    - github.com
```

`agent-config` also supports the same `approvals` object for per-agent overrides. It is layered over the global `security-config.approvals` policy, so an agent only needs to specify the keys it changes.

```yaml
security-config:
  approvals:
    mode: auto
    categories:
      remote: true

agent-config:
  # This agent never prompts or consults the command guard
  approvals:
    mode: yolo
```

### Custom Commands

Security configuration applies to all URL detection throughout cecli, including custom commands that might generate or process URLs.

## Best Practices

1. **Start with a permissive configuration**: Begin without restrictions and add domains as needed
2. **Use specific domains**: Prefer specific domains over wildcards for better security
3. **Regularly review**: Periodically review and update your allowed domains list
4. **Combine with other security measures**: Use security configuration alongside other cecli security features like tool restrictions in Agent Mode
5. **Test configuration**: Verify your configuration works as expected by testing with URLs from allowed and blocked domains

## Troubleshooting

### URLs Not Being Offered

If URLs are not being offered when expected:
1. Check that the domain is in your `allowed-domains` list
2. Verify the URL parsing is extracting the correct domain
3. Ensure the configuration is properly formatted as JSON/YAML

### Configuration Not Applied

If security configuration doesn't seem to be applied:
1. Check command line syntax for JSON escaping
2. Verify YAML indentation in configuration files
3. Ensure the `--security-config` argument is being passed correctly

## Future Extensibility

The security configuration system is designed to be extensible, with website whitelisting being just the first implemented security policy. The architecture supports adding additional security controls in future releases, such as:

- **File access controls**: Restrict which files or directories can be read/written
- **Network access controls**: Limit network connections to specific hosts or ports
- **Resource limits**: Set limits on memory, CPU, or other resource usage
- **Plugin security**: Control which plugins or extensions can be loaded

This modular approach allows cecli to implement a comprehensive security framework while maintaining backward compatibility with existing configurations.

## Related Documentation

- [Agent Mode Configuration](agent-mode.md) - For additional security controls in Agent Mode
- [Custom Commands](custom-commands.md) - For creating secure custom commands
- [Options Reference](options.md) - For complete configuration options

Security Configuration provides a simple yet effective way to control external resource access in cecli, helping to maintain security and focus during development sessions.