---
parent: Connecting to LLMs
nav_order: 750
---

# TrustedRouter

Cecli can connect to [models served by TrustedRouter](https://trustedrouter.com/models). You'll need a [TrustedRouter API key](https://trustedrouter.com/console/api-keys).

First, install cecli:

```bash
uv tool install cecli-dev
```

Then configure your API key:

```
export TRUSTEDROUTER_API_KEY=<key> # Mac/Linux
setx   TRUSTEDROUTER_API_KEY <key> # Windows, restart shell after setx
```

Start working with cecli and TrustedRouter on your codebase:

```bash
# Change directory into your codebase
cd /to/your/project

# Use any TrustedRouter model
cecli --model trustedrouter/<provider>/<model>

# List models available from TrustedRouter
cecli --list-models trustedrouter/
```
