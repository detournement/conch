# Conch

A local-first AI shell for getting a command, working through a code change, or coordinating a team of agents. Use a local model or connect your own provider.

[Website](https://conch-site-gamma.vercel.app/) · [Current release: v1.6.0](https://github.com/detournement/conch/releases/tag/v1.6.0) · [Plugin directory](https://github.com/detournement/conch-plugins) · [Changelog](CHANGELOG.md)

## Install

**macOS, Linux or WSL2 · Python 3.9+ · no sudo**

```sh
curl -fsSL https://conch-site-gamma.vercel.app/install | CONCH_INSTALL_REF=v1.6.0 sh
```

The [installer](https://conch-site-gamma.vercel.app/install) verifies the release checksum, uses `uv`, `pipx` or a private virtual environment, and asks before upgrading an existing installation. Omit `CONCH_INSTALL_REF` for the latest `edge` commit. `conch-shell` v1.6.0 is distributed on GitHub, not PyPI.

[Install from source, update or roll back →](docs/INSTALL.md)

## First launch

Open a new terminal and run `conch setup`. Choose a Claude or ChatGPT subscription through its official CLI, an API provider, Ollama, or a compatible HTTP endpoint. Installation itself doesn't sign you in. **Local-first doesn't mean offline:** a cloud provider receives your requests.

```sh
conch-ask "find files larger than 100 MB"     # prints a suggestion; never runs it
conch "explain how this project starts"       # work on one request
conch                                        # start or resume an interactive session
```

Want just the command helper? [Install only the `conch-ask` launcher](https://conch-site-gamma.vercel.app/#conch-ask) or [run it with `uvx`](docs/SHELL.md#ask-mode). Read the suggestion, change the flags, and decide whether to run it.

## Inside a session

Start in your project directory. Conch asks before running shell commands by default. Check `/permissions` before changing that policy. Use `/help` to explore the rest.

| Goal | Try |
| --- | --- |
| Choose a model or opt into routing | `/models`, `/routing` |
| Branch a conversation or find a past decision | `/fork`, `/tree`, `/search --semantic QUERY` |
| Review remembered facts or correct a procedure | `/memory`, `/feedback` |
| Delegate work and inspect the result | `/agents`, `/agents help` |
| Start a [durable goal](docs/AUTOMATION.md#autonomous-goals-and-reconnects) with Edge | `/mission auto Draft a rollback checklist`, `/missions` |
| See which optional components are active | `/install` |

## How Conch 1.6 fits together

- **Shell.** The terminal, one-shot requests and `conch-ask` share provider settings. The interactive runtime manages tools, approvals, conversation history, scoped memory and specialist teams. No daemon or plugin is required.
- **Editors.** `conch acp` and `conch rpc` serve ACP v1 over JSON-RPC on stdio. They use a built-in HTTP provider and offer workspace file operations, not shell access. Edits require permission.
- **Edge.** Opt-in missions keep their plans and pending input across terminal exits, daemon restarts and provider disconnects. `/mission auto` starts in dry-run mode with human sign-off. [How recovery works](docs/AUTOMATION.md#when-connectivity-drops).
- **Fleet and Capture.** Delegate bounded tasks to trusted SSH workers or collect local evidence of repeated work. Enable each component separately.
- **Plugins.** API v1 supports providers, themes, context strategies and workflow integrations. Works and eBay are separate downloads, not part of the base distribution. eBay requires Works.

## Plugins

```sh
conch plugin browse             # search the public directory on demand
conch plugin browse listings    # filter the results
conch plugin list               # show local installs without going online
```

Browsing prints inspection commands pinned to an exact commit. Installing stages a snapshot without enabling it. **Native plugins run Python with your account's permissions.** Review the installed code and permissions before granting trust, then restart Conch.

[Install Works and eBay](docs/PLUGINS.md#works--install-works) · [Build a plugin](docs/PLUGINS.md#author-a-native-plugin) · [Submit a plugin for maintainer review](https://github.com/detournement/conch-plugins/blob/main/CONTRIBUTING.md)

## Guides

| Topic | Start here |
| --- | --- |
| Setup and recovery | [Installation and credentials](docs/INSTALL.md) · [Models and routing](docs/MODELS.md) · [Local models](docs/LOCAL-SUBAGENTS.md) |
| Everyday use | [Shell, editing and memory](docs/SHELL.md) · [Skills and teams](docs/TEAMS.md) · [Permissions and sandboxing](docs/SAFETY.md) |
| Extending Conch | [Plugin SDK and editor connections](docs/PLUGINS.md) · [Missions, Fleet and Capture](docs/AUTOMATION.md) · [eBay runbook](docs/EBAY-RUNBOOK.md) |
| Reference | [Settings and slash commands](docs/REFERENCE.md) · [Example config](config.example) · [Development](docs/DEVELOPMENT.md) · [Roadmap](PLAN.md) |

Built by [Thom Hallaran](https://github.com/detournement) · [MIT License](LICENSE)
