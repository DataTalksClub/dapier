"""The `dapier auth` noun: shared-issuer sign-in, status, logout."""

from .. import auth, config

GROUPS = ("auth",)


def register(sub):
    auth_p = sub.add_parser("auth", help="DTC sign-in (shared issuer, oauth.dtcdev.click)")
    auth_sub = auth_p.add_subparsers(dest="command", required=True)
    login_p = auth_sub.add_parser(
        "login", help="Sign in with the shared DTC issuer's device code (same as `dataops login`)")
    login_p.add_argument("--timeout", type=int, default=None,
                         help="Seconds to wait for approval (default: the code's lifetime)")
    auth_sub.add_parser("status", help="Show the stored session (no secrets)")
    auth_sub.add_parser("logout", help="Forget the stored session and revoke it at the issuer")


def run(args, api_url, debug=None, child=None):
    if args.command == "login":
        session = auth.login(api_url, timeout=args.timeout)
        print(f"Signed in as {session.get('email') or session.get('subject')}.")
        print(f"Session stored in {config.session_file()} (refreshable until the issuer revokes it).")
        return 0
    if args.command == "status":
        info = auth.describe(config.load_session())
        if not info["signed_in"]:
            print("Not signed in. Run `dapier auth login`.")
            return 3
        if info["expired"]:
            state = "expired; run `dapier auth login`"
        elif info["refreshable"]:
            state = f"valid ({info['kind']} {info['issuer']}, refreshable)"
        else:
            state = f"valid ({info['kind']})"
        print(f"Signed in as {info.get('email')} ({info.get('subject')}); session {state}.")
        return 0 if not info["expired"] else 3
    if args.command == "logout":
        stored = config.load_session()
        auth.revoke_session(api_url, stored)
        config.clear_session()
        print("Signed out.")
        return 0
    return 2
