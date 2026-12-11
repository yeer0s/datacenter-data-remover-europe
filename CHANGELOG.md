# Changelog

All notable changes to Datacenter Data remover Europe. Versions follow [Semantic Versioning](https://semver.org/).

**Pre-1.0, and never run against a real broker.** Every version below was tested only against a fake local mail server. Nothing has been sent to a real data broker, the legal quotes were not compared with the official texts, and the Portuguese wording has not been read by a native speaker. Each entry lists the known issues that version had, as found by later reviews.

## [Unreleased] — corrected engine

Not published yet. Carries the engine fixes made after the second-model reviews of 0.2.x (dry runs on a throwaway database copy, a stronger redaction walker, scope and deadline fixes). This entry is finished when it is released.

## [0.2.1] — 2026-12-10

Repository commit `4958eee`. Engine: product build `2d8d0b4`, unchanged from 0.2.0.

### Added
- **Known issues in this version** block in the README (English and Portuguese).

### Changed
- `docs/PIPELINE.md`: the consent sentence no longer promises a broker count; `incidents list` is marked person-only.
- `SKILL.md`: `incidents list` is annotated "do NOT run it in this version".

### Fixed
- CI: Windows jobs failed on `test_legal_register_is_generated_and_checked` because the runner checked files out with CRLF; the workflow now keeps LF.

### Known issues
- An agent can still read broker text through `incidents list --json`; only an instruction in `SKILL.md` and `PIPELINE.md` says not to.
- Follow-ups to a case that is already open can reach brokers outside the scope the consent screen shows.
- Overlapping scope pauses can miscount a statutory deadline.

## [0.2.0] — 2026-12-09

Repository commit `3ee29a8`. Engine: product build `2d8d0b4`.

### Added
- **Broker groups** in `[scope]`: `eu` always on, `international` optional (GB, CH), an `only` list; brokers with no country stay out until `brokers include <id> --country <CC>` (167 eu, 83 international, 1,008 unclassified).
- **Draft-only erasure** (`draft_erasure_on_silence`) and `cases release-erasure`, which sends exactly the draft the person read.
- **`adchoices`**: a guided, human-only step for the advertising-cookie opt-out in one browser. Not a GDPR erasure.
- **`scheduler-setup`** (human-only): writes the scheduler token file and prints the task line; registers nothing.
- House-style files: `README.pt.md`, `DISCLAIMER.md`, `SECURITY.md`, `CONTRIBUTING.md`, a logo, issue templates, `FUNDING.yml`, and a CI workflow (offline checks only).
- `SKILL.md` frontmatter keys `license` and `homepage`.

### Changed
- `LICENSE` holder is now Mowei (https://mowei.pt). `NOTICE.md` and `LICENSES/` are unchanged.
- `SKILL.md` puts `BR_AGENT=1` on every command; redaction, reply-link and attachment-rule fixes from the build.

### Known issues
- The three issues listed under 0.2.1, found by a second-model review after this version was published.
- CI failed on Windows (line endings); fixed in 0.2.1.

## [0.1.1] — 2026-12-09

Repository commit `f5bb659`. Engine: product build `09df302`, unchanged from 0.1.0.

### Changed
- `docs/PIPELINE.md` hardened after an adversarial review by a second model: the agent flag on every command with a check that it took effect, no opening of drafts or samples, refusal text and health fixes addressed to the person, `data.exit_code` of `report last`, `python3` / `py` fallback, `--home` hand-off, a Windows scheduler caveat, approval covers all letter kinds in a language.
- README: the agent note comes first; SAFETY wording on the injection detector.

### Known issues
- Engine issues the review found and this version still had: with the agent flag unset, `subject list` printed name and emails; the refusal message read as "unset BR_AGENT"; `consent` printed the person's name and emails before the human gate; a long broker excerpt could lose its closing `<<END UNTRUSTED>>` marker; `samples` rendered only the access letter per language.

## [0.1.0] — 2026-12-09

Repository commit `2faebd8`. Engine: product build `09df302`.

### Added
- First public release: the `brokerrights` package (standard library only) and the `eu-broker-rights` skill; Art. 15 access, Art. 17 erasure and Art. 21 objection letters in PT, EN, DE, ES, FR, IT and NL; deadline tracking and one reminder; hash-chained receipts; complaint packs for the person to file; a packaged list of 1,258 broker records under MIT and CC0 only (`NOTICE.md`); `docs/PIPELINE.md` for local models.

### Known issues
- Everything listed under 0.1.1, plus the documentation gaps fixed there.
