---
parent: Configuration
nav_order: 15
description: How to configure cecli with a YAML config file.
---

# YAML Config File

Most of cecli's options can be set in an `.cecli.conf.yml` file. cecli will look for a this file in these locations:

- Your home directory.
- The root of your git repo.
- The current directory.

If the files above exist, they will be loaded in that order. Files loaded last will take priority.

Two additional `creator.yml` files are loaded after every `.cecli.conf.yml` file: the global `~/.cecli/creator.yml` and the project-local `<git_root>/.cecli/creator.yml`. They are written by [creator mode](creator.html) on your behalf, not by hand, and they have the highest config-file precedence. See the `creator.yml` section below.

You can also specify the `--config <filename>` parameter, which will only load the one config file.

> **Tip:**
> See the [API key configuration docs](api-keys.html) for information on how to configure and store your API keys.

## A note on lists

Lists of values can be specified either as a bulleted list:

## Merge Precedence

Cecli reads three kinds of YAML config files, with different merge behaviors:

| Config File | Merge Behavior | Array Fields |
|-------------|----------------|--------------|
| `.cecli/conf.yml` | Shallow merge (later values replace earlier) | All fields |
| `.cecli.conf.yml` | Deep merge (and arrays are concatenated with deduplication) | Array fields only |
| `creator.yml` | Deep merge, applied last (global first, then local) | Array fields only |

### creator.yml files

The creator sub-agent persists extensions and configuration into two machine-managed files:

- `~/.cecli/creator.yml` — global extensions and settings.
- `<git_root>/.cecli/creator.yml` — project-local extensions and settings; wins over the global file.

Both files are deep-merged **last** among config files, so they have the highest config-file precedence. Command-line switches and environment variables still win. Do not hand-edit them directly: [creator mode](creator.html) writes the backing extension files, records the required entries, and reloads the affected extensions.

Keys nested inside `agent-config` (for example `skills_paths`, `skills_includelist`, `tools_paths`, `tools_includelist`, `servers_includelist`, and `servers_excludelist`) merge like the same arrays in other config files: values are concatenated and deduplicated, with the project-local `creator.yml` entries last.

A `creator.yml` may also contain a top-level `agents:` map with per-agent overrides and dynamic `creator:<name>` definitions. It is not a command-line option, and it is read **only** from the two `creator.yml` files (global first, project-local on top) when sub-agents spawn; an `agents:` key in `.cecli.conf.yml` or `.cecli/conf.yml` is ignored. `apply_to` scopes which agents' config references an entry, not the extension's physical location: shared backing files and top-level hook/server definitions can still be discovered or loaded by unfiltered agents. See [Creator Mode](creator.html) for the `agents:` shape and `apply_to` semantics.

### How deep merge works

When you have multiple `.cecli.conf.yml` files (e.g., in your home directory and git root), array fields are **concatenated** rather than replaced. Duplicate values are automatically removed, and the order of entries is preserved (earlier config files keep their position).

```yaml
# ~/.cecli.conf.yml
read:
  - ~/.cecli/rules/global.txt

# project/.cecli.conf.yml
read:
  - ./project-rules.txt

# Result: ["~/.cecli/rules/global.txt", "./project-rules.txt"]
```

### Array fields that support deep merge

The following **top-level** array fields are deep-merged:

- `rules` - Rules files to load
- `file` - Files to edit
- `read` - Read-only files
- `mcp-servers-files` - MCP server configuration files
- `set-env` - Environment variables
- `api-key` - API keys
- `alias` - Model aliases
- `exempt-paths` - Exempt paths
- `lint-cmd` - Lint commands

The following **nested** array fields (inside `agent-config`) are also deep-merged:

- `skills_paths` - Directories to search for skills
- `skills_includelist` - Skills to include (whitelist)
- `skills_excludelist` - Skills to exclude (blacklist)
- `skills_init` - Skills to load on startup
- `subagent_paths` - Directories for sub-agent definitions
- `tools_paths` - Directories for tools
- `tools_includelist` - Tools to include
- `tools_excludelist` - Tools to exclude
- `servers_includelist` - MCP servers to include
- `servers_excludelist` - MCP servers to exclude
- `allowed_commands` - Allowed shell commands

### JSON/YAML string fields

The following fields are stored as JSON/YAML strings but are **internally deep-merged** at the dict/list level:

- `agent-config` - Agent configuration
- `mcp-servers` - MCP server definitions
- `hooks` - Hook configurations
- `model-providers` - Model provider configurations
- `decisions` - Decision endpoint configuration (System One or OpenAI Decisions)
- `security-config` - Security settings
- `retries` - Retry configuration
- `custom` - Custom configurations
- `tui-config` - TUI configuration
- `browser` - Browser automation settings

### Examples

#### Adding skills directories

```yaml
# ~/.cecli.conf.yml
agent-config: '{"skills_paths": [".cecli/skills"]}'

# project/.cecli.conf.yml
agent-config: '{"skills_paths": ["./project-skills"]}'

# Result: skills_paths contains both ".cecli/skills" and "./project-skills"
```

#### Extending allowed commands

```yaml
# ~/.cecli.conf.yml
allowed-commands:
  - git
  - npm

# project/.cecli.conf.yml
allowed-commands:
  - docker
  - git

# Result: ["git", "npm", "docker"] (git appears only once, order preserved)
```

#### Adding lint commands

```yaml
# ~/.cecli.conf.yml
lint-cmd:
  - python: flake8

# project/.cecli.conf.yml
lint-cmd:
  - javascript: eslint

# Result: Both lint commands are active
```

### Deduplication

Entries are deduplicated based on value equality. For primitive values (strings, numbers), equality is checked with `==`. For dicts, `json.dumps` comparison is used. The first occurrence of a value is preserved, ensuring consistent ordering.

```yaml
# config1
skills-includelist:
  - skill-a
  - skill-b

# config2
skills-includelist:
  - skill-b
  - skill-c

# Result: ["skill-a", "skill-b", "skill-c"] (skill-b not duplicated)
```

```
read:
  - CONVENTIONS.md
  - anotherfile.txt
  - thirdfile.py
```

Or lists can be specified using commas and square brackets:

```
read: [CONVENTIONS.md, anotherfile.txt, thirdfile.py]
```

## Sample YAML config file

Below is a sample of the YAML config file, which you can also [download from GitHub](https://github.com/cecli-dev/cecli/blob/main/cecli/website/assets/sample.cecli.conf.yml).

```
##########################################################
# Sample .cecli.conf.yml
# This file lists *all* the valid configuration entries.
# Place in your home dir, or at the root of your git repo.
##########################################################

# Note: You can only put OpenAI and Anthropic API keys in the YAML
# config file. Keys for all APIs can be stored in a .env file
# https://cecli.dev/docs/config/dotenv.html

##########
# options:

## show this help message and exit
#help: xxx

#############
# Main model:

## Specify the model to use for the main chat
#model: xxx

########################
# API Keys and settings:

## Specify the OpenAI API key
#openai-api-key: xxx

## Specify the Anthropic API key
#anthropic-api-key: xxx

## Specify the api base url
#openai-api-base: xxx

## (deprecated, use --set-env OPENAI_API_TYPE=<value>)
#openai-api-type: xxx

## (deprecated, use --set-env OPENAI_API_VERSION=<value>)
#openai-api-version: xxx

## (deprecated, use --set-env OPENAI_API_DEPLOYMENT_ID=<value>)
#openai-api-deployment-id: xxx

## (deprecated, use --set-env OPENAI_ORGANIZATION=<value>)
#openai-organization-id: xxx

## Set an environment variable (to control API settings, can be used multiple times)
#set-env: xxx
## Specify multiple values like this:
#set-env:
#  - xxx
#  - yyy
#  - zzz

## Set an API key for a provider (eg: --api-key provider=<key> sets PROVIDER_API_KEY=<key>)
#api-key: xxx
## Specify multiple values like this:
#api-key:
#  - xxx
#  - yyy
#  - zzz

#################
# Model settings:

## List known models which match the (partial) MODEL name
#list-models: xxx

## Specify a file with cecli model settings for unknown models
#model-settings-file: .cecli.model.settings.yml

## Specify a file with context window and costs for unknown models
#model-metadata-file: .cecli.model.metadata.json

## Add a model alias (can be used multiple times)
#alias: xxx
## Specify multiple values like this:
#alias:
#  - xxx
#  - yyy
#  - zzz

## Set the reasoning_effort API parameter (default: not set)
#reasoning-effort: xxx

## Set the thinking token budget for models that support it. Use 0 to disable. (default: not set)
#thinking-tokens: xxx

## Verify the SSL cert when connecting to models (default: True)
#verify-ssl: true

## Timeout in seconds for API calls (default: None)
#timeout: xxx

## Specify what edit format the LLM should use (default: agent)
#edit-format: xxx

## Use architect edit format for the main chat
#architect: false

## Enable/disable automatic acceptance of architect changes (default: True)
#auto-accept-architect: true

## Specify the model to use for commit messages and chat history summarization (default depends on --model)
#weak-model: xxx

## Specify the model to use for editor tasks (default depends on --model)
#editor-model: xxx

## Specify the edit format for the editor model (default: depends on editor model)
#editor-edit-format: xxx

## Only work with models that have meta-data available (default: True)
#show-model-warnings: true

## Check if model accepts settings like reasoning_effort/thinking_tokens (default: True)
#check-model-accepts-settings: true

## Soft limit on tokens for chat history, after which summarization begins. If unspecified, defaults to the model's max_chat_history_tokens.
#max-chat-history-tokens: xxx

######################
# Context Compaction:

## Enable automatic compaction of chat history to conserve tokens (default: False)
#enable-context-compaction: false

## The maximum number of tokens in the conversation before context compaction is triggered. (default: 80% of model's context window)
#context-compaction-max-tokens: xxx

## The target maximum number of tokens for the generated summary. (default: 4096)
#context-compaction-summary-tokens: 4096

#################
# Cache settings:

## Enable caching of prompts (default: False)
#cache-prompts: false

## Number of times to ping at 5min intervals to keep prompt cache warm (default: 0)
#cache-keepalive-pings: false

###################
# Repomap settings:

## Suggested number of tokens to use for repo map, use 0 to disable
#map-tokens: xxx

## Control how often the repo map is refreshed. Options: auto, always, files, manual (default: auto)
#map-refresh: auto

## Multiplier for map tokens when no files are specified (default: 2)
#map-multiplier-no-files: true

################
# History Files:

## Specify the chat input history file (default: .cecli.input.history)
#input-history-file: .cecli.input.history

## Specify the chat history file (default: .cecli.dev.history.md)
#chat-history-file: .cecli.dev.history.md

## Restore the previous chat history messages (default: False)
#restore-chat-history: false

## Log the conversation with the LLM to this file (for example, .cecli.llm.history)
#llm-history-file: xxx

##################
# Output settings:

## Use colors suitable for a dark terminal background (default: False)
#dark-mode: false

## Use colors suitable for a light terminal background (default: False)
#light-mode: false

## Enable/disable pretty, colorized output (default: True)
#pretty: true

## Enable/disable streaming responses (default: True)
#stream: true

## Enable/disable the spinner while waiting for LLM responses (default: True)
#spinner: true

## Set the color for user input (default: #00cc00)
#user-input-color: "#00cc00"

## Set the color for tool output (default: None)
#tool-output-color: "xxx"

## Set the color for tool error messages (default: #FF2222)
#tool-error-color: "#FF2222"

## Set the color for tool warning messages (default: #FFA500)
#tool-warning-color: "#FFA500"

## Set the color for assistant output (default: #0088ff)
#assistant-output-color: "#0088ff"

## Set the color for the completion menu (default: terminal's default text color)
#completion-menu-color: "xxx"

## Set the background color for the completion menu (default: terminal's default background color)
#completion-menu-bg-color: "xxx"

## Set the color for the current item in the completion menu (default: terminal's default background color)
#completion-menu-current-color: "xxx"

## Set the background color for the current item in the completion menu (default: terminal's default text color)
#completion-menu-current-bg-color: "xxx"

## Set the markdown code theme (default: default, other options include monokai, solarized-dark, solarized-light, or a Pygments builtin style, see https://pygments.org/styles for available themes)
#code-theme: default

## Show diffs when committing changes (default: False)
#show-diffs: false

###############
# Git settings:

## Enable/disable looking for a git repo (default: True)
#git: true

## Enable/disable adding .cecli* to .gitignore (default: True)
#gitignore: true

## Enable/disable the addition of files listed in .gitignore to cecli's editing scope.
#add-gitignore-files: false

## Specify the cecli ignore file (default: .cecli.ignore in git root)
#cecli-ignore: .cecli.ignore

## Only consider files in the current subtree of the git repository
#subtree-only: false

## Enable/disable auto commit of LLM changes (default: True)
#auto-commits: true

## Enable/disable commits when repo is found dirty (default: True)
#dirty-commits: true

## Attribute cecli code changes in the git author name (default: True). If explicitly set to True, overrides --attribute-co-authored-by precedence.
#attribute-author: xxx

## Attribute cecli commits in the git committer name (default: True). If explicitly set to True, overrides --attribute-co-authored-by precedence for cecli edits.
#attribute-committer: xxx

## Prefix commit messages with 'cecli: ' if cecli authored the changes (default: False)
#attribute-commit-message-author: false

## Prefix all commit messages with 'cecli: ' (default: False)
#attribute-commit-message-committer: false

## Attribute cecli edits using the Co-authored-by trailer in the commit message (default: True). If True, this takes precedence over default --attribute-author and --attribute-committer behavior unless they are explicitly set to True.
#attribute-co-authored-by: true

## Enable/disable git pre-commit hooks with --no-verify (default: False)
#git-commit-verify: false

## Commit all pending changes with a suitable commit message, then exit
#commit: false

## Specify a custom prompt for generating commit messages
#commit-prompt: xxx

## Perform a dry run without modifying files (default: False)
#dry-run: false

## Skip the sanity check for the git repository (default: False)
#skip-sanity-check-repo: false

## Enable/disable watching files for ai coding comments (default: False)
#watch-files: false

########################
# Fixing and committing:

## Lint and fix provided files, or dirty files if none provided
#lint: false

## Specify lint commands to run for different languages, eg: "python: flake8 --select=..." (can be used multiple times)
#lint-cmd: xxx
## Specify multiple values like this:
#lint-cmd:
#  - xxx
#  - yyy
#  - zzz

## Enable/disable automatic linting after changes (default: True)
#auto-lint: true

## Specify command to run tests
#test-cmd: xxx

## Enable/disable automatic testing after changes (default: False)
#auto-test: false

## Run tests, fix problems found and then exit
#test: false

############
# Analytics:

## Enable/disable analytics for current session (default: random)
#analytics: xxx

## Specify a file to log analytics events
#analytics-log: xxx

## Permanently disable analytics
#analytics-disable: false

## Send analytics to custom PostHog instance
#analytics-posthog-host: xxx

## Send analytics to custom PostHog project
#analytics-posthog-project-api-key: xxx

############
# Upgrading:

## Check for updates and return status in the exit code
#just-check-update: false

## Check for new cecli versions on launch
#check-update: true

## Show release notes on first run of new version (default: None, ask user)
#show-release-notes: xxx

## Install the latest version from the main branch
#install-main-branch: false

## Upgrade cecli to the latest version from PyPI
#upgrade: false

## Show the version number and exit
#version: xxx

########
# Modes:

## Specify a single message to send the LLM, process reply then exit (disables chat mode)
#message: xxx

## Specify a file containing the message to send the LLM, process reply, then exit (disables chat mode)
#message-file: xxx

## Enable automatic copy/paste of chat between cecli and web UI (default: False)
#copy-paste: false

## Apply the changes from the given file instead of running the chat (debug)
#apply: xxx

## Apply clipboard contents as edits using the main model's editor format
#apply-clipboard-edits: false

## Do all startup activities then exit before accepting user input (debug)
#exit: false

## Print the repo map and exit (debug)
#show-repo-map: false

## Print the system prompts and exit (debug)
#show-prompts: false

#################
# Voice settings:

## Audio format for voice recording (default: wav). webm and mp3 require ffmpeg
#voice-format: wav

## Specify the language for voice using ISO 639-1 code (default: auto)
#voice-language: en

## Specify the input device name for voice recording
#voice-input-device: xxx

################
# Browser Settings:

## Specify browser-harness configuration as a JSON/YAML string or file path
#browser: xxx

#################
# Other settings:

## specify a file to edit (can be used multiple times)
#file: xxx
## Specify multiple values like this:
#file:
#  - xxx
#  - yyy
#  - zzz

## specify a read-only file (can be used multiple times)
#read: xxx
## Specify multiple values like this:
#read:
#  - xxx
#  - yyy
#  - zzz

## Use VI editing mode in the terminal (default: False)
#vim: false

## Specify the language to use in the chat (default: None, uses system settings)
#chat-language: xxx

## Specify the language to use in the commit message (default: None, user language)
#commit-language: xxx

## Always say yes to every confirmation
#yes-always: false

## Enable verbose output
#verbose: false

## Load and execute /commands from a file on launch
#load: xxx

## Specify the encoding for input and output (default: utf-8)
#encoding: utf-8

## Line endings to use when writing files (default: platform)
#line-endings: platform

## Specify the config file (default: search for .cecli.conf.yml in git root, cwd or home directory)
#config: xxx

## Specify the .env file to load (default: .env in git root)
#env-file: .env

## Enable/disable suggesting shell commands (default: True)
#suggest-shell-commands: true

## Enable/disable fancy input with history and completion (default: True)
#fancy-input: true

## Enable/disable multi-line input mode with Meta-Enter to submit (default: False)
#multiline: false

## Enable/disable terminal bell notifications when LLM responses are ready (default: False)
#notifications: false

## Specify a command to run for notifications instead of the terminal bell. If not specified, a default command for your OS may be used.
#notifications-command: xxx

## Enable/disable detection and offering to add URLs to chat (default: True)
#detect-urls: true

## Specify which editor to use for the /editor command
#editor: xxx

## Print shell completion script for the specified SHELL and exit. Supported shells: bash, tcsh, zsh. Example: cecli --shell-completions bash
#shell-completions: xxx

```
