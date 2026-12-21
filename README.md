<p align="center">
  <img src="assets/logo.svg" alt="ai-usage" width="420">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11 or later">
  <img src="https://img.shields.io/badge/platform-macOS-000000?logo=apple&logoColor=white" alt="macOS">
  <img src="https://img.shields.io/badge/dependencies-none-3fb950" alt="No dependencies">
  <img src="https://img.shields.io/badge/output-text%20%7C%20json-8957e5" alt="Text or JSON output">
</p>

# ai-usage

Prints how much of each AI account's allowance is used, as a colored text report or as one indented JSON object. It reads usage for `provider:account` specs, one provider file per source, and shows the same fields for all of them so accounts can be compared.

```
ai-usage
```

```
claude:main
  extra usage  █░░░░░░░░░░░░░░░░░░░   5% left  $3,780.72 of $4,000.00

claude:secondary
  5-hour       ███████████████░░░░░  74% left  26% used                resets in 3h 12m

litellm:default
  spend        no limit                        $5.21
```

In a terminal the bars are green, yellow or red by how much is left; `NO_COLOR` or `--color never` turns that off.

With no spec, `ai-usage` reports every account in the accounts file. The default output is the text report; `--format json` prints the same entries as indented JSON, which is what a program should ask for.

## Install

```
make install
```

Links `~/.local/bin/ai-usage` to `ai_usage.py` and creates `~/.config/ai-usage/`. Python 3.11 or later on macOS, standard library only.

Accounts are listed in `~/.config/ai-usage/accounts.toml`; see the how-to guides to set them up.

An account's optional `login` key names a command that renews its login. `ai-usage` runs it when a report finds the login expired, and `ai-usage login SPEC` runs it on your terminal. With `login_auto = false` a report never runs it, and with `login_auto = "ask"` it asks on a terminal after the report. The command comes from the accounts file and runs with your keychain access and your files, so treat that file like a shell startup script.

## Documentation

| Document | Read it to |
| --- | --- |
| [Tutorial](docs/tutorial.md) | Run `ai-usage` for the first time, with no credentials. |
| [How-to guides](docs/how-to.md) | Set up Claude and LiteLLM accounts, refresh or auto-renew a login, write a provider, run the tests. |
| [Reference](docs/reference.md) | Look up options, exit codes, the accounts file, the output fields, every provider and every error. |
| [Explanation](docs/explanation.md) | Understand why the tool is built as it is: secrets, deadlines, the shared meter shape. |

## Tests

```
make test
```

## License

[MIT](LICENSE)
