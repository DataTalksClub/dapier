"""The `dapier dropbox` noun: upload a local file, download for verification,
over /api/agent/dropbox/* (server-side token)."""

from .. import commands

GROUPS = ("dropbox",)

EPILOG = """examples:
  dapier dropbox upload --folder /_dtc_paperwork/invoices --file ./invoice.pdf --filename 2026-11-19-vendor-301-2026.pdf
  dapier dropbox upload --path /_dtc_paperwork/invoices/name.pdf --file ./invoice.pdf
  dapier dropbox download --path /_dtc_paperwork/invoices/name.pdf --out ./verify.pdf
--connection defaults to dropbox; verify with:
  dapier connections discover dropbox files --path /_dtc_paperwork/invoices"""


def register(sub):
    import argparse

    p = sub.add_parser(
        "dropbox", help="Dropbox over a stored connection: upload a local file, "
        "download for verification (server-side token)",
        epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = p.add_subparsers(dest="command", required=True)

    upload = sp.add_parser("upload", help="Upload a local file (path, or '-' for stdin)")
    upload.add_argument("--connection", default=None,
                        help="Dropbox connection id (default: dropbox)")
    upload.add_argument("--file", required=True,
                        help="Local file to upload; '-' reads stdin")
    upload.add_argument("--path", default=None,
                        help="Full destination path (/folder/name.pdf)")
    upload.add_argument("--folder", default=None,
                        help="Destination folder (used with --filename)")
    upload.add_argument("--filename", default=None,
                        help="Destination filename (used with --folder; "
                             "defaults to the local basename)")
    upload.add_argument("--overwrite", action="store_true",
                        help="Replace the file at the destination instead of adding")
    upload.add_argument("--no-autorename", action="store_true",
                        help="Fail on conflict instead of auto-renaming")
    upload.add_argument("--json", action="store_true")
    upload.add_argument("--preview", action="store_true",
                        help="Print the exact request body and exit — nothing is sent")

    download = sp.add_parser("download", help="Download a file for verification")
    download.add_argument("--path", required=True, help="Dropbox source path")
    download.add_argument("--connection", default=None,
                          help="Dropbox connection id (default: dropbox)")
    download.add_argument("--out", default=None,
                          help="Output path (default: the file's name)")


def run(args, api_url, debug, child=None):
    c = commands
    as_json = getattr(args, "json", False)
    if args.command == "upload":
        return c.dropbox_upload(
            api_url, args.file, connection=args.connection, path=args.path,
            folder=args.folder, filename=args.filename, overwrite=args.overwrite,
            no_autorename=args.no_autorename, as_json=as_json,
            preview=args.preview, debug=debug)
    if args.command == "download":
        return c.dropbox_download(api_url, args.path, connection=args.connection,
                                  out=args.out, debug=debug)
    return 2
