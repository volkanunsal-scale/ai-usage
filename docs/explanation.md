# Explanation

Background on why `ai-usage` is built the way it is. For steps, see the [how-to guides](how-to.md). For facts and option lists, see the [reference](reference.md).

## Why a separate tool

The question `ai-usage` answers is simple: across all the accounts I pay for, where do I have the most left? The answer is hard to collect because every account reports usage differently. A Claude subscription exposes percentage windows through an OAuth endpoint. A LiteLLM key exposes cumulative spend with no allowance at all. Antigravity's `agy usage` command currently reports that no quota summary is available for the account.

Putting that variety inside the program that launches your coding agents would give a launcher knowledge of keychains, bearer tokens and vendor APIs. A launcher has no business holding any of that. Keeping the lookups in their own tool leaves the caller with one job: run one command and read one document. The harness that consumes `ai-usage` never touches a credential, and a bug in a provider cannot reach the thing that starts your sessions.

A separate tool also changes how it grows. A new source is one new file in `providers/`; nothing else changes.

## One shape for every source

The output has a single meter format: a name, an amount used, an optional limit, a unit and an optional reset time. The tool then adds `left_percent`.

The shape is a compromise, and the compromise is deliberate. Percent, dollars and tokens are not interchangeable, and the tool does not try to convert between them. It carries the unit with the number and leaves the comparison to the reader. What it does normalize is the one question the reader actually asks, how much of the allowance remains, and it answers that with a single whole number whenever a limit exists.

When there is no limit, `left_percent` is `null` rather than a guess. The LiteLLM key is the example: it reports $5.21 of spend and no budget, so the tool shows the spend and nothing for what is left. An invented allowance would make a row look comparable when it is not.

Validation of the meters belongs to the tool, not to each provider. A provider that returns a negative limit, a boolean amount or a timestamp that does not parse fails its own entry with `invalid meter from provider`, and the other accounts are unaffected. This is why a consumer can rely on the shape without checking each field itself.

## Failures are results

The command exits `0` when an account fails. At first this looks backwards, because a failed lookup is an error. But a report over five accounts where one login has expired is still a useful report. If one failure changed the exit status, every caller would have to choose between discarding four good answers and ignoring the status altogether. Reporting each failure inside its own entry lets the caller see everything that worked and decide what to do about the rest. The exit status is kept for the cases where the command itself could not do its job: a bad command line, an unreadable accounts file, no way to write the output.

## Secrets

The accounts file holds the names of keychain items, never the passwords. That keeps the file safe to read, copy into a bug report and keep under version control.

The tool reads each item once, on its own, and hands the provider the password in place of the `secret` key. From then on the tool treats every password it has read as something that must not appear in the output. Each one is removed from every error message, and any meter whose name, unit or reset time contains one is replaced with a fixed `provider output contained a secret` error. The same applies to the text the keychain command prints: it is registered as a secret too, so a failed lookup cannot leak through its own error message.

Providers add a second layer. Their error messages are fixed strings, not echoes of what the remote side said. When the Claude endpoint answers with an error, the entry says `claude usage endpoint returned HTTP 403` and nothing from the response body. This costs some diagnostic detail, and it is the right trade for a tool whose output people paste into tickets and chats.

Some sources need no credential from the tool at all. The LiteLLM provider calls a local forward, which signs the request itself, so the tool never sees a token. That is the safest outcome available.

The tool also never refreshes a login itself. It reads the Claude access token and stops. A tool that only reads cannot invalidate or corrupt a login that Claude Code itself is using. The price is that an expired login shows `claude login expired` until Claude Code has run once, which refreshes it.

## Why a login hook

Starting Claude Code by hand to renew a login every few hours is a nuisance, and a nuisance that is left alone becomes a habit of ignoring the expired rows. The `login` key lets you hand that step to a command you trust, so a report renews the login itself.

The provider only signals the expiry, by raising `LoginExpired`. The runner decides what to do about it. Keeping the decision in the runner means every provider gets the same behavior and the same bounds, and a provider that cannot be renewed this way simply never raises it. It also keeps the secret handling in one place: after the hook runs, the runner reads the keychain item again and hands the provider the new password, and the old one is never reused.

The hook is an argument list and not a shell string. A shell string would be parsed again by a shell, so any odd character in a path would change what runs, and the accounts file would need quoting rules. A list is run as written.

An automatic run shares the report's deadline, because a report that can hang on a login prompt is worse than one that shows an expired row. For that reason the automatic run has its input closed and its output discarded, and it is killed when time runs out. The cost is that a hook that needs a person cannot run there. `ai-usage login SPEC` is the other half: it runs the same hook on your terminal with no deadline, and the expired row names that command so the next step is on the screen.

The hook is a command from the accounts file, run with your keychain access and your files. The file therefore has the same trust as a shell startup script.

## Why the question comes after the report

Some logins need a person: a browser window, a code to paste. Such a hook cannot run inside the report, which has no input and a deadline. Running it by hand works, but it leaves the choice with you only after you have noticed the expired row and typed the command.

So `login_auto = "ask"` keeps the report as fast and as quiet as before and moves the decision to the end. The report is written in full first, so a slow login never delays the other accounts, and the question appears under the row it is about. The approval is a value of `login_auto` and not a separate key, because the three answers to "should a report renew this login" are exclusive: always, never, or ask. A second key could hold the contradictory pair `login_auto = true` with `login_ask = true`.

The account is read again in a fresh process. The first process has stopped its children and cannot start more, which is what makes it safe to hand the terminal to a hook. The new process starts clean, so the meters come from the renewed login and never from state the old one held. It sends the answer back over a pipe it did not create, and the parent checks every field before printing it, because that answer goes to your terminal.

The question appears only on a terminal and only in the text format. A script or a pipe that reads the output cannot answer, and a question would stop it.

## Why a deadline and a process group

Providers talk to networks and run other programs, and both can hang. A report that sometimes never finishes is worse than one that is occasionally incomplete, so the whole run shares one deadline. A spec with no answer by then becomes a `timeout` entry, and the rest are returned.

A deadline in the main program is not enough, because the work happens in threads and child processes that outlive a decision to stop. So the command starts its children in a private process group, killed as a unit when the command exits. A small helper process watches the command and kills the group if the command itself disappears without cleaning up, whether from a crash or a `kill -9`. The output descriptors are redirected for the same reason: a provider or a child that prints must not be able to corrupt the report, so everything a provider writes to standard output or standard error is discarded, and the report is written to a descriptor the providers never see.

The cost of all this is that providers have rules to follow. They must bound their child processes and release the interpreter lock when they block, as standard library waits and sockets do. A provider that holds the lock in a long native call delays the deadline, because the deadline is enforced by the same interpreter.

## JSON for programs, text for people

There are two readers, and they want different things. The text report is the default because most runs are a person at a terminal asking where they have the most left; with no accounts named it answers for all of them. A program asks for JSON with `--format json`, and the tool treats that choice as part of the contract: a caller that does not state its format gets whatever the default is, so a caller that parses output should always state it. JSON is indented because people read it too, in terminals and pasted into tickets, and a compact single line is hard to scan while a script parses either form equally well.

The question the text report answers is "where do I have room", so it leads with that. Each meter is a bar of what is left, not what is used, because a full bar then means plenty and the eye finds the accounts that are running out by their short bars and their red. The colors follow the same rule: green from half left, yellow from a fifth, red below. Amounts, limits and reset times follow the bar in the order a person asks about them. A reset time is shown as time remaining, because "in 12 days" answers the question and a timestamp makes the reader do arithmetic. Each failure is a red line under its account, so it stays visible in a list of successes.

Accounts are blocks rather than rows of one wide table. The accounts differ: one has two meters and a reset time, another has a spend with no limit, another has only an error. A single grid would force empty cells for most of them and a different set of columns for every provider. Blocks let each account show exactly what it has, while names and amounts still line up across blocks so the eye can compare.

Color is a courtesy, not part of the data. It is on only when the output is a terminal, it follows the `NO_COLOR` convention, and the text is complete without it: nothing is carried by color alone, since every bar has its number beside it. Removing the escape codes from the colored text gives exactly the uncolored text.

The text report is a view of the JSON, not a second data model: nothing appears in it that is not in the JSON, and a script should read the JSON.

Both formats escape or replace characters a terminal would act on. JSON does it by escaping; the text report prints `?` for anything unprintable, so a hostile or broken provider message cannot move the cursor or rewrite the screen. The only escape codes in the output are the ones the tool adds itself.
