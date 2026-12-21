# How-to guides

Task-oriented steps for `ai-usage`. For a first run with no setup, see the [tutorial](tutorial.md). For option, field and error details, see the [reference](reference.md).

## Install ai-usage

```
make install
```

This links `~/.local/bin/ai-usage` to `ai_usage.py` and creates `~/.config/ai-usage/`. Check it:

```
ai-usage --help
```

If `~/.local/bin` is not on your `PATH`, add it. The install refuses to replace anything already at `~/.local/bin/ai-usage`; remove that file first if it is not a link to this copy.

## Report usage for a Claude account

1. Log in with Claude Code. The default login is stored in the macOS keychain as `Claude Code-credentials`.
2. Add the account to `~/.config/ai-usage/accounts.toml`:

   ```toml
   version = 1

   [accounts."claude:main"]
   secret = "Claude Code-credentials"
   ```

3. Run it:

   ```
   ai-usage --format text claude:main
   ```

For a second Claude account, log in to a separate folder so the login gets its own keychain item:

```
CLAUDE_CONFIG_DIR=~/.claude-second-account-usage claude auth login
```

Find the new item name in Keychain Access by searching for `Claude Code-credentials`; it ends in a hash. Add it as another account:

```toml
[accounts."claude:second"]
secret = "Claude Code-credentials-<hash>"
```

The long-lived token that some `claude` wrapper scripts inject does not work here. The usage endpoint needs the `user:profile` scope, which only a normal Claude Code login has.

## Refresh an expired Claude login

When a Claude row reads `claude login expired`, start Claude Code against that login and quit it. The login refreshes itself while it runs.

For the default login:

```
env -u CLAUDE_CODE_OAUTH_TOKEN claude
```

For a login kept in its own folder:

```
CLAUDE_CONFIG_DIR=~/.claude-second-account-usage claude
```

Run `ai-usage` again. Starting `claude` through a wrapper script that sets its own token does not refresh the login.

## Renew an expired login automatically

Give the account a `login` hook, a command that renews the login. When a report finds the login expired, it runs the hook once and reads the account again.

1. Write a script that renews the login. For a Claude login kept in its own folder:

   ```sh
   #!/bin/sh
   cd ~/.claude-second-account-usage || exit 1
   unset CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY
   export CLAUDE_CONFIG_DIR=~/.claude-second-account-usage
   if [ -t 0 ] && [ -t 1 ]; then
     exec claude
   fi
   exec claude -p ok
   ```

   Make it executable with `chmod +x`.

2. Add the script to the account as an argument list, with an absolute path:

   ```toml
   [accounts."claude:second"]
   secret = "Claude Code-credentials-<hash>"
   login = ["/Users/you/.config/ai-usage/claude-second-login.sh"]
   ```

3. Run `ai-usage claude:second` once the login has expired. The row shows the meters instead of the error.

The hook has no shell, so write each argument as its own string. It runs with its input closed and its output discarded, inside the `--timeout` deadline, so the script must not ask questions. To keep reports from running it, add `login_auto = false`.

If the hook fails or runs out of time, the row reads `claude login expired; run: ai-usage login claude:second`. Renew by hand, as in the next section.

## Ask before renewing a login

Use this when the login needs you, for example a browser sign-in, or when you want to decide each time.

1. Give the account a `login` hook and set `login_auto` to `"ask"`:

   ```toml
   [accounts."smig:default"]
   login = ["smig", "auth", "login"]
   login_auto = "ask"
   ```

2. Run `ai-usage smig:default` in a terminal. The report prints first, with the row `smig login expired; run: ai-usage login smig:default`, and then the command asks:

   ```
   Log in to smig:default now? [y/N] 
   ```

3. Answer `y`. The hook runs on your terminal, and when it exits `0` the account's block is printed again with fresh meters. Any other answer leaves the report as it was.

The question appears only for the text format and only when both input and output are terminals. A piped or JSON run prints the report and asks nothing.

## Renew an expired login by hand

Run the account's hook on your terminal:

```
ai-usage login claude:second
```

The hook runs with your terminal attached and no deadline, so it can ask for input. The command exits with the hook's status. It runs the hook even when the account has `login_auto = false`.

Put options before the word `login`:

```
ai-usage --accounts ~/accounts.toml login claude:second
```

## Report LiteLLM spend

1. Make the LiteLLM proxy answer on `127.0.0.1:4000` with the request signed for you, for example through a port forward that adds the virtual key. `ai-usage` sends no credential of its own.
2. Add an account with no keys:

   ```toml
   [accounts."litellm:default"]
   ```

3. Run it:

   ```
   ai-usage --format text litellm:default
   ```

If the row reads `litellm forward did not answer`, the forward is not running or its login has expired. Log in again and restart the forward.

## Report every account

```
ai-usage
```

With no spec, `ai-usage` reports every account in the accounts file, in file order, as one block per account, with a bar of what is left for each meter. A failed account is one red line that starts with `✗`. See the [reference](reference.md#text-output) for the layout.

To report only some accounts, name them:

```
ai-usage claude:main litellm:default
```

## Turn color off or keep it when piping

Color is on only when the output is a terminal. To turn it off in a terminal, set `NO_COLOR` or pass `--color never`:

```
NO_COLOR=1 ai-usage
ai-usage --color never
```

To keep color when the output is piped, for example into a pager that shows it:

```
ai-usage --color always | less -R
```

## Use the output in a script

Ask for JSON, because the default is the text report. Read one value with `jq`:

```
ai-usage --format json claude:main | jq -r '.results[0].meters[0].left_percent'
```

The exit status is `0` even when an account failed, so test `ok` in the output:

```
ai-usage --format json claude:main | jq -e '.results[0].ok'
```

## Add a provider

1. Create `providers/<name>.py` beside `ai_usage.py` with a `fetch(account)` function that returns a list of meters:

   ```python
   def fetch(account):
       return [{"name": "calls", "used": 120, "limit": 1000, "unit": "tokens"}]
   ```

2. Add an account for it to `accounts.toml`:

   ```toml
   [accounts."<name>:default"]
   ```

3. Run it:

   ```
   ai-usage --format text <name>:default
   ```

4. Raise an error with a one-line message when the source cannot be read. The message becomes the `error` of that account.
5. If the provider starts a child process, start it with `run_child` from `ai_usage` so it is bounded and cleaned up:

   ```python
   from ai_usage import ChildTimeout, run_child
   ```

The contract a provider must meet is in the [reference](reference.md#provider-contract). Add tests beside the others in `tests/test_providers.py`.

## Run the tests

```
make test
make test PYTHON=/opt/homebrew/bin/python3.11
```

Tests that call real services are skipped unless you set `AI_USAGE_LIVE=1`:

```
AI_USAGE_LIVE=1 PYTHONPATH=. python3 -m unittest discover -s tests -k test_live_claude_accounts
AI_USAGE_LIVE=1 PYTHONPATH=. python3 -m unittest discover -s tests -k test_live_litellm_key
```

`AI_USAGE_SLOW=1 make test` also runs the test that waits out the default 20 second timeout on a hung provider.
