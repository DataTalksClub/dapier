"""The `dapier gsc` noun: Google Search Console over /api/agent/gsc/*."""

from .. import commands

GROUPS = ("gsc",)

EPILOG = """examples:
  dapier gsc accounts
  dapier gsc sites --account alexey.s.grigoriev@gmail.com
  dapier gsc query --account alexey.s.grigoriev@gmail.com --site sc-domain:datatalks.club \\
      --start-date 2026-11-01 --end-date 2026-11-28 --dims query,page --limit 100 --json
  dapier gsc sitemaps list --account alexey.s.grigoriev@gmail.com --site sc-domain:datatalks.club --json
  dapier gsc sitemaps submit --account alexey.s.grigoriev@gmail.com --site sc-domain:datatalks.club \\
      --sitemap https://datatalks.club/sitemap.xml --json
  dapier gsc inspect https://datatalks.club/ --account alexey.s.grigoriev@gmail.com \\
      --site sc-domain:datatalks.club --json

--account is required on every operation except accounts; use the verified
email or connection id. The only write is `sitemaps submit` (needs the
webmasters scope, not webmasters.readonly); no site add/delete or sitemap delete."""

COMMANDS = ("accounts", "sites", "query", "sitemaps", "inspect")


def register(sub):
    import argparse

    p = sub.add_parser(
        "gsc",
        help="Google Search Console over a stored connection: "
        "searchanalytics.query, sitemaps list/submit, URL inspection",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sp = p.add_subparsers(dest="command", required=True)

    acc = sp.add_parser("accounts", help="List Google accounts serving Search Console")
    acc.add_argument("--json", action="store_true")

    sites = sp.add_parser("sites", help="List verified Search Console properties")
    sites.add_argument("--account", required=True)
    sites.add_argument("--json", action="store_true")

    query = sp.add_parser("query", help="Run searchanalytics.query (read-only)")
    query.add_argument("--account", required=True)
    query.add_argument("--site", required=True, help="Property URI, e.g. sc-domain:datatalks.club")
    query.add_argument("--start-date", required=True, help="Start date (YYYY-MM-DD)")
    query.add_argument("--end-date", required=True, help="End date (YYYY-MM-DD)")
    query.add_argument("--dims", default=None,
                       help="Comma-separated dimensions (query,page,date,country,device)")
    query.add_argument("--dim", action="append", default=[],
                       choices=["query", "page", "date", "country", "device", "searchAppearance"],
                       help="Dimension (repeatable)")
    query.add_argument("--limit", type=int, default=1000, help="Row limit (1..25000, default 1000)")
    query.add_argument("--start-row", type=int, default=0, help="Zero-based row offset")
    query.add_argument("--search-type", default="web",
                       choices=["web", "image", "video", "news", "discover", "googleNews"])
    query.add_argument("--aggregation-type", default=None)
    query.add_argument("--data-state", default=None)
    query.add_argument("--json", action="store_true")
    query.add_argument("--preview", action="store_true",
                       help="Print the exact request body and exit — nothing is sent")

    sitemaps = sp.add_parser("sitemaps", help="List or submit sitemaps")
    sitemaps_sp = sitemaps.add_subparsers(dest="sitemaps_command", required=True)
    sm_list = sitemaps_sp.add_parser("list", help="List sitemaps for a property")
    sm_list.add_argument("--account", required=True)
    sm_list.add_argument("--site", required=True, help="Property URI, e.g. sc-domain:datatalks.club")
    sm_list.add_argument("--sitemap-index", default=None)
    sm_list.add_argument("--json", action="store_true")
    sm_submit = sitemaps_sp.add_parser(
        "submit", help="Submit or resubmit a sitemap (write; needs the webmasters scope)")
    sm_submit.add_argument("--account", required=True)
    sm_submit.add_argument("--site", required=True, help="Property URI, e.g. sc-domain:datatalks.club")
    sm_submit.add_argument("--sitemap", required=True, help="Full sitemap URL")
    sm_submit.add_argument("--json", action="store_true")
    sm_submit.add_argument("--preview", action="store_true",
                           help="Print the exact request body and exit — nothing is sent")

    inspect = sp.add_parser("inspect", help="Inspect a URL via URL Inspection API")
    inspect.add_argument("url", help="Full URL to inspect")
    inspect.add_argument("--account", required=True)
    inspect.add_argument("--site", required=True, help="Property URI, e.g. sc-domain:datatalks.club")
    inspect.add_argument("--language-code", default=None)
    inspect.add_argument("--json", action="store_true")
    inspect.add_argument("--preview", action="store_true",
                         help="Print the exact request body and exit — nothing is sent")


def run(args, api_url, debug, child=None):
    c = commands
    account = getattr(args, "account", None)
    if args.command == "accounts":
        return c.gsc_accounts(api_url, as_json=args.json, debug=debug)
    if args.command == "sites":
        return c.gsc_sites(api_url, account=account, as_json=args.json, debug=debug)
    if args.command == "query":
        return c.gsc_query(
            api_url, account=account, site=args.site,
            start_date=args.start_date, end_date=args.end_date,
            dims=args.dims, dim=args.dim, limit=args.limit,
            start_row=args.start_row, search_type=args.search_type,
            aggregation_type=args.aggregation_type, data_state=args.data_state,
            as_json=args.json, preview=args.preview, debug=debug,
        )
    if args.command == "sitemaps":
        if args.sitemaps_command == "list":
            return c.gsc_sitemaps_list(
                api_url, account=account, site=args.site,
                sitemap_index=args.sitemap_index, as_json=args.json, debug=debug,
            )
        if args.sitemaps_command == "submit":
            return c.gsc_sitemaps_submit(
                api_url, account=account, site=args.site, sitemap=args.sitemap,
                as_json=args.json, preview=args.preview, debug=debug,
            )
        return 2
    if args.command == "inspect":
        return c.gsc_inspect(
            api_url, account=account, site=args.site, url=args.url,
            language_code=args.language_code, as_json=args.json,
            preview=args.preview, debug=debug,
        )
    return 2
