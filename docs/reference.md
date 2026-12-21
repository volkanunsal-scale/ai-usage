# Reference

Technical facts about `ai-usage`. For steps, see the [how-to guides](how-to.md). For a first run, see the [tutorial](tutorial.md). For the reasons behind the design, see the [explanation](explanation.md).

## Command line

```
ai-usage [--accounts PATH] [--providers DIR] [--timeout SECONDS] [--format json|text] [--color auto|always|never] [SPEC ...]
```

Prints one report for the given specs, in argument order. With no spec, prints one report for every account in the accounts file, in file order.

### Options

| Option | Value | Default | Effect |
| --- | --- | --- | --- |
| `--accounts` | path | `~/.config/ai-usage/accounts.toml` | The accounts file. A missing file counts as an empty one. |
| `--providers` | directory | `providers` beside the real path of `ai_usage.py` | Where provider files are loaded from. |
| `--timeout` | seconds | `20` | One deadline shared by every spec. Must be a finite number above 0. |
| `--format` | `json` or `text` | `text` | Output format. |
| `--color` | `auto`, `always` or `never` | `auto` | Color in text output. `auto` turns it on when stdout is a terminal, `NO_COLOR` is not set and `TERM` is not `dumb`. |
| `-h`, `--help` | | | Print usage and exit. |

Option names are not abbreviated: `--form` is an error.

### Login command

```
ai-usage [--accounts PATH] login SPEC
```

Runs the `login` hook of one account, with the command's own stdin, stdout and stderr and no deadline. The command exits with the hook's status. A hook ended by a signal gives `128` plus the signal number. `login_auto = false` does not stop this command. The command reads no keychain item.

Options go before the word `login`: `ai-usage login --accounts PATH SPEC` is a bad command line.

| Exit | Stderr line | Cause |
| --- | --- | --- |
| `2` | `ai-usage: login takes exactly one provider:account spec` | No spec, or more than one. |
| `2` | `ai-usage: not a provider:account spec` | The argument is not a valid spec. |
| `2` | `ai-usage: unknown account: <spec>` | The spec is not in the accounts file. |
| `2` | `ai-usage: <spec> has no login hook` | The account has no `login` key. |
| `1` | `ai-usage: cannot start the login hook for <spec>` | The hook's program could not be started. |

An unreadable accounts file exits `2` as for a report.

### Spec

A spec names one account as `provider:account`.

- `provider`: starts with a lowercase letter, then lowercase letters, digits or `-`.
- `account`: one or more letters, digits, `.`, `_` or `-`.

The provider part selects the file `<providers dir>/<provider>.py`.

Without a spec on the command line, the specs are the keys of the accounts file. The command stops with exit code `2` when the accounts file has no accounts (`ai-usage: no accounts in <path>`) or when a key is not a valid spec (`ai-usage: accounts file <path>: not a provider:account spec: '<key>'`).

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The report was printed. Failed specs are entries in the report and do not change the status. |
| `1` | The command could not start its process group, could not write its output, or hit an unexpected error. |
| `2` | A bad command line (`--timeout` out of range, a malformed spec, an unknown option, `--format` value or `--color` value), an unreadable accounts file, or no spec given while the accounts file has no usable accounts. Nothing is printed to stdout. |
| `130` | Interrupted by SIGINT. |
| `143` | Terminated by SIGTERM. |

A bad command line prints a usage message to stderr. An unreadable accounts file prints `ai-usage: accounts file <path>: <reason>` to stderr.

## Accounts file

Default path `~/.config/ai-usage/accounts.toml`. TOML, UTF-8.

```toml
version = 1

[accounts."claude:main"]
secret = "Claude Code-credentials"

[accounts."agy:default"]
```

| Key | Where | Type | Meaning |
| --- | --- | --- | --- |
| `version` | top level | integer | Written as `1`. Not checked. |
| `accounts` | top level | table | One sub-table per spec. |
| `secret` | an account | non-empty string | Name of the macOS keychain item that holds the credential. Replaced by the password in the table the provider receives. |
| `login` | an account | non-empty list of non-empty strings | The login hook as an argument list, run without a shell. No string may contain a NUL character. Passed to the provider unchanged. |
| `login_auto` | an account | boolean or the string `"ask"` | `false` stops reports from running the hook. `"ask"` stops reports from running it and asks first on a terminal, see [Login question](#login-question). Default `true`. Passed to the provider unchanged. |
| any other key | an account | any | Passed to the provider unchanged. |

An account that is not in the file fails with `unknown account: <spec>`.

Accounts file errors: `cannot read the file`, `the file is not valid UTF-8`, the TOML parser's message, `accounts must be a table`, `an account entry must be a table`, `secret must be a non-empty string`, `login must be a non-empty list of non-empty strings`, `login_auto must be true, false or "ask"`.

### Login hook in a report

When a provider raises `LoginExpired` for an account that has a `login` key and `login_auto` is not `false` or `"ask"`, the report runs the hook once for that spec, inside the `--timeout` deadline. The hook runs with stdin closed and its output discarded, in the command's private process group. When the hook exits `0` in time, the account is read again and the provider runs once more. An account with `secret` reads its keychain item again first and never reuses the old password.

| Result | Entry `error` |
| --- | --- |
| The retry succeeds | The meters, as for any entry. |
| The retry raises `LoginExpired` again, or the hook fails, cannot start, or does not finish in time | The provider's message followed by `; run: ai-usage login <spec>`. |
| The hook exits `0` and no time is left to retry | `timeout` |
| The retry raises any other error | That error, without the suffix. |
| `login_auto = false` or `"ask"`, with a `login` key | The provider's message followed by `; run: ai-usage login <spec>`. |
| No `login` key | The provider's message, unchanged. |

Specs that repeat in one command share one hook run. Hooks of different accounts run at the same time.

### Login question

An account with `login_auto = "ask"` and a `login` key runs no hook during the report. After the text report is written, the command asks about each such account whose entry ended with `; run: ai-usage login <spec>`, in report order, once per distinct spec:

```
Log in to <spec> now? [y/N] 
```

The command asks only when the format is `text`, both standard input and standard output are terminals, and the command is in the foreground job of its terminal. It asks after every report child has been stopped.

| Answer | Effect |
| --- | --- |
| `y` or `yes`, in any letter case | Runs the account's hook on the terminal, with no deadline. |
| Any other line, including a blank one | Skips that account. |
| End of input | Skips that account and every account after it. |

When the hook exits `0`, the command reads that account again in a new `ai-usage` process and prints its block as the report would. The process receives a pipe through a hidden `--fetch-fd` option. It accepts the option only when the descriptor is 3 or higher and is a write-only pipe, standard input, output and error are not pipes, and exactly one valid spec is given. Otherwise it writes `ai-usage: --fetch-fd needs a write-only pipe the caller opened and one provider:account spec` to standard error and exits 2, before it reads the accounts file. The wait for the answer ends at `--timeout` plus 5 seconds. A hook that exits non-zero prints nothing and the account is not read again. When the question cannot be asked, the hook cannot start, or the second read fails, the command prints one of these lines and goes on:

| Line | Cause |
| --- | --- |
| `ai-usage: cannot ask about <spec>` | The question could not be written or the answer could not be read. |
| `ai-usage: cannot start the login hook for <spec>` | The hook could not be started. |
| `ai-usage: cannot read <spec> again` | The second read failed, timed out, or returned an answer that did not pass the checks. |

The exit status does not depend on the answers.

## Output

### JSON output

Indented two spaces, one trailing newline.

```json
{
  "results": [
    {
      "spec": "claude:work",
      "ok": true,
      "meters": [
        {
          "name": "5-hour",
          "used": 26,
          "limit": 100,
          "unit": "percent",
          "resets_at": "2026-12-20T03:00:00Z",
          "left_percent": 74
        }
      ]
    },
    {
      "spec": "agy:default",
      "ok": false,
      "error": "Error: no quota summary is available for this account"
    }
  ]
}
```

#### Entry

| Field | Type | Present | Meaning |
| --- | --- | --- | --- |
| `spec` | string | always | The spec as given. |
| `ok` | boolean | always | `true` when the provider returned meters. |
| `meters` | list | `ok` is `true` | Zero or more meters. |
| `error` | string | `ok` is `false` | One line. |

#### Meter

| Field | Type | Meaning |
| --- | --- | --- |
| `name` | non-empty string | Label of the meter. |
| `used` | number | Amount used. Finite, not boolean. |
| `limit` | number or `null` | Allowance. Finite, not negative. For `percent` it is exactly `100`. |
| `unit` | string | `percent`, `usd` or `tokens`. |
| `resets_at` | string or `null` | An ISO 8601 timestamp that `datetime.fromisoformat` accepts. |
| `left_percent` | integer or `null` | The unused share of `limit`, computed by `ai-usage`. |

`left_percent` is `null` when `limit` is `null` or `0`. It is `0` when `used` is at least `limit` and `100` when `used` is `0` or less. Otherwise it is `(1 - used / limit) * 100` rounded half up to a whole number.

A provider that returns a meter breaking these rules fails its entry with `invalid meter from provider`.

### Text output

`--format text` prints one block per spec, in report order. Blocks are separated by one blank line, each line has no trailing spaces, and the output ends with a newline.

```
claude:work
  extra usage  █░░░░░░░░░░░░░░░░░░░   5% left  $3,780.72 of $4,000.00

claude:work
  5-hour       ███████████████░░░░░  74% left  26% used                resets in 3h 12m

litellm:default
  spend        no limit                        $5.21

agy:default
  ✗ Error: no quota summary is available for this account
```

A block is the spec on its own line, then one line per meter, or one line for the outcome of the spec.

Meter line, left to right:

| Cell | Content |
| --- | --- |
| Name | `name` of the meter, padded to the longest name in the whole output. |
| Gauge | A bar of 20 characters and a label right-aligned in 9 characters, or `no limit` when `left_percent` is `null`. |
| Amount | The used amount, padded to the longest amount in the whole output. |
| Reset | `resets in ...`, left out when `resets_at` is `null`. |

Gauge:

- The bar has `left_percent * 20 / 100` filled characters (`█`), rounded half up, and the rest empty (`░`).
- The label is `<left_percent>% left`.

Amount text:

| Case | Text |
| --- | --- |
| `unit` is `percent` | the used amount, then ` used`: `82% used` |
| `limit` is `null` | the used amount: `$5.21` |
| otherwise | the used amount, ` of `, the limit: `$1,300.21 of $5,000.00` |

Reset text, from `resets_at` and the current time:

| Time left | Text |
| --- | --- |
| 1 day or more | `resets in 2d 2h` |
| 1 hour or more | `resets in 1h 40m` |
| under 1 hour | `resets in 42m`, at least `1m` |
| not in the future | `resets now` |
| not an ISO 8601 timestamp | `resets <value>` |

A timestamp without a time zone is read as UTC.

Outcome lines:

| Spec outcome | Line |
| --- | --- |
| Failed | `✗ <error>` |
| No meters | `– no meters` |

Amount formats:

| Unit | Format | Examples |
| --- | --- | --- |
| `percent` | the number, then `%` | `62%`, `62.5%` |
| `usd` | `$`, thousands separators, two decimals | `$12.00`, `$1,294.17` |
| `tokens` | thousands separators; two decimals only when not a whole number | `1,500,000`, `0.50` |

Every character that is not printable is shown as `?`. This includes control characters, line breaks and bidirectional marks.

#### Color

With color on, the text carries ANSI escape codes. With color off it carries none.

| Part | Style |
| --- | --- |
| Spec | bold |
| Bar and label, `left_percent` 50 or more | green |
| Bar and label, `left_percent` 20 to 49 | yellow |
| Bar and label, `left_percent` below 20 | red |
| `no limit`, `– no meters`, reset text | dim |
| `✗` line | red |

Removing the escape codes from colored text gives the uncolored text. `--color` does not change JSON output.

## Errors written by the command

These are the `error` text of an entry. Provider-specific messages are listed under each provider.

| Error | Meaning |
| --- | --- |
| `unknown provider: <name>` | No file `<name>.py` in the providers directory. |
| `unknown account: <spec>` | The spec is not in the accounts file. |
| `timeout` | The spec had no answer by the `--timeout` deadline. |
| `keychain lookup timed out: <item>` | The keychain lookup took longer than 5 seconds. |
| `no keychain item: <item>` | The keychain has no item of that name, or it has an empty password. |
| `output withheld: a keychain lookup did not finish` | A lookup was still running at exit, so provider output could not be checked for secrets. |
| `provider output contained a secret` | A meter's `name`, `unit` or `resets_at` contained a password the command had read. |
| `provider has no fetch` | The provider file defines no `fetch`. |
| `could not start thread` | The operating system refused a thread. |
| `invalid meter from provider` | A meter broke the rules above. |
| the first line of an exception | A provider raised. An empty message becomes the exception's type name. |
| `<message>; run: ai-usage login <spec>` | The provider reported an expired login and the account's login hook did not renew it. See [Login hook in a report](#login-hook-in-a-report). |

Every password the command reads is removed from every error as `***`.

## Providers

### claude

Usage windows of a Claude Code login.

| | |
| --- | --- |
| Account keys | `secret` (required): keychain item holding the login |
| Source | `GET https://api.anthropic.com/api/oauth/usage`, bearer token, header `anthropic-beta: oauth-2025-04-20`; redirects are refused |
| Credential | A Claude Code login JSON (`claudeAiOauth.accessToken`, with `expiresAt` checked) or a plain token |
| Request limit | 15 seconds |

Meters:

| Source field | Meter name | Unit | Limit |
| --- | --- | --- | --- |
| `five_hour` | `5-hour` | `percent` | `100` |
| `seven_day` | `weekly` | `percent` | `100` |
| `seven_day_opus` | `weekly opus` | `percent` | `100` |
| `seven_day_sonnet` | `weekly sonnet` | `percent` | `100` |
| other object with numeric `utilization` | the key with `_` replaced by a space | `percent` | `100` |
| `extra_usage`, when `is_enabled` is `true` | `extra usage` | `usd` | `monthly_limit` |

A window's `resets_at` is passed through. For `extra usage`, `used_credits` and `monthly_limit` are divided by 10 to the power `decimal_places` (default 2; 0 to 6 accepted), and `resets_at` is `null`.

Errors: `claude credentials unreadable`, `claude login expired` (raised as `LoginExpired`), `claude usage endpoint returned HTTP <n>`, `claude usage endpoint unreachable`, `claude usage endpoint returned an unreadable response`.

### agy

| | |
| --- | --- |
| Account keys | none |
| Source | the command `agy usage`, stdout and stderr merged |
| Command limit | 15 seconds |

The provider returns no meters. Every result is an error entry:

| Error | Cause |
| --- | --- |
| `Error: no quota summary is available for this account` | The command's first line is exactly this text. It is the only agy message passed through. |
| `agy exited <n> with an unrecognized message` | Any other first line. |
| `agy exited <n> with no output` | No output. |
| `agy exited <n> with a blank first line` | A blank first line. |
| `unrecognized agy usage output` | Exit status `0`. |
| `agy binary not found` | `agy` is not on `PATH`. |
| `agy usage timed out` | The limit passed. |

### smig

Remaining budget in SMIG.

| | |
| --- | --- |
| Account keys | `identity`, optional; selects the budget whose `identityName` matches |
| Source | `smig quotas list --json --limit 0` |
| Request limit | 15 seconds |
| Needs | `smig` on `PATH`, under a valid login |

Meter: `budget`, unit `usd`, with `limit` from the budget's effective value and `used` as the limit minus what remains.

Lines of the form `smig <version> is available (you have <version>)` at either end of the output are ignored.

Errors: `smig login expired`, `smig exited <n>`, `smig quotas timed out`, `smig binary not found`, `smig returned an unreadable budget list`, `no approved SMIG budget found`, `several SMIG budgets; set identity in accounts.toml`, `SMIG could not report the budget's spend`.

`smig login expired` is raised as `LoginExpired` when the command exits non-zero and the first line after any version notice starts with `error (401):`. Every other non-zero exit is `smig exited <n>`. The login command is `smig auth login`.

### litellm

Spend of the LiteLLM virtual key that the local forward on port 4000 signs requests with.

| | |
| --- | --- |
| Account keys | none |
| Source | `GET http://127.0.0.1:4000/key/info`, no credential sent, proxy settings ignored |
| Request limit | 15 seconds |
| Needs | a forward on port 4000 that signs the request, under a valid login |

Meter: `spend`, unit `usd`.

| Field | Source |
| --- | --- |
| `used` | `info.spend`, rounded to two decimals |
| `limit` | `info.max_budget`, or `null` |
| `resets_at` | `info.budget_reset_at`, or `null` |

Errors: `litellm forward did not answer`, `litellm returned HTTP <n>`, `litellm returned an unreadable response`.

## Provider contract

A provider is the file `<providers dir>/<provider>.py`.

```python
def fetch(account: dict) -> list[dict]
```

| Item | Description |
| --- | --- |
| `account` | The account's table from the accounts file. When it has `secret`, that key holds the keychain password. |
| Return value | A list of meter dicts with `name`, `used`, `unit`, and optionally `limit` and `resets_at`. `left_percent` is added by `ai-usage`. |
| Failure | Raise an exception. Its first message line becomes the entry's `error`. |
| Expired login | Raise `LoginExpired`, imported with `from ai_usage import LoginExpired`. It is an `Exception` subclass. It lets the account's login hook run, as described under [Login hook in a report](#login-hook-in-a-report). |
| Threading | `fetch` runs on its own thread. |
| Output | While providers run, file descriptors 1 and 2 point at `/dev/null`. Anything a provider prints is discarded. |

Child processes:

```python
from ai_usage import ChildTimeout, run_child

run_child(argv, timeout, merge_stderr=False) -> (returncode, stdout_bytes)
```

| Item | Description |
| --- | --- |
| `argv` | The command as a list. Stdin is closed. |
| `timeout` | Seconds before the child is killed. |
| `merge_stderr` | When `True`, stderr goes to the returned bytes; otherwise it is discarded. |
| Raises `ChildTimeout` | The timeout passed, or the command is shutting down. `ChildTimeout.partial` holds the output read so far. |
| Raises `OSError` | The program could not be started. |

Children started with `run_child` run in the command's private process group and are killed when the command exits.

Constraints on providers:

- A provider must bound every child process it starts. `run_child` takes the bound as `timeout`.
- A child that moves itself into another process group is not killed with the group.
- A provider must release the interpreter lock when it blocks, as standard library waits, sockets and subprocess calls do. A long native call that holds the lock delays the deadline.
- The command's children run in a private process group, so Ctrl-C at a terminal reaches the command and not them.
- `--providers DIR` imports and runs the Python file the named provider resolves to. Only trusted folders are safe to name.

## Limits

| Limit | Value |
| --- | --- |
| Whole run | `--timeout`, default 20 seconds, shared by all specs |
| One keychain lookup | at most 5 seconds, and never past the deadline |
| Provider child process | set by the provider: 15 seconds for `agy` |
| Provider HTTP request | 15 seconds for `claude` and `litellm` |
| Grace for running lookups at exit | 1 second |

## Files and platform

| Path | Purpose |
| --- | --- |
| `~/.local/bin/ai-usage` | Link to `ai_usage.py`, made by `make install`. |
| `~/.config/ai-usage/accounts.toml` | Default accounts file. |
| `providers/` | Provider files beside `ai_usage.py`. |

Python 3.11 or later, standard library only, macOS. The keychain is read with `security find-generic-password -a $USER -s <item> -w`. The process-group holder uses `kqueue`.
