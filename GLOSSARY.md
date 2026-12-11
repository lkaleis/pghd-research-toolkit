# PGHD-Ready

Terms used when integrating, standardising and assessing patient-generated health data (PGHD) for research.

## Configuration

**Source configuration**:
The reviewable YAML record of how one data source maps into the toolkit's common representation; the single source of truth for ingesting that source, however it was produced.
_Avoid_: mapping file, source YAML, adapter (an adapter is custom code, which a source configuration needs none of)

**Optional configuration**:
A configuration for an analysis step that not every study uses: readiness, agreement, grouping, task, experiment or consistency rules.
_Avoid_: extra config, advanced config

**Suggestion**:
A value the toolkit proposes for a **Source configuration** from a bounded sample of the source, which has no effect until the analyst confirms it.
_Avoid_: inference, auto-mapping, default, guess

**Confirmation**:
The analyst's explicit acceptance or correction of a **Suggestion**, or answer to a question the toolkit could not suggest.
_Avoid_: approval, sign-off

**Draft**:
The saved answers and open questions of an unfinished **Source configuration**; it can be resumed but not ingested.
_Avoid_: template, partial config

**Trial run**:
An ingestion of a bounded sample of each source file under a finished **Source configuration**, reported as a summary and never saved.
_Avoid_: dry run, validation, test ingest

## Concepts

**Concept**:
A defined clinical or behavioural quantity or category (for example heart rate or sex) that source columns are mapped to, so that data from different sources mean the same thing.
_Avoid_: variable, field, measure

**Concept registry**:
A named, versioned collection of **Concepts**; several registries are used together, and a **Concept** may appear in more than one only with an identical definition.
_Avoid_: dictionary, ontology, vocabulary

**Study concept**:
A **Concept** an analyst defines for one study because no existing registry has it, kept in that study's own **Concept registry** until deliberately promoted to a shared one.
_Avoid_: custom concept, local concept
