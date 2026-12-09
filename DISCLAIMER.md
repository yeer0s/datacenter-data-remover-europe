# Not legal advice

**This project drafts and sends GDPR letters (access, erasure, objection) from your own mailbox and prepares complaint packs. It is not legal advice, it does not create a lawyer-client relationship, and it does not guarantee that any broker will answer or erase anything.**

## Status of this software, stated plainly

- It has **never been run against a real broker**. No mail has ever been sent by it outside automated tests against a fake local mail server.
- The legal quotes in `reference/LEGAL.md` and `data/laws/eu-gdpr.json` were **not compared with the official texts**. 20 of 39 entries are marked `UNVERIFIED - needs primary source`.
- The **Portuguese letter wording has not been read by a native speaker**. Neither has the German, Spanish, French, Italian, Dutch or English wording.
- The code was written and reviewed by AI models. No lawyer and no security auditor has reviewed it.

## Before you rely on anything it produces

Read every letter before you approve its language, in a language you read or with someone who does. For a refusal, a silence past the deadline or a complaint, ask your national data-protection authority (CNPD in Portugal) or a lawyer.

## What is authoritative, and what is not

| | |
|---|---|
| The GDPR text in the Official Journal (Regulation (EU) 2016/679) | **Authoritative** |
| Your national data-protection authority's own guidance and forms | **Authoritative** for filing a complaint |
| `reference/LEGAL.md`, the letter templates, the broker list | **Not authoritative.** Working notes and a starting list that decay. |

Use it only for your own data, or for someone who has asked you to act for them. The broker list may contain dead or wrong addresses; the program checks some of this, not all. No liability is accepted for letters sent, requests ignored, or decisions taken on this project's output.
