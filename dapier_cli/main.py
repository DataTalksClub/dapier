"""`dapier` command line interface: argument handling and error mapping.

Parser registration and per-noun dispatch live in dapier_cli.cli; command
implementations live in dapier_cli.commands.
"""

import sys

from . import auth, config, usagelog
from .api import ApiError
from .cli import build_parser, dispatch


def main(argv=None):
    # Redirected Windows streams otherwise use the legacy locale encoding.
    # Keep JSON, message bodies and diagnostics lossless in pipes and files.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", line_buffering=True)
    raw = list(sys.argv[1:] if argv is None else argv)
    # Split the child command on the first `--` before argparse sees it, so
    # child flags never confuse option parsing (nargs=REMAINDER would swallow
    # our own options).
    child = None
    if "--" in raw:
        index = raw.index("--")
        raw, child = raw[:index], raw[index + 1:]
    # Every invocation leaves one line in the local usage log (see
    # dapier_cli/usagelog.py) — including rejected and crashed ones.
    usagelog.begin(raw, child)
    parser = None
    code = None
    try:
        parser = build_parser()
        code = _run(parser, raw, child)
        return code
    except SystemExit as exc:
        code = exc.code
        raise
    except KeyboardInterrupt:
        code = 130
        usagelog.note_error("interrupted")
        raise
    except BaseException as exc:
        code = 1
        usagelog.note_error(f"exception:{type(exc).__name__}", str(exc))
        raise
    finally:
        usagelog.finish(code, parser)


def _run(parser, raw, child):
    args = parser.parse_args(raw)
    usagelog.note_parsed(parser, args)
    api_url = config.api_url(args.api_url)
    debug = args.debug
    try:
        return dispatch(args, api_url, debug, child=child)
    except ApiError as exc:
        usagelog.note_error(usagelog.api_error_class(exc), str(exc), exc.status)
        print(f"Error: {exc}")
        if exc.status == 401:
            return 3
        if exc.status in (403, 404):
            return 4
        return 5
    except auth.LoginError as exc:
        usagelog.note_error("login_error", str(exc))
        print(f"Error: {exc}")
        return 3
    return 2


if __name__ == "__main__":
    sys.exit(main())
