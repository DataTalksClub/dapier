"""Create a credential key file, or open every stored credential with one."""

import argparse
import json

import psycopg

from src.dapier.postgres.credentials import KeyFileError, check, create_key_file, load_codec


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="write a new key file")
    create.add_argument("path")
    create.add_argument("--name", required=True, help="key ID stored with each row")
    verify = commands.add_parser("check", help="open every stored credential and print counts per key")
    verify.add_argument("path")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            print(create_key_file(args.path, args.name))
        else:
            print(json.dumps(check(lambda: psycopg.connect(connect_timeout=10), load_codec(args.path))))
    except FileExistsError:
        parser.exit(1, "The key file already exists\n")
    except (KeyFileError, OSError, psycopg.Error) as error:
        parser.exit(1, f"{error if isinstance(error, KeyFileError) else type(error).__name__}\n")


if __name__ == "__main__":
    main()
