"""Command-line interface: argument parsing, file/stream access, dispatch and exit codes."""
from __future__ import annotations

import argparse
import glob
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterator, Sequence

from . import __version__
from .analyze import analyze_stream
from .errors import DatabaseError, InputIOError, InvalidInputError, OutputError, RunLensError, UsageError
from .reader import DEFAULT_MAX_LINE_BYTES
from .render import list_text, report_csv, report_text, safe, summary_text, to_json
from .store import Store

EXAMPLES = """\
examples:
  python -m runlens summarize run.jsonl
  claude -p "task" --output-format stream-json --verbose | python -m runlens summarize - --format json
  python -m runlens import --db runs.sqlite3 run1.jsonl run2.jsonl
  python -m runlens list --db runs.sqlite3 --status error --model opus --limit 10 --format json
  python -m runlens report --db runs.sqlite3 --model opus --format csv --output nightly.csv

exit codes: 0 ok (partial logs included), 1 internal error, 2 usage, 3 no usable records,
            4 I/O error (input unreadable or output closed), 5 database error, 130 interrupted
"""

INT_MAX = 2**63 - 1  # largest value SQLite can bind


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not an integer: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    if value > INT_MAX:
        raise argparse.ArgumentTypeError(f"must be <= {INT_MAX}")
    return value


def _db_path(text: str) -> str:
    # sqlite3 opens a private, non-persistent database for these names, so an import
    # would report "indexed" while storing nothing.
    if text in ("", ":memory:"):
        raise argparse.ArgumentTypeError("must be a database file path")
    return text


def _text_arg(text: str) -> str:
    # On POSIX, undecodable argv bytes arrive as lone surrogates, which SQLite cannot bind.
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise argparse.ArgumentTypeError("contains undecodable bytes") from None
    return text


def build_parser() -> argparse.ArgumentParser:
    fmt = argparse.RawDescriptionHelpFormatter
    p = argparse.ArgumentParser(
        prog="runlens", formatter_class=fmt, epilog=EXAMPLES,
        description="Analyze completed Claude Code stream-json logs locally.")
    p.add_argument("--version", action="version", version=f"runlens {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    s = sub.add_parser("summarize", formatter_class=fmt, epilog=EXAMPLES,
                       help="summarize one log (nothing is stored)",
                       description="Summarize one stream-json log. LOG may be '-' for stdin.")
    s.add_argument("log", metavar="LOG")
    s.add_argument("--format", choices=("text", "json"), default="text")
    s.add_argument("--max-line-bytes", type=_positive_int, default=DEFAULT_MAX_LINE_BYTES,
                   help="skip records longer than this many bytes (default: 8 MiB)")

    i = sub.add_parser("import", formatter_class=fmt, epilog=EXAMPLES,
                       help="analyze logs and store aggregate metadata in SQLite",
                       description="Import logs into a SQLite index. Identical bytes are stored once. "
                                   "A single '-' reads stdin. Quoted glob patterns are expanded.")
    i.add_argument("--db", required=True, metavar="PATH", type=_db_path)
    i.add_argument("logs", nargs="+", metavar="LOG")
    i.add_argument("--max-line-bytes", type=_positive_int, default=DEFAULT_MAX_LINE_BYTES)

    lst = sub.add_parser("list", formatter_class=fmt, epilog=EXAMPLES,
                         help="list imported runs, newest import first",
                         description="List imported runs, newest import first.")
    lst.add_argument("--db", required=True, metavar="PATH", type=_db_path)
    lst.add_argument("--status", choices=("success", "error", "incomplete"),
                     help="final-attempt status")
    lst.add_argument("--model", type=_text_arg, help="case-insensitive substring of any model used")
    lst.add_argument("--limit", type=_positive_int, default=50, help="maximum rows (default: 50)")
    lst.add_argument("--format", choices=("text", "json"), default="text")

    rep = sub.add_parser("report", formatter_class=fmt, epilog=EXAMPLES,
                         help="aggregate imported runs by model set and final status",
                         description="Aggregate imported runs, grouped by the sorted set of models each "
                                     "run used and its final status. --status and --model select runs "
                                     "exactly as they do for list. Exports contain only counts, "
                                     "durations, token totals, statuses and model names.")
    rep.add_argument("--db", required=True, metavar="PATH", type=_db_path)
    rep.add_argument("--status", choices=("success", "error", "incomplete"),
                     help="final-attempt status (same as list)")
    rep.add_argument("--model", type=_text_arg,
                     help="case-insensitive substring of any model used (same as list)")
    rep.add_argument("--format", choices=("text", "json", "csv"), default="text")

    for command in (s, lst, rep):
        command.add_argument("-o", "--output", metavar="PATH",
                             help="write UTF-8 directly to a file (default: stdout)")
    return p


def _silence(stream) -> None:
    """After a failed write to stdout/stderr, point its descriptor at the null device so the
    interpreter's final flush of the still-buffered bytes cannot fail again (exit 120)."""
    try:
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fd)
        finally:
            os.close(devnull)
    except (OSError, ValueError, AttributeError):
        pass


def _write(stream, text: str) -> None:
    """Write UTF-8 regardless of the console code page. Raises OutputError on failure."""
    if stream is None:  # e.g. pythonw, or the descriptor was closed (1>&-)
        raise OutputError("output stream is not available")
    try:
        buf = getattr(stream, "buffer", None)
        if buf is None:
            stream.write(text)
            return
        stream.flush()
        buf.write(text.encode("utf-8", "backslashreplace"))
        buf.flush()
    except (OSError, ValueError) as e:  # ValueError: write to a closed file
        if stream is sys.stdout or stream is sys.stderr:
            _silence(stream)
        if isinstance(e, BrokenPipeError):
            raise OutputError("output closed") from e
        raise OutputError(f"cannot write output: {getattr(e, 'strerror', None) or e}") from e


def _diag(text: str) -> None:
    """Best-effort diagnostic on stderr; a missing or broken stderr must not change the exit code."""
    try:
        _write(sys.stderr, text)
    except OutputError:
        pass


def _emit(text: str, output: str | None, source: str) -> None:
    if output in (None, "-"):
        _write(sys.stdout, text)
        return
    target = Path(output)
    temporary = None
    try:
        if source != "-" and target.resolve() == Path(source).resolve():
            raise UsageError("output must be different from the input file or database")
        with NamedTemporaryFile(dir=target.parent, prefix=".runlens-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text.encode("utf-8", "backslashreplace"))
        temporary.replace(target)
        temporary = None
    except (OSError, ValueError, RuntimeError) as e:
        raise OutputError(f"cannot write output: {output}: {getattr(e, 'strerror', None) or e}") from e
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _label(spec: str) -> str:
    return "<stdin>" if spec == "-" else spec


def _analyze(spec: str, max_line_bytes: int) -> dict:
    label = safe(_label(spec))
    try:
        if spec == "-":
            stdin = getattr(sys.stdin, "buffer", sys.stdin)
            if stdin is None:  # e.g. pythonw or a closed stdin handle
                raise InputIOError(f"{label}: standard input is not available")
            return analyze_stream(stdin, max_line_bytes=max_line_bytes)
        if os.path.isdir(spec):
            raise InputIOError(f"{label}: is a directory")
        try:
            f = open(spec, "rb")
        except ValueError as e:  # e.g. an embedded NUL character in the path
            raise InputIOError(f"{label}: invalid path") from e
        with f:
            return analyze_stream(f, max_line_bytes=max_line_bytes)
    except OSError as e:
        raise InputIOError(f"{label}: {e.strerror or e}") from e
    except InvalidInputError as e:
        raise InvalidInputError(f"{label}: {e}") from e


def _summarize(args) -> int:
    summary = _analyze(args.log, args.max_line_bytes)
    _emit(to_json(summary) if args.format == "json" else summary_text(summary), args.output, args.log)
    return 0


def _input_specs(specs: Sequence[str]) -> Iterator[tuple[str, bool]]:
    for spec in specs:
        if glob.has_magic(spec) and not os.path.lexists(spec):
            matches = sorted(glob.glob(spec))
            if matches:
                yield from ((match, True) for match in matches)
            else:
                yield spec, False
        else:
            yield spec, True


def _import(args) -> int:
    if args.logs.count("-") > 1:
        raise UsageError("stdin ('-') may be given only once")
    store = Store.open(args.db)
    worst = 0
    try:
        for spec, matched in _input_specs(args.logs):
            try:
                if not matched:
                    raise InputIOError(f"{safe(spec)}: no files match")
                s = _analyze(spec, args.max_line_bytes)
            except (InputIOError, InvalidInputError) as e:
                _diag(f"runlens: error: {safe(e)}\n")
                _write(sys.stdout, f"failed     {safe(_label(spec))}\n")
                worst = max(worst, e.exit_code)  # 4 (I/O) outranks 3 (no usable records)
                continue
            status = store.add_run(s)
            r = s["run"]
            digest = r["sha256"]
            if status == "unchanged":
                r = store.stored_run(digest)
                if r is None:
                    raise DatabaseError("indexed run disappeared during import")
            _write(sys.stdout, f"{status:<10} {digest[:12]}  {safe(r['attempt_count'])} attempt(s)  "
                               f"{safe(r['status'])}/{safe(r['cause'])}  {safe(_label(spec))}\n")
    finally:
        store.close()
    return worst


def _list(args) -> int:
    store = Store.open(args.db, create=False)
    try:
        rows = store.list_runs(status=args.status, model=args.model, limit=args.limit)
    finally:
        store.close()
    if args.format == "json":
        text = to_json({"schema": "runlens.list.v1", "runs": rows})
    else:
        text = list_text(rows)
    _emit(text, args.output, args.db)
    return 0


def _report(args) -> int:
    store = Store.open(args.db, create=False)
    try:
        rep = store.report(status=args.status, model=args.model)
    finally:
        store.close()
    if args.format == "json":
        text = to_json(rep)
    elif args.format == "csv":
        text = report_csv(rep)
    else:
        text = report_text(rep)
    _emit(text, args.output, args.db)
    return 0


COMMANDS = {"summarize": _summarize, "import": _import, "list": _list, "report": _report}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # --help / --version (0) or usage error (2)
        return e.code if isinstance(e.code, int) else 0
    try:
        return COMMANDS[args.command](args)
    except RunLensError as e:
        _diag(f"runlens: error: {safe(e)}\n")  # messages may echo user-supplied paths
        return e.exit_code
    except KeyboardInterrupt:
        _diag("runlens: interrupted\n")
        return 130
