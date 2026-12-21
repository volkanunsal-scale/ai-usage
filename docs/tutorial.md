# Tutorial: Read your first usage report

In this tutorial we will run `ai-usage` against a small demo provider that needs no credentials. By the end we will have printed a usage report as text, printed a report for every account at once, printed the same report as JSON, and seen what a failed account looks like.

Everything here runs on your own machine and changes nothing outside a folder we create.

## Prerequisites

- macOS with Python 3.11 or later.
- A copy of the `ai-usage` folder, the one that contains `ai_usage.py`.

Open a terminal and change to that folder. Every command below runs from there.

## Step 1: Create a demo provider

A provider is a Python file with one function that returns meters. We will make a provider called `demo` that reports two meters.

```
mkdir -p ~/ai-usage-tutorial/providers
cat > ~/ai-usage-tutorial/providers/demo.py <<'EOF'
import datetime


def fetch(account):
    if account.get("broken"):
        raise RuntimeError("the demo service is down")
    reset = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=8, hours=1)
    return [
        {"name": "weekly", "used": 40, "limit": 100, "unit": "percent", "resets_at": reset.isoformat()},
        {"name": "spend", "used": 12.5, "limit": 50, "unit": "usd"},
    ]
EOF
```

The command prints nothing. Check that the file exists:

```
ls ~/ai-usage-tutorial/providers
```

You will see `demo.py`.

## Step 2: Create an accounts file

The accounts file lists the accounts `ai-usage` may report on. We will add two accounts for the `demo` provider. The second one has `broken = true`, which our provider turns into an error.

```
cat > ~/ai-usage-tutorial/accounts.toml <<'EOF'
version = 1

[accounts."demo:good"]

[accounts."demo:broken"]
broken = true
EOF
```

## Step 3: Print a report for one account

Run `ai-usage` for the first account. The `--accounts` and `--providers` options point it at the files we just made.

```
python3 ai_usage.py --accounts ~/ai-usage-tutorial/accounts.toml --providers ~/ai-usage-tutorial/providers demo:good
```

You will see this:

```
demo:good
  weekly  ████████████░░░░░░░░  60% left  40% used          resets in 8d 0h
  spend   ███████████████░░░░░  75% left  $12.50 of $50.00
```

Notice the bars and the `left` labels. The provider did not return them; `ai-usage` worked them out from the used amount and the limit. The `weekly` meter reports a reset time, so its line ends with `resets in 8d 0h`. The `spend` meter reported none, so its line has no reset text.

If you run this in a terminal, the bars are colored green, yellow or red by how much is left, and the account name is bold.

## Step 4: Print a report for every account

Run the same command with no account named:

```
python3 ai_usage.py --accounts ~/ai-usage-tutorial/accounts.toml --providers ~/ai-usage-tutorial/providers
```

You will see this:

```
demo:good
  weekly  ████████████░░░░░░░░  60% left  40% used          resets in 8d 0h
  spend   ███████████████░░░░░  75% left  $12.50 of $50.00

demo:broken
  ✗ the demo service is down
```

With no account named, `ai-usage` reports every account in the accounts file, in file order. Look at the last block. The broken account did not stop the report: `demo:good` still printed its two meters, and `demo:broken` got one line that starts with `✗`.

## Step 5: Print the report as JSON

Add `--format json` to get the same information in a form a program can read:

```
python3 ai_usage.py --accounts ~/ai-usage-tutorial/accounts.toml --providers ~/ai-usage-tutorial/providers --format json demo:good
```

You will see this:

```
{
  "results": [
    {
      "spec": "demo:good",
      "ok": true,
      "meters": [
        {
          "name": "weekly",
          "used": 40,
          "limit": 100,
          "unit": "percent",
          "resets_at": "2026-12-27T22:17:04.623315+00:00",
          "left_percent": 60
        },
        {
          "name": "spend",
          "used": 12.5,
          "limit": 50,
          "unit": "usd",
          "resets_at": null,
          "left_percent": 75
        }
      ]
    }
  ]
}
```

Notice that `left_percent` is `60` and `75`, the same numbers as the `left` labels in the table. Your `resets_at` will differ: it is the moment you ran the command plus eight days and an hour.

## Step 6: Ask for an account that does not exist

Request an account that is not in the accounts file, and a provider that has no file:

```
python3 ai_usage.py --accounts ~/ai-usage-tutorial/accounts.toml --providers ~/ai-usage-tutorial/providers demo:nobody other:x
```

You will see this:

```
demo:nobody
  ✗ unknown account: demo:nobody

other:x
  ✗ unknown provider: other
```

Check the exit status of that run:

```
echo $?
```

It prints `0`. A failed account is reported in the output and does not make the command fail.

## Step 7: Try a format that does not exist

```
python3 ai_usage.py --accounts ~/ai-usage-tutorial/accounts.toml --providers ~/ai-usage-tutorial/providers --format xml demo:good
```

You will see a usage message ending in `invalid choice: 'xml' (choose from json, text)`, and `echo $?` prints `2`. A wrong command line stops the command before any provider runs.

## What we did

We wrote a provider and an accounts file, printed a report for one account and for all of them, printed the same report as JSON, and saw how `ai-usage` reports a failed account and an unknown one.

To go on:

- Report on your real accounts: see [How-to guides](how-to.md).
- Look up an option, a field or an error message: see the [Reference](reference.md).
- Read why the tool is built this way: see the [Explanation](explanation.md).

To remove the demo files, delete `~/ai-usage-tutorial`.
