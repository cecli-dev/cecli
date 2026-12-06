---
parent: Configuration
nav_order: 15
description: Security configuration for controlling access to external resources and implementing security policies.
---
# Security Configuration

Security Configuration in cecli provides a framework for controlling access to external resources and protecting shell command execution with deterministic approval policies.

## Overview

The security configuration system currently includes two security policies under `security-config`:

1. **Command Approvals (`approvals`)** — Controls confirmation behavior and guards shell command execution across five risk categories (`catastrophe`, `git`, `remote`, `containers`, `compromise`). By default, cecli runs in **`auto`** mode with all five categories enabled when neither `--yes-always` nor `--yes-always-commands` (`--yolo`) is specified.
2. **Website Whitelisting (`allowed-domains`)** — Controls which domains can be accessed when URLs are detected in AI responses or user input.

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