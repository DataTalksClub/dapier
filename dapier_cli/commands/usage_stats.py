"""`dapier usage stats`: aggregates read back from the local usage log.

Reads only the file dapier_cli.usagelog writes on this machine; it makes no
API call.
"""

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from .. import usagelog
from .shared import print_json

__all__ = ["usage_stats"]

# Arguments that hold a search expression, in the order they are preferred.
QUERY_ARGS = ("query", "search", "keyword", "find")
# Gmail/Drive-style operators whose value is a small fixed vocabulary: the
# value is part of the shape, not data.
_ENUM_OPERATORS = frozenset(("is", "in", "has", "category", "label", "type", "mimetype"))
_TOKEN = re.compile(
    r'(?P<neg>-)?(?P<key>[A-Za-z_]+):(?P<val>"[^"]*"|\([^)]*\)|\{[^}]*\}|\S+)'
    r'|(?P<phrase>-?"[^"]*")'
    r"|(?P<word>\S+)")


def query_shape(query):
    """A query with its data replaced by placeholders.

    ``from:boss@x.com is:unread newer_than:7d invoice "q3 report"`` becomes
    ``from:<v> is:unread newer_than:<n>d <term> "<phrase>"`` — so queries that
    differ only in who or what they look for count as one shape.
    """
    parts = []
    for match in _TOKEN.finditer(str(query)):
        if match.group("key"):
            key = match.group("key").lower()
            value = match.group("val")
            if key in _ENUM_OPERATORS and re.fullmatch(r"[A-Za-z_/.-]+", value):
                shaped = value.lower()
            elif re.fullmatch(r"\d+[a-zA-Z]", value):
                shaped = "<n>" + value[-1].lower()
            elif re.fullmatch(r"\d{4}[/-]\d{1,2}[/-]\d{1,2}", value):
                shaped = "<date>"
            elif re.fullmatch(r"\d+", value):
                shaped = "<n>"
            else:
                shaped = "<v>"
            part = f"{match.group('neg') or ''}{key}:{shaped}"
        elif match.group("phrase"):
            part = ("-" if match.group("phrase").startswith("-") else "") + '"<phrase>"'
        else:
            word = match.group("word")
            part = word if word in ("OR", "AND", "(", ")", "{", "}") else "<term>"
        # A run of free words is one shape however many words it has.
        if part == "<term>" and parts and parts[-1] == "<term>":
            continue
        parts.append(part)
    return " ".join(parts) or "<empty>"


def _name(record):
    command = record.get("command") or "(unparsed)"
    sub = record.get("subcommand")
    return f"{command} {sub}" if sub else command


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def _duration(record):
    value = record.get("duration_ms")
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def aggregate(records, top=10, slow_ms=5000):
    """The stats payload for an iterable of usage records."""
    top = max(1, int(top))
    by_command = defaultdict(lambda: {"calls": 0, "errors": 0, "durations": [], "results": []})
    shapes = Counter()
    queries = Counter()
    errors = defaultdict(Counter)
    accounts = Counter()
    slow = []
    total = failed = 0
    first = last = None
    for record in records:
        total += 1
        ts = record.get("ts")
        first = first or ts
        last = ts or last
        name = _name(record)
        entry = by_command[name]
        entry["calls"] += 1
        duration = _duration(record)
        if duration is not None:
            entry["durations"].append(duration)
        count = record.get("result_count")
        if isinstance(count, int) and not isinstance(count, bool):
            entry["results"].append(count)
        if not record.get("ok"):
            failed += 1
            entry["errors"] += 1
            errors[record.get("error_class") or "unknown"][name] += 1
        args = record.get("args") if isinstance(record.get("args"), dict) else {}
        flags = " ".join(f"--{key.replace('_', '-')}" for key in sorted(args))
        shapes[f"{name} {flags}".strip()] += 1
        for key in QUERY_ARGS:
            if isinstance(args.get(key), str):
                queries[(name, query_shape(args[key]))] += 1
                break
        if record.get("account"):
            accounts[str(record["account"])] += 1
        if duration is not None and duration >= slow_ms:
            slow.append({
                "ts": ts, "command": name, "duration_ms": duration,
                "api_ms": record.get("api_ms"), "ok": bool(record.get("ok")),
                "error_class": record.get("error_class"),
                "result_count": record.get("result_count"),
                "account": record.get("account"),
            })

    def command_row(name, entry):
        durations, results = entry["durations"], entry["results"]
        return {
            "command": name, "calls": entry["calls"], "errors": entry["errors"],
            "error_rate": round(entry["errors"] / entry["calls"], 4),
            "p50_ms": _percentile(durations, 0.5), "p95_ms": _percentile(durations, 0.95),
            "max_ms": max(durations) if durations else None,
            "avg_results": round(sum(results) / len(results), 1) if results else None,
        }

    commands = sorted((command_row(name, entry) for name, entry in by_command.items()),
                      key=lambda row: (-row["calls"], row["command"]))
    return {
        "log_file": str(usagelog.log_file()),
        "first": first, "last": last,
        "total": total, "errors": failed,
        "error_rate": round(failed / total, 4) if total else 0.0,
        "top_commands": commands[:top],
        "error_rates": sorted((row for row in commands if row["errors"]),
                              key=lambda row: (-row["errors"], row["command"]))[:top],
        "command_shapes": [{"shape": shape, "calls": calls}
                           for shape, calls in shapes.most_common(top)],
        "query_shapes": [{"command": name, "shape": shape, "calls": calls}
                         for (name, shape), calls in queries.most_common(top)],
        "error_classes": [
            {"error_class": error_class, "calls": sum(counter.values()),
             "commands": dict(counter.most_common(3))}
            for error_class, counter in sorted(
                errors.items(), key=lambda item: (-sum(item[1].values()), item[0]))[:top]],
        "accounts": [{"account": account, "calls": calls}
                     for account, calls in accounts.most_common(top)],
        "slow_ms": slow_ms,
        "slow_count": len(slow),
        "slow_calls": sorted(slow, key=lambda row: -row["duration_ms"])[:top],
    }


def _ms(value):
    return "-" if value is None else f"{value / 1000:.1f}s" if value >= 1000 else f"{int(value)}ms"


def _percent(rate):
    return f"{rate * 100:.0f}%"


def usage_stats(days=30, top=10, slow_ms=5000, as_json=False):
    since = None
    if days and days > 0:
        since = datetime.now(timezone.utc) - timedelta(days=days)
    stats = aggregate(usagelog.read_records(since), top=top, slow_ms=slow_ms)
    stats["days"] = days if since else None
    if as_json:
        print_json(stats)
        return 0
    window = f"last {days} days" if since else "all time"
    print(f"Usage log: {stats['log_file']}")
    if not stats["total"]:
        state = "" if usagelog.enabled() else " Logging is off (DAPIER_USAGE_LOG=0)."
        print(f"No CLI invocations recorded ({window}).{state}")
        return 0
    print(f"{stats['total']} invocations ({window}; {stats['first']} .. {stats['last']}), "
          f"{stats['errors']} failed ({_percent(stats['error_rate'])})")

    print("\nTop commands")
    print(f"  {'COMMAND':32} {'CALLS':>6} {'ERR':>5} {'P50':>7} {'P95':>7} {'MAX':>7} {'AVG RESULTS':>11}")
    for row in stats["top_commands"]:
        results = "-" if row["avg_results"] is None else f"{row['avg_results']:g}"
        print(f"  {row['command'][:32]:32} {row['calls']:>6} {_percent(row['error_rate']):>5} "
              f"{_ms(row['p50_ms']):>7} {_ms(row['p95_ms']):>7} {_ms(row['max_ms']):>7} {results:>11}")

    print("\nCommon command shapes")
    for row in stats["command_shapes"]:
        print(f"  {row['calls']:>6}  {row['shape']}")

    if stats["query_shapes"]:
        print("\nCommon query shapes")
        for row in stats["query_shapes"]:
            print(f"  {row['calls']:>6}  {row['command']}: {row['shape']}")

    if stats["accounts"]:
        print("\nAccounts")
        for row in stats["accounts"]:
            print(f"  {row['calls']:>6}  {row['account']}")

    print("\nErrors")
    if not stats["error_classes"]:
        print("  none")
    for row in stats["error_classes"]:
        where = ", ".join(f"{name} x{calls}" for name, calls in row["commands"].items())
        print(f"  {row['calls']:>6}  {row['error_class']:20} {where}")
    if stats["error_rates"]:
        print("\nError rates")
        for row in stats["error_rates"]:
            print(f"  {_percent(row['error_rate']):>6}  {row['command']} "
                  f"({row['errors']}/{row['calls']} failed)")

    print(f"\nSlow calls (>= {_ms(slow_ms)}): {stats['slow_count']}")
    for row in stats["slow_calls"]:
        outcome = "ok" if row["ok"] else row["error_class"] or "failed"
        results = "" if row["result_count"] is None else f" results={row['result_count']}"
        print(f"  {_ms(row['duration_ms']):>7}  {row['ts']}  {row['command']}  "
              f"api={_ms(row['api_ms'])} {outcome}{results}")
    return 0
