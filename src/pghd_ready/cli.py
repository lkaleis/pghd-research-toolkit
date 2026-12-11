"""Command-line interface.

    pghd-ready ingest --source configs/sources/<source>.yaml \
                      --concepts configs/concepts/shared.yaml configs/conditions/<condition>.yaml \
                      --data-root data/raw/<source> --out data/processed/<source>

    pghd-ready new-source data/raw/<source>/<file>.csv [--concepts <registry YAML files>] [--resume <draft>]

    pghd-ready profile --m1 data/processed/<source> --out data/processed/<source>/quality \
                       [--expected-interval STREAM=SECONDS ...] [--gap-factor 1.5]

    pghd-ready prepare --task configs/tasks/<task>.yaml --m1 data/processed/<source> \
                       --out data/processed/<source>/tasks/<task>

Exit codes: 0 = success, 0 = completed with warnings (see the report), 1 = failed.
For ``assess`` only: 2 = a declared failure threshold matched, 3 = incomplete assessment (NOT_ASSESSED).
The ``ingest`` command writes an ``ingestion_report.md`` to ``--out`` even when ingestion fails.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
import tempfile
from pathlib import Path

from .core.ingest import ingest_and_write

# Repository checkout containing configs/ (used for default concept registries when run elsewhere).
TOOLKIT_ROOT = Path(__file__).resolve().parents[2]


def _default_concept_files() -> list[Path]:
    """configs/concepts/shared.yaml plus every configs/conditions/*.yaml: here, else in the toolkit checkout."""
    for root in (Path.cwd(), TOOLKIT_ROOT):
        shared = root / "configs" / "concepts" / "shared.yaml"
        if shared.is_file():
            return [shared, *sorted((root / "configs" / "conditions").glob("*.yaml"))]
    raise FileNotFoundError("no configs/concepts/shared.yaml found in this folder or the toolkit; "
                            "pass the concept registry files with --concepts.")


def _ingest(args: argparse.Namespace) -> int:
    report = args.out / "ingestion_report.md"
    try:
        outcome = ingest_and_write(args.source, args.concepts, args.data_root, args.out, base_dir=args.base_dir)
    except Exception as exc:  # the report has already been written
        print(f"Ingestion FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"Report: {report}", file=sys.stderr)
        return 1
    rows = outcome.result.summary()["rows"]
    label = {"success": "SUCCESS", "warnings": "COMPLETED WITH WARNINGS"}[outcome.status]
    print(f"Ingestion {label}: " + ", ".join(f"{k}={v}" for k, v in rows.items()))
    print(f"Report: {report}")
    return 0


def _agree(args: argparse.Namespace) -> int:
    from .core.agreement import agree_m1_run
    try:
        result = agree_m1_run(args.config, args.m1, args.out, args.base_dir)
    except Exception as exc:
        print(f"Stream agreement FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Stream agreement SUCCESS: {result.summary['n_pairs']} pairs")
    print(f"Report: {args.out / 'agreement_report.md'}")
    return 0


LATER, SAVE, BACK = "later", "save", "back"  # typed at any question: leave it open; save a draft; change an answer
CANCEL = "cancel"  # typed when choosing which answer to change


def _ask(question, note: str | None = None) -> str:
    print()
    if note:
        print(f"  {note}")
    print(question.prompt)
    print(f"  {question.help}")
    if question.samples:
        print(f"  Sample values (shown here only, never saved): {', '.join(question.samples)}")
    if question.choices and len(question.choices) <= 12:
        print(f"  Options: {', '.join(question.choices)}")
    if question.suggestion is not None and question.optional and question.id.startswith("map_column:"):
        print(f"  Suggested: {question.suggestion}  (press Enter to map {question.subject} to {question.suggestion}, "
              "or type 'skip' to leave it out, or type another concept)")
    elif question.suggestion is not None:
        print(f"  Suggested: {question.suggestion}  (press Enter to accept, or type a correction)")
    if question.suggestion is not None and question.suggestion_detail:
        for line in question.suggestion_detail.splitlines():  # e.g. the first lines of a file
            print(f"    {line}")
    return input("> ")


def _new_source(args: argparse.Namespace) -> int:
    from .core.concepts import ConceptRegistry
    from .core.setup_session import AnswerError, SetupError, SetupSession, snake

    def may_write(path: Path) -> bool:
        """Only the draft being resumed may be replaced; any other existing file is never overwritten."""
        return not path.exists() or (args.resume is not None and path.resolve() == args.resume.resolve())

    if args.out is not None and not may_write(args.out):
        print(f"new-source FAILED: {args.out} already exists; it is never overwritten.", file=sys.stderr)
        return 1
    try:
        if args.concepts is None:
            args.concepts = _default_concept_files()
        concepts = ConceptRegistry.from_yaml_files(args.concepts)
        session = (SetupSession.resume(args.path, concepts, args.resume) if args.resume is not None
                   else SetupSession.start(args.path, concepts))
    except SetupError as exc:
        print(f"new-source FAILED: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"new-source FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Setting up a source configuration for {args.path}.")
    if args.resume is not None:
        print(f"Resuming the draft {args.resume}: {len(session.answers)} earlier answers are kept.")
    print(f"Concepts are taken from: {', '.join(map(str, args.concepts))}")
    print("Sample values are shown on screen to help you; the saved file contains only column names and answers.")
    print(f"Type '{LATER}' to leave a question open for now, '{BACK}' to change an earlier answer, or '{SAVE}' to "
          "save a draft and stop.")
    try:
        while True:
            stopped = False
            while session.question is not None:
                question = session.question
                typed = _ask(question, session.take_note(question.key))
                if typed.strip() == SAVE:
                    stopped = True
                    break
                if typed.strip() == BACK:
                    _go_back(session)
                    continue
                try:
                    if typed.strip() == LATER:
                        session.leave_open()
                    else:
                        session.answer(typed)
                except AnswerError as exc:
                    print(f"  Not accepted: {exc}")
            if stopped or session.open_questions() or not _offer_trial_run(session):
                break
            _go_back(session)
        draft = bool(session.open_questions())
        if draft:
            listed = "\n".join(f"  - {prompt}" for prompt in session.open_questions().values())
            print(f"\n{len(session.open_questions())} open question(s); they are saved in a draft:\n{listed}")
        registry = None if draft else session.study_registry_yaml()

        def refused(path: Path) -> Path | None:
            """The existing file that saving at ``path`` would overwrite, if any."""
            if not may_write(path):
                return path
            if registry is not None and study_registry_path(path).exists():
                return study_registry_path(path)
            return None

        out = args.out
        if out is not None and refused(out):
            print(f"new-source FAILED: {refused(out)} already exists; it is never overwritten.", file=sys.stderr)
            return 1
        while out is None:
            name = session.answers.get("source_name") or snake(session.name)
            default = args.resume or Path("configs") / "sources" / f"{name}.yaml"
            print(f"\nWhere should the {'draft' if draft else 'configuration'} be saved?\n"
                  f"  Suggested: {default}  (press Enter to accept)")
            candidate = Path(input("> ").strip() or default)
            if refused(candidate):
                print(f"  Not accepted: {refused(candidate)} already exists; it is never overwritten.")
            else:
                out = candidate
    except (EOFError, KeyboardInterrupt):
        print("\nnew-source stopped before the end. Nothing was saved.", file=sys.stderr)
        return 1
    text = session.to_draft_yaml() if draft else session.to_yaml()
    if registry is not None:  # first, so a saved configuration never names concepts that were not saved
        try:
            _write_new(study_registry_path(out), registry, replace=False)
        except OSError as exc:
            print(f"new-source FAILED: could not save the study concept registry {study_registry_path(out)}: {exc}. "
                  "Nothing was saved; the configuration and the registry are printed below so they are not lost.",
                  file=sys.stderr)
            print(text)
            print(registry)
            return 1
    try:
        _write_new(out, text, replace=args.resume is not None and out.resolve() == args.resume.resolve())
    except OSError as exc:
        if registry is not None:
            study_registry_path(out).unlink(missing_ok=True)  # just created above; it belongs to this configuration
        print(f"new-source FAILED: could not save {out}: {exc}. Your answers were not saved; the "
              f"{'draft' if draft else 'configuration'} is printed below so it is not lost.", file=sys.stderr)
        print(text)
        if registry is not None:
            print(registry)
        return 1
    if registry is not None:
        print(f"\nSaved the study concepts: {study_registry_path(out)} (the shared registries are unchanged)")
    q = shlex.quote
    concepts = [*args.concepts, *([study_registry_path(out)] if registry is not None else [])]
    concept_args = " ".join(q(str(c)) for c in concepts)
    if draft:
        print(f"\nSaved a draft: {out}")
        print("It cannot be ingested yet. Once you know the answers, continue with:")
        print(f"  pghd-ready new-source {q(str(args.path))} --concepts {concept_args} --resume {q(str(out))}")
        return 0
    print(f"\nSaved: {out}")
    print("Review the file, then ingest with:")
    print(f"  pghd-ready ingest --source {q(str(out))} --concepts {concept_args} "
          f"--data-root {q(str(args.path if args.path.is_dir() else args.path.parent))} --out <output directory>")
    return 0


def study_registry_path(config: Path) -> Path:
    """Where the study concept registry of a configuration is saved: next to it, e.g. my_study.concepts.yaml."""
    return config.with_name(f"{config.stem}.concepts.yaml")


def _choose(prompt: str, choices: tuple[str, ...], default: str) -> str:
    """Ask until one of ``choices`` is typed; Enter gives ``default``."""
    while True:
        print(f"\n{prompt}\n  Suggested: {default}  (press Enter to accept)")
        typed = input("> ").strip() or default
        if typed in choices:
            return typed
        print(f"  Not accepted: Please answer {' or '.join(choices)}.")


def _offer_trial_run(session) -> bool:
    """Offer a trial run of the finished configuration and show what it found. True if the analyst then wants to
    go back and change an answer."""
    from .core.setup_session import TRIAL_ROWS

    typed = _choose(f"Every question is answered. Run a trial run on the first {TRIAL_ROWS} rows of each file? "
                    f"It saves nothing. (yes/no, or '{BACK}' to change an answer)", ("yes", "no", BACK), "yes")
    if typed == "yes":
        print(session.trial_run().text())
        typed = _choose(f"Save now, or go back to change an answer? ({SAVE}/{BACK})", (SAVE, BACK), SAVE)
    return typed == BACK


def _go_back(session) -> None:
    """List the answered questions and ask the chosen one again."""
    answered = session.answered()
    if not answered:
        print("  Nothing has been answered yet.")
        return
    print("\nAnswers so far:")
    for n, a in enumerate(answered, 1):
        shown = "(left open)" if a.value is None else a.value or "(none)"
        print(f"  {n}. {f'[table {a.table}] ' if a.table else ''}{a.prompt} -> {shown}")
    last = str(len(answered))
    while True:
        print(f"Which question do you want to change? Enter its number (press Enter for {last}, the last one), "
              f"or '{CANCEL}' to change nothing.")
        typed = input("> ").strip() or last
        if typed == CANCEL:
            return
        if typed.isdigit() and 1 <= int(typed) <= len(answered):
            break
        print(f"  Not accepted: Enter a number from 1 to {last}.")
    session.go_back(answered[int(typed) - 1].key)


def _write_new(path: Path, text: str, replace: bool) -> None:
    """Create ``path``; with ``replace`` (only for the draft being resumed), swap the new text in whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not replace:
        with path.open("x", encoding="utf-8") as fh:  # "x": fail rather than overwrite
            fh.write(text)
        return
    fd, partial = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".partial")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(partial, path)


def _inspect(args: argparse.Namespace) -> int:
    import json

    from .core.source_inspection import inspect_source, render_inspection
    try:
        report = inspect_source(args.path, format=args.format, sheet=args.sheet, header_row=args.header_row,
                                preview_rows=args.preview_rows, scan_rows=args.scan_rows,
                                max_columns=args.max_columns, delimiter=args.delimiter, encoding=args.encoding)
    except Exception as exc:
        print(f"Inspection FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False))
    else:
        print(render_inspection(report), end="")
    return 0


def _interval(text: str) -> tuple[str, float]:
    stream, sep, seconds = text.partition("=")
    if not sep or not stream:
        raise argparse.ArgumentTypeError(f"expected STREAM=SECONDS, got {text!r}")
    return stream, float(seconds)


def _profile(args: argparse.Namespace) -> int:
    from .core.profiling import profile_m1_run
    try:
        profile = profile_m1_run(args.m1, args.out, args.base_dir, dict(args.expected_interval or []), args.gap_factor)
    except Exception as exc:
        print(f"Profiling FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Profiling SUCCESS: {len(profile.dataset_summary)} streams, "
          f"{len(profile.stream_profile)} participant-stream profiles")
    print(f"Report: {args.out / 'profile_report.md'}")
    return 0


def _assess(args: argparse.Namespace) -> int:
    from .core.readiness import assess_profile_run
    try:
        result = assess_profile_run(args.profile, args.config, args.out, args.base_dir)
    except Exception as exc:
        print(f"Readiness assessment ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Readiness assessment {result.summary['overall_status']}")
    print(f"Report: {args.out / 'readiness_report.md'}")
    return result.exit_code


def _group_events(args: argparse.Namespace) -> int:
    from .core.event_groups import group_m1_run
    try:
        result = group_m1_run(args.config, args.m1, args.out, args.base_dir)
    except Exception as exc:
        print(f"Event grouping FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Event grouping SUCCESS: {result.summary['n_source_events']} source events, "
          f"{result.summary['n_groups']} groups")
    print(f"Report: {args.out / 'group_report.md'}")
    return 0


def _prepare(args: argparse.Namespace) -> int:
    import importlib

    import yaml
    try:
        with open(args.task, encoding="utf-8") as fh:
            module = importlib.import_module((yaml.safe_load(fh) or {})["module"])
        result = module.run(args.task, args.m1, args.out, args.base_dir)
    except Exception as exc:
        print(f"Task preparation FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Task preparation SUCCESS: {len(result.ledger)} candidates, {len(result.analysis_table)} analysis rows")
    print(f"Report: {args.out / 'task_report.md'}")
    return 0


def _compare_runs(args: argparse.Namespace) -> int:
    from .core.run_comparison import compare_run_outputs
    try:
        result = compare_run_outputs(args.before, args.after, args.out, args.base_dir,
                                     before_profile=args.before_profile, after_profile=args.after_profile)
    except Exception as exc:
        print(f"Run comparison FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Run comparison SUCCESS: {result.summary['n_changes']} changed entries")
    print(f"Report: {args.out / 'comparison_report.md'}")
    return 3 if args.fail_on_change and result.summary["has_changes"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pghd-ready")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("ingest", help="Ingest a tabular source described by a YAML configuration.")
    p.add_argument("--source", required=True, type=Path, help="source configuration YAML")
    p.add_argument("--concepts", required=True, type=Path, nargs="+",
                   help="one or more concept registry YAML files (e.g. shared + condition); merged, conflicts fail")
    p.add_argument("--data-root", required=True, type=Path, help="directory containing the source files")
    p.add_argument("--out", required=True, type=Path, help="output directory (should be git-ignored)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="base for relative paths in manifest and report")
    p.set_defaults(func=_ingest)
    p = sub.add_parser("agree", help="Descriptive agreement between two streams from a finished ingestion run.")
    p.add_argument("--config", required=True, type=Path, help="agreement configuration YAML")
    p.add_argument("--m1", required=True, type=Path, help="ingestion output directory")
    p.add_argument("--out", required=True, type=Path, help="absent or empty output directory (should be git-ignored)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="common base directory for inputs and outputs")
    p.set_defaults(func=_agree)
    p = sub.add_parser("inspect", help="Inspect a local CSV or .xlsx source without ingestion or source changes.")
    p.add_argument("path", type=Path, help="local source file")
    p.add_argument("--format", choices=["csv", "xlsx"], help="source format; otherwise use the file extension")
    p.add_argument("--sheet", help="exact worksheet name; omit to list workbook sheets only")
    p.add_argument("--header-row", type=int, default=1, help="1-based physical header row (default: 1)")
    p.add_argument("--preview-rows", type=int, default=0, help="explicitly display up to 100 data records (default: 0)")
    p.add_argument("--scan-rows", type=int, default=100, help="inspect up to 10000 data records (default: 100)")
    p.add_argument("--max-columns", type=int, default=100, help="inspect/display up to 256 columns (default: 100)")
    p.add_argument("--delimiter", default=",", help="CSV delimiter; no delimiter guessing")
    p.add_argument("--encoding", default="utf-8-sig", help="CSV text encoding (default: utf-8-sig)")
    p.add_argument("--json", action="store_true", help="emit the inspection report as JSON")
    p.set_defaults(func=_inspect)
    p = sub.add_parser("new-source", help="Create a source configuration for a local CSV or Excel file, or a folder of them, "
                       "one question at a time.")
    p.add_argument("path", type=Path, help="local CSV or Excel (.xlsx) file, or a folder of such files")
    p.add_argument("--concepts", type=Path, nargs="+",
                   help="concept registry YAML files to map columns to (as for ingest); default: "
                        "configs/concepts/shared.yaml plus all configs/conditions/*.yaml")
    p.add_argument("--out", type=Path, help="where to save the configuration or draft; never overwritten, except "
                                             "the draft being resumed (default: asked)")
    p.add_argument("--resume", type=Path, help="a draft saved earlier: keep its answers and ask only the open questions")
    p.set_defaults(func=_new_source)
    p = sub.add_parser("profile", help="Descriptive data-quality profile of a finished ingestion run.")
    p.add_argument("--m1", required=True, type=Path, help="Ingestion output directory (e.g. data/processed/<source>)")
    p.add_argument("--out", required=True, type=Path, help="output directory (should be git-ignored)")
    p.add_argument("--expected-interval", type=_interval, action="append", metavar="STREAM=SECONDS",
                   help="explicitly configured expected interval for a stream without a documented one")
    p.add_argument("--gap-factor", type=float, default=1.5,
                   help="a gap is an interval longer than this factor x the expected interval (default 1.5)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="base for relative paths in the manifest")
    p.set_defaults(func=_profile)
    p = sub.add_parser("assess", help="Assess profile metrics against researcher-declared thresholds.")
    p.add_argument("--profile", required=True, type=Path, help="completed profiling output directory")
    p.add_argument("--config", required=True, type=Path, help="readiness rules YAML")
    p.add_argument("--out", required=True, type=Path, help="fresh output directory (should be git-ignored)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="base for relative paths in the manifest")
    p.set_defaults(func=_assess)
    p = sub.add_parser("group-events", help="Group source events using an explicit gap and optional clock labels.")
    p.add_argument("--config", required=True, type=Path, help="grouping configuration YAML")
    p.add_argument("--m1", required=True, type=Path, help="Ingestion output directory")
    p.add_argument("--out", required=True, type=Path, help="fresh output directory (should be git-ignored)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="base for relative paths in the manifest")
    p.set_defaults(func=_group_events)
    p = sub.add_parser("prepare", help="Analytical preparation for a task: windows, eligibility, analysis table.")
    p.add_argument("--task", required=True, type=Path, help="task configuration YAML (configs/tasks/...)")
    p.add_argument("--m1", required=True, type=Path, help="Ingestion output directory")
    p.add_argument("--out", required=True, type=Path, help="output directory (should be git-ignored)")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="base for relative paths in the manifest")
    p.set_defaults(func=_prepare)
    p = sub.add_parser("compare-runs", help="Compare aggregate results and provenance of two ingestion runs.")
    p.add_argument("--before", required=True, type=Path, help="earlier ingestion output directory")
    p.add_argument("--after", required=True, type=Path, help="later ingestion output directory")
    p.add_argument("--before-profile", type=Path, help="optional profile directory linked to the earlier run")
    p.add_argument("--after-profile", type=Path, help="optional profile directory linked to the later run")
    p.add_argument("--out", required=True, type=Path, help="absent or empty output directory")
    p.add_argument("--base-dir", type=Path, default=Path.cwd(), help="common base directory for inputs and outputs")
    p.add_argument("--fail-on-change", action="store_true", help="exit 3 when compared values change (default: exit 0)")
    p.set_defaults(func=_compare_runs)
    arguments = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        # Assess reserves 2 for a completed run with a matched failure threshold.
        if arguments and arguments[0] == "assess" and exc.code == 2:
            return 1
        raise
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
