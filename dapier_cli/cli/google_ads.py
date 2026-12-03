"""The `dapier google-ads` noun for read-only keyword planning."""

from .. import commands

GROUPS = ("google-ads",)


def register(sub):
    parser = sub.add_parser("google-ads", help="Google Ads Keyword Planner (read-only)")
    operations = parser.add_subparsers(dest="command", required=True)

    accounts = operations.add_parser("accounts", help="List Google Ads connections")
    accounts.add_argument("--json", action="store_true")

    customers = operations.add_parser("customers", help="List directly accessible Google Ads customers")
    customers.add_argument("--account", required=True, help="Verified Google email or connection ID")
    customers.add_argument("--json", action="store_true")

    ideas = operations.add_parser("ideas", help="Discover keyword ideas and their historical search volumes")
    ideas.add_argument("--url", help="Seed page URL, optionally combined with --keyword")
    ideas.add_argument("--page-size", type=int, help="Number of ideas per API page")
    ideas.add_argument("--page-token", help="Continue from nextPageToken in a previous JSON response")

    metrics = operations.add_parser("metrics", help="Get historical search volumes for known keywords")

    for operation in (ideas, metrics):
        operation.add_argument("--account", required=True, help="Verified Google email or connection ID")
        operation.add_argument("--customer-id", required=True, help="Google Ads customer ID")
        operation.add_argument("--login-customer-id", help="Manager customer ID when accessing a child account")
        operation.add_argument("--keyword", action="append", default=[], required=operation is metrics,
                               help="Keyword or phrase (repeatable)")
        operation.add_argument("--language", help="Google Ads language criterion ID (e.g. 1000 for English)")
        operation.add_argument("--geo-target-id", action="append", default=[],
                               help="Google Ads geographic criterion ID (repeatable)")
        operation.add_argument("--network", choices=("GOOGLE_SEARCH", "GOOGLE_SEARCH_AND_PARTNERS"),
                               help="Search network for historical metrics")
        formats = operation.add_mutually_exclusive_group()
        formats.add_argument("--json", action="store_const", const="json", dest="output",
                             help="Print the Google Ads response as JSON")
        formats.add_argument("--csv", action="store_const", const="csv", dest="output",
                             help="Export keyword results as CSV; follows all remaining idea pages")


def run(args, api_url, debug, child=None):
    if args.command == "accounts":
        return commands.google_ads_accounts(api_url, as_json=args.json, debug=debug)
    if args.command == "customers":
        return commands.google_ads_customers(api_url, account=args.account, as_json=args.json, debug=debug)

    body = {"account": args.account, "customer_id": args.customer_id}
    optional_fields = {
        "login_customer_id": args.login_customer_id,
        "keywords": args.keyword or None,
        "language": args.language,
        "geo_target_ids": args.geo_target_id or None,
        "network": args.network,
    }
    if args.command == "ideas":
        optional_fields.update(url=args.url, page_size=args.page_size, page_token=args.page_token)
    body.update({key: value for key, value in optional_fields.items() if value is not None})
    return commands.google_ads_keywords(api_url, args.command, body, output=args.output, debug=debug)
