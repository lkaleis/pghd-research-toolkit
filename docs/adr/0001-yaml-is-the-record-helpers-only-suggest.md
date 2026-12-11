# Source configurations stay YAML; setup helpers only suggest

Writing a source configuration by hand is the main hurdle for new users. We will add a guided setup wizard: a terminal wizard first, with any later browser screen built on the same engine. The wizard writes an ordinary YAML source configuration that the analyst keeps, reviews and versions. It does not store settings of its own. YAML stays the single source of truth, so configurations remain readable, diffable in Git and reproducible however they were produced.

The wizard fills in plain file facts (paths, delimiter, header row, column names). It may *suggest* values it reads from a bounded sample, such as identifier and timestamp columns, timestamp format, concept matches and units stated in headers. Each suggestion needs the analyst's explicit confirmation. It never suggests meanings a sample cannot reveal: timezone, date shifting, scale factors, error codes and sampling origin are always asked. Saved files never contain participant data values; column names and the type labels of a long export (e.g. `glucose` in a `type` column) are written as confirmed by the analyst.

## Considered Options

- **The UI as the place where configuration lives** (YAML hidden or exported on request). Rejected because configurations would no longer be reviewable or comparable in Git, and two ways of holding the same configuration would drift apart.
- **Mapping logic inside the UI** (the approach in PR #14). Rejected in favour of a shared engine, so the terminal wizard, tests and any later UI behave the same way.
- **Automatic mapping without confirmation.** Rejected because a plausible wrong guess, especially a timezone, silently corrupts every reading while looking finished.

## Consequences

- Analysts can save a **Draft** with unanswered questions; ingestion refuses a draft.
- A column with no matching concept is either skipped (and recorded as skipped) or given a **Study concept** in a study-specific registry file. Concepts move into the shared registries only through a deliberate change.
- The wizard creates new configurations only. It never overwrites existing files such as the CGMacros configuration, except the draft being resumed.
