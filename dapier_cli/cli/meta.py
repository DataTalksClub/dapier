"""The `dapier meta` noun for Meta Marketing API operations."""

from .. import commands

GROUPS = ("meta",)

LISTS = {
    "accounts": "List accessible ad accounts and their businesses",
    "datasets": "List the ad account's pixels and pixel-backed datasets",
    "campaigns": "List campaigns",
    "adsets": "List ad sets",
    "ads": "List ads",
    "audiences": "List custom audiences",
}
CREATES = {
    "campaign": "campaigns",
    "adset": "adsets",
    "ad": "ads",
}


def register(sub):
    parser = sub.add_parser("meta", help="Meta Marketing API using the stored Meta credential")
    operations = parser.add_subparsers(dest="command", required=True)
    operations.add_parser("whoami", help="Verify the saved token and show its identity and ad accounts")
    for action, help_text in LISTS.items():
        listing = operations.add_parser(action, help=help_text)
        if action != "accounts":
            listing.add_argument("--ad-account-id", required=True)
        listing.add_argument("--limit", type=int, help="Page size, 1–100 (default 25)")
        listing.add_argument("--after", help="Continue from the after cursor in a previous response")

    audience = operations.add_parser("create-audience", help="Create a customer list custom audience")
    audience.add_argument("--ad-account-id", required=True)
    audience.add_argument("--name", required=True)
    audience.add_argument("--description")
    audience.add_argument("--customer-file-source", required=True, choices=(
        "USER_PROVIDED_ONLY", "PARTNER_PROVIDED_ONLY", "BOTH_USER_AND_PARTNER_PROVIDED",
    ))

    upload = operations.add_parser("upload-audience", help="Add SHA-256 email hashes to an existing audience")
    upload.add_argument("--audience-id", required=True)
    upload.add_argument("--file", required=True, help="One SHA-256 email hash per line, or - for stdin")

    for noun in CREATES:
        create = operations.add_parser(f"create-{noun}", help=f"Create a PAUSED {noun}")
        create.add_argument("--ad-account-id", required=True)
        create.add_argument("--file", required=True, help="Meta fields as a JSON object, or - for stdin")


def run(args, api_url, debug, child=None):
    action = args.command
    if action == "whoami":
        return commands.meta_request(api_url, "GET", action, {}, debug=debug)
    if action in LISTS:
        query = {"limit": args.limit, "after": args.after, "ad_account_id": getattr(args, "ad_account_id", None)}
        return commands.meta_request(api_url, "GET", action, query, debug=debug)
    if action == "create-audience":
        body = {"ad_account_id": args.ad_account_id, "name": args.name,
                "customer_file_source": args.customer_file_source}
        if args.description is not None:
            body["description"] = args.description
        return commands.meta_request(api_url, "POST", "audiences", body, debug=debug)
    if action == "upload-audience":
        return commands.meta_upload(api_url, args.audience_id, args.file, debug=debug)
    return commands.meta_create(api_url, CREATES[action.removeprefix("create-")],
                                args.ad_account_id, args.file, debug=debug)
