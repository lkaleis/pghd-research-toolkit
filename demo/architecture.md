# PGHD-Ready architecture

This page shows how the toolkit is actually built today. The [implemented-vs-planned table](#what-is-and-is-not-implemented) at the end says what the diagrams do *not* show. For the worked example, see [the demo README](README.md).

## End-to-end workflow

![Workflow. Inputs: source files, optional inspect, config files. Main path: integrate, profile, prepare, predict. Optional tools: check consistency and agree read integration output; assess readiness and compare runs read profile output; group events supports preparation. Every command that writes files also writes a manifest.](../assets/workflow.svg)

Reading the diagram:
- **Integration is configuration-first.** CGMacros and BIG IDEAs Lab are each ingested through YAML alone, with no source-specific Python code. `inspect` helps write that YAML by showing a file's structure without ingesting it. The engine's built-in declarative transforms cover column mapping, units, documented limits and error codes. A transform registry exists for sources that need custom code.
- **Quality assessment is standalone.** It needs no task, model or labels, and it does not change the data. Readiness thresholds are declared by the researcher; none are built in.
- **Research logic sits at the edges.**
  - The core alignment and eligibility modules know nothing about glucose or meals; the breakfast-specific definitions are in the task config and module.
  - The prediction experiments are single-purpose modules, not a model framework.
  - A test (`tests/test_core_independence.py`) fails if dataset or condition terms appear in `core/`.

## Layers in the package

![Layers. Study-specific configs and modules use the cardiometabolic condition module; both use the shared core, which never names a dataset or condition.](../assets/layers.svg)

Study and condition code depends on the core, and the core depends on neither.

## Provenance and lineage

Each stage writes a manifest recording the SHA-256 hashes of its inputs and outputs, its configuration hash and the code commit. Task preparation records the hashes of the ingestion files it read. The prediction experiments go further and refuse to run if their inputs do not match the hashes recorded by the earlier stage.

![Lineage. Raw files are hashed into the ingestion manifest, which feeds the task, experiment and refinement manifests and the profile, readiness, agreement, event-group and run-comparison manifests. Checked links refuse to run on a hash mismatch; recorded links are kept for audit.](../assets/lineage.svg)

The quality profile has its own manifest (`profile_manifest.json`) that hashes the ingestion outputs it read. The other commands follow the same pattern:

| Command | Manifest | Checks on its inputs |
|---|---|---|
| `assess` | `readiness_manifest.json` | Refuses a profile table whose hash does not match `profile_manifest.json` |
| `agree` | `agreement_manifest.json` | Hashes the observations, ingestion manifest and agreement config |
| `group-events` | `group_manifest.json` | Hashes the events table and config; records the ingestion annotations |
| `compare-runs` | `comparison_manifest.json` | Refuses runs whose summaries, or profiles whose linkage, do not match their recorded hashes |

`inspect` writes nothing. The consistency check writes no files; it runs in memory and is gated by content hashes of the approved rule and of the dataset application.

## What is and is not implemented

| Area | Implemented | Not implemented (yet) |
|---|---|---|
| Inputs | CSV (including headerless files and file exclusions) and named `.xlsx` worksheets via YAML configuration; read-only source inspection; a transform registry for custom code | `.xls`/`.xlsm`, JSON, FHIR, Open mHealth, free text |
| Representation | Observations, events, participant attributes and streams; three-state sampling origin; flags and annotations | Medication and patient-reported representations |
| Consistency checks | One rule type (linear derivation); one rule (non-HDL); review-mode run | File writers, a CLI, plausibility rules |
| Data-quality profiling | Descriptive profiling per participant, stream and day; readiness checks against declared thresholds; descriptive two-stream agreement (synthetic data only); comparison of two recorded runs | Agreement run on CGMacros Libre–Dexcom, event and attribute profiling, figures |
| Task preparation | Gap-based event grouping; generic windows and eligibility; one task (breakfast iAUC) | Lunch and dinner, use of readiness results in eligibility |
| Prediction | Two bounded experiments on one dataset | A general modelling framework, external validation |
| Sources tested | CGMacros (full workflow); BIG IDEAs Lab (ingestion and profiling); one fictional dataset | Task preparation or prediction on a second real dataset |
