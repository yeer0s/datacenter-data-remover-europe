# Contributing

Thank you. This project sends letters in a person's name, so the bar is "prove it", not "looks right".

## The one rule

**Every PR keeps all checks at exit `0`:**

```bash
python -m unittest discover -s tests -t .
python tools/skill_lint.py
python tools/leakcheck.py
python tools/e2e_dryrun.py
```

No dependencies to install. If a check is red, the PR is not ready.

## What is most valuable

1. **A wrong broker contact:** a dead address, or one that belongs to another company. Use the issue form; include the broker id and the source.
2. **A wrong legal citation or a wrong sentence** in a letter template, checked against the official text.
3. **A native-speaker review** of any language in `brokerrights/templates/`.

## Rules

- Standard library only. No network calls except mail to brokers and the existing refresh.
- Never weaken a human-only gate or add a path that sends without consent. A PR that does will be closed.
- Never add personal data, real mailbox settings or real replies to tests; use `example.org`.
- Data under a non-commercial or share-alike licence is not accepted. Name the source and licence of every broker record you add.
