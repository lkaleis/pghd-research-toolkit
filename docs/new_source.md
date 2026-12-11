# Set up a new source with `new-source`

`pghd-ready new-source` writes a **source configuration** for you by asking questions, one at
a time. A source configuration is the YAML file that tells the toolkit how to read a data
source: which column holds the participant, which holds the time, which columns hold which
**concepts** (for example heart rate or interstitial glucose) and in which units.

You do not need to write YAML to use it. At the end you get an ordinary source configuration
that you can open, read and change like one written by hand. It is the only thing ingestion
uses; the wizard leaves nothing else behind.

The wizard covers the common parts of a configuration. Some parts are left for you to add by
editing the file: see [What the wizard does not cover](#what-the-wizard-does-not-cover).

## Before you start

- The source must be on your own computer: a CSV file, an Excel workbook (`.xlsx`), or a
  folder of such files. Keep it under `data/`, which is never uploaded to GitHub.
- Excel files need the optional reader: `python -m pip install -e ".[excel]"`.
- Have the source's documentation at hand (a data dictionary, README or export description).
  Some questions can only be answered from it, and the wizard asks you where you found the
  answer.
- If you want to look at the file's structure first, use
  [`pghd-ready inspect`](source_inspection.md).

## Run it

```bash
pghd-ready new-source data/raw/<source>/<file>.csv
pghd-ready new-source data/raw/<source>/          # a folder of files
```

Options:

| Option | What it does |
|---|---|
| `--concepts <files>` | The **concept registries** whose concepts you can map columns to. Default: `configs/concepts/shared.yaml` plus every file in `configs/conditions/`. |
| `--out <file>` | Where to save. If you leave it out, the wizard suggests `configs/sources/<source name>.yaml` and you can accept or change it. |
| `--resume <draft>` | Continue a **draft** you saved earlier (see [Drafts](#drafts-stop-now-finish-later)). |

When the wizard finishes it prints the `pghd-ready ingest` command to run next. Read the saved
file before you ingest.

## The three kinds of question

Every question belongs to one of three kinds. Knowing which kind you are looking at tells you
how much to trust what is on the screen.

**1. File facts.** Things the wizard reads directly from the file and shows you, such as the
column names or the worksheets in a workbook. You only need to act when the wizard cannot
continue without a decision, for example which line holds the column names when there are notes
above them. A file whose header repeats a column name is refused: you can leave it out and
write its part of the configuration by hand.

**2. Suggestions.** Values the wizard proposes after reading a small sample of rows (the first
20 data rows of a file): which column is the participant identifier, which is the timestamp and
in which format, which concept a column looks like, which unit it probably has. A suggestion is
a starting point, not a decision. It has no effect until you **confirm** it by pressing Enter,
or correct it by typing a different answer. A sample of 20 rows can be misleading, so check each
suggestion against the documentation.

**3. Questions that are always asked.** Some answers cannot be read from the data, however many
rows you look at. The wizard never suggests these; you must answer them yourself:

- the **timezone** of the timestamps (when you name a zone such as `Europe/Berlin`, also
  whether the documentation states it);
- whether the **dates were shifted** (for example moved by a random number of days to protect
  privacy);
- for readings, a **scale** factor, if a column stores, say, ten times the real value;
- **error codes**, values that mean "no reading" rather than a real reading;
- for readings, the **sampling origin**: recorded as measured (`native`), filled in by the
  device or app (`interpolated`), or `unknown`.

When an answer comes from an assumption rather than the documentation, the wizard asks you to
write down why. That reason is saved in the configuration so a reviewer can see it.

## Words you can type

| Type | At | What happens |
|---|---|---|
| Enter (nothing) | any question with a suggestion | Accept the suggestion. |
| `skip` | a column's concept question | Leave the column out; it is listed under `skipped:` in the configuration so the choice is visible. |
| `new` | a column's concept question | Define a **study concept** (see [Study concepts](#study-concepts)). |
| `later` | any question about the source | Leave it open for now. |
| `back` | any question, and after the trial run | Change an earlier answer (see [Going back](#going-back)). |
| `save` | any question about the source, and after the trial run | Save a draft and stop, or, after the trial run, save the configuration. |
| `no` | the offer of a trial run | Skip the trial run and save. |
| `cancel` | the "which question do you want to change" list | Change nothing and carry on. |

If an answer is not accepted, the wizard says why and asks again.

## Folders and long exports

**A folder.** The wizard groups the files into **tables**: files whose paths differ only in
numbers (for example one file per participant, `user_01/user_01.csv`, `user_02/user_02.csv`)
form one table, and are asked about once. Each question then shows which table it is about.
You can leave a table out, and the participant identifier can come from the file path instead
of a column.

**A long export.** Some apps write one row per reading, with a column saying what was measured
(for example `type = glucose` or `type = steps`) and one value column. The wizard recognises
this layout, lists the types it finds, and asks about each type as if it were a column.

**Lines above the column names, and workbooks.** If the column names are not on the first line,
the wizard looks for them in the first 30 lines and asks you to confirm which line it is. For a
workbook it lists the worksheets and asks which one holds the data.

## Drafts: stop now, finish later

You may not know every answer on the first sitting, for example while you wait for a reply from
the data provider. Type `later` to leave a question open, or `save` to stop now.

If questions are still open at the end, the wizard saves a **draft** instead of a configuration.
A draft keeps your answers and the list of open questions. It cannot be ingested: the toolkit
refuses it and tells you how to continue. To continue, run the command the wizard prints, which
looks like:

```bash
pghd-ready new-source data/raw/<source>/ --resume configs/sources/<source>.yaml
```

Only the open questions are asked again; the answers you gave are kept. The draft you resume is
the only existing file the wizard will ever replace.

## The trial run

When every question is answered, the wizard offers a **trial run** before saving. It ingests the
first 300 rows of each file with the configuration you have just built and shows a short
summary: how many readings were kept and how many were set aside, with the reason for each
(for example a timestamp that does not match the format you confirmed, or a row with no
participant identifier). Nothing is saved.

Use it to catch a wrong answer early. A trial run that looks clean does not mean the whole
source, or any later analysis, is fine: it reads only the first rows of each file.

After the trial run, type `save` to save, or `back` to change an answer.

## Going back

Type `back` at any question, or after the trial run. The wizard lists your answers so far,
numbered, and asks which one to change. That question is asked again; questions that depend on
it are asked again too when the new answer changes them, and your other answers are kept.

## Study concepts

Columns are mapped to concepts from the concept registries in use. When a column holds
something none of them has, for example a study-specific questionnaire score, type `new` at the
column's concept question. The wizard first shows the closest existing concepts, so you do not
define one that already exists under another name. It then asks for an identifier, a short
description, the kind of value, a unit if the value is a number, and optionally the
PGHD domains it belongs to: physiological, behavioural, medication-related or
patient-reported.

Study concepts are saved in their own **concept registry**, next to the configuration:
`configs/sources/<source>.concepts.yaml` for `configs/sources/<source>.yaml`. The shared
registries are not changed. Pass the study registry to `ingest` with the other registries; the
command the wizard prints already includes it. If a study concept later proves useful beyond
one study, an owner can move it to a shared registry on purpose.

## Privacy

- **On screen:** to help you answer, the wizard shows a few sample values from each column.
  They are shown only on your screen and are never written to a file. Keep your terminal output
  to yourself, as you would the data.
- **In the saved file:** column names, type labels of a long export, worksheet names and your
  answers, including any reasons you typed. Column names and type labels can themselves be
  sensitive, so read the file before sharing it, and do not type participant information into
  your answers.
- **Never overwritten:** the wizard refuses to save over an existing file, apart from the draft
  you are resuming.

Source configurations are meant to be reviewable and shareable; participant data are not.
Never commit raw or processed participant data.

## What the wizard does not cover

The wizard writes the parts of a source configuration that most sources need. These parts must
be added by editing the YAML afterwards:

| Not covered | What it is | Where to see an example |
|---|---|---|
| **Events** | Records that happen at a moment rather than as a stream of readings, such as meals, with their attributes (carbohydrates, calories) and the `event_schema` that checks them. | `events:` in [`data/synthetic/wearable_demo/config/source.yaml`](../data/synthetic/wearable_demo/config/source.yaml) and [`configs/sources/cgmacros.yaml`](../configs/sources/cgmacros.yaml) |
| **Value-recoding maps** | Turning source labels into the toolkit's categories, for example `Breakfast`/`breakfast` into one meal type. | `map:` under an event's `subtype` in [`configs/sources/cgmacros.yaml`](../configs/sources/cgmacros.yaml) |
| **Named transforms** | A step written in Python that changes or classifies readings, for example to recover the readings a sensor really recorded from an export that filled in gaps. It needs code as well as YAML. | How to write and register one: [`src/pghd_ready/core/transforms.py`](../src/pghd_ready/core/transforms.py); the rules a transform must follow: `TransformSpec` in [`src/pghd_ready/core/config.py`](../src/pghd_ready/core/config.py) |
| **Range rules** | Flagging values outside a documented range. The wizard writes rules only for error codes. | `rules:` with `outside:` in [`data/synthetic/wearable_demo/config/source.yaml`](../data/synthetic/wearable_demo/config/source.yaml) (there on a meal attribute; the same `rules:` works on a stream of readings) |
| **Stream details** | A stream's documented native sampling interval (`native_interval_s`) and flags that apply to every reading of a stream, such as `semantics_undocumented`. | `native_interval_s:` and `flags:` under `device_export` in [`data/synthetic/wearable_demo/config/source.yaml`](../data/synthetic/wearable_demo/config/source.yaml) |
| **Several columns for one stream** | Columns with different names in different files that hold the same kind of reading (for example `HR` in some files and `Heart Rate` in others) read as one stream. The wizard asks about each name separately. | `heart_rate` in [`data/synthetic/wearable_demo/config/source.yaml`](../data/synthetic/wearable_demo/config/source.yaml) |
| **Device labels** | Naming the device that produced a stream, so two devices measuring the same concept stay apart. | `device:` in [`data/synthetic/wearable_demo/config/source.yaml`](../data/synthetic/wearable_demo/config/source.yaml) |
| **Files the wizard refuses** | For example a file with the same column name twice. | Write that table by hand; see the reading options in [`docs/methods.md`](methods.md#integration). |
| **Optional configurations** | Configurations for later analysis steps: [readiness checks](readiness_checks.md), [stream agreement](stream_agreement.md), [event grouping](event_grouping.md), tasks, experiments and consistency rules. | The linked guides |

A practical way to add these: run the wizard for what it covers, then copy the missing section
from one of the examples above into the saved file and adapt it. Run `pghd-ready ingest` again
afterwards; it checks the whole file and explains any problem in plain language.

## A worked example

The repository's fictional wearable demo can be rebuilt with the wizard, apart from the meal
events, the merged heart-rate columns, the device labels, the stream details and the range
rule described above. Leave out the participant profile file (answer `no` when asked whether
to include it); it repeats a column name, so it is written by hand. The test suite does exactly
this with scripted answers and checks that the result ingests to the same readings as the
hand-written
[demo configuration](../data/synthetic/wearable_demo/config/source.yaml).

```bash
pghd-ready new-source data/synthetic/wearable_demo/raw --out /tmp/wearable_demo.yaml
```
