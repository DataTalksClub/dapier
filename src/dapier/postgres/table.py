"""The boto3 DynamoDB table calls Dapier uses, on PostgreSQL.

Anything outside that subset raises instead of returning a guess.
"""

import base64
import operator
import re
from copy import deepcopy
from decimal import Decimal

from boto3.dynamodb.types import DYNAMODB_CONTEXT, TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from psycopg import sql
from psycopg.types.json import Jsonb
import psycopg


KEYS = {
    "ExecutionsTable": ("execution_id",),
    "TriggerInboxTable": ("inbox_id",),
    "CursorsTable": ("cursor_id",),
    "AuditTable": ("audit_id",),
    "HostTasksTable": ("task_id",),
    "GrantsTable": ("connection_id", "grantee"),
    "StorageTable": ("scope", "key"),
    "DeviceSessionsTable": ("pk",),
    "DigestsTable": ("scope", "key"),
    "TaskUsageTable": ("month", "workflow_id"),
    "PaidApiUsageTable": ("month", "request_key"),
    "ConnectionsTable": ("connection_id",),
    "CredentialsTable": ("credential_id",),
    "EmailFromTable": ("id",),
    "HookTriggersTable": ("hook_id",),
    "ScheduleTriggersTable": ("schedule_id",),
    "PollTriggersTable": ("poll_id",),
    "PublishedWorkflowsTable": ("workflow_id",),
    "ApiTokensTable": ("token_hash",),
}
INDEXES = {
    ("ExecutionsTable", "runs-by-run-id"): ("run_id",),
    ("ExecutionsTable", "runs-by-workflow-started"): ("workflow_id", "started_at"),
    ("TriggerInboxTable", "by-connector-received"): ("connector", "received_at"),
    ("HostTasksTable", "by-status"): ("status",),
    ("AuditTable", "by-time"): ("timestamp",),  # Not on DynamoDB. For newest().
}
WORKFLOW_PROJECTION = (
    "execution_id", "workflow_id", "started_at", "kind", "run_id", "action_id",
    "connector", "event_type", "status", "finished_at", "error", "resolved_at",
    "resolved_reason", "resolved_by", "retry_attempt", "duration_ms", "lease_until",
)
HOST_TASK_PROJECTION = ("task_id", "status", "kind", "engine", "requires", "created_at",
                        "lease_until", "notify_to", "notified_at")
INDEX_PROJECTIONS = {
    "runs-by-workflow-started": WORKFLOW_PROJECTION,
    "by-status": HOST_TASK_PROJECTION,
}
# What an index does not project and is most of a row. The database leaves it out.
UNPROJECTED = {"runs-by-workflow-started": ["input", "output"]}
TEXTS = {"equals": "lower({}) = lower(%s)", "starts": "starts_with(lower({}), lower(%s))",
         "contains": "strpos(lower({}), lower(%s)) > 0"}
MISSING = object()
SERIALIZER = TypeSerializer()
DESERIALIZER = TypeDeserializer()
COMPARISONS = {
    "=": operator.eq, "<>": operator.ne, "<": operator.lt, "<=": operator.le,
    ">": operator.gt, ">=": operator.ge,
}
TOKEN = re.compile(r"\s+|[#:]?[a-zA-Z0-9_]+|<=|>=|<>|[.(),=<>+]")


def _escape(text):
    return text.replace("\ue000", "\ue000E").replace("\0", "\ue0000")


def _unescape(text):
    return re.sub("\ue000([E0])", lambda match: "\0" if match[1] == "0" else "\ue000", text)


def _map_strings(value, transform):
    if isinstance(value, dict):
        return {transform(key): _map_strings(val, transform) for key, val in value.items()}
    if isinstance(value, list):
        return [_map_strings(val, transform) for val in value]
    return transform(value) if isinstance(value, str) else value


def _attribute(av, *, encode):
    tag, value = next(iter(av.items()))
    if tag in {"B", "BS"}:
        convert = (lambda data: base64.b64encode(data).decode("ascii")) if encode else base64.b64decode
        value = convert(value) if tag == "B" else [convert(member) for member in value]
    elif tag == "L":
        value = [_attribute(member, encode=encode) for member in value]
    elif tag == "M":
        value = {key: _attribute(member, encode=encode) for key, member in value.items()}
    return {tag: value}


def encode_item(item):
    av = {key: _attribute(SERIALIZER.serialize(value), encode=True) for key, value in item.items()}
    escaped = _has_nul(av)
    return (_map_strings(av, _escape) if escaped else av), escaped


def _has_nul(value):
    if isinstance(value, dict):
        return any("\0" in key or _has_nul(member) for key, member in value.items())
    if isinstance(value, list):
        return any(_has_nul(member) for member in value)
    return isinstance(value, str) and "\0" in value


def decode_item(av, escaped):
    if escaped:
        av = _map_strings(av, _unescape)
    return {key: DESERIALIZER.deserialize(_attribute(value, encode=False)) for key, value in av.items()}


def _get(item, path):
    for name in path:
        if not isinstance(item, dict):
            return MISSING
        item = item.get(name, MISSING)
    return item


class _Expression:
    def __init__(self, expression, names, values):
        tokens = TOKEN.findall(expression)
        if "".join(tokens) != expression:
            raise ValueError(f"Unsupported expression: {expression}")
        self.tokens = [token for token in tokens if not token.isspace()]
        self.pos = 0
        self.names = names or {}
        self.values = values or {}

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def take(self, expected=None):
        token = self.peek()
        if token is None or (expected is not None and token != expected):
            raise ValueError(f"Expected {expected or 'token'}, got {token}")
        self.pos += 1
        return token

    def accept(self, token):
        if self.peek() == token:
            self.pos += 1
            return True
        return False

    def finish(self):
        if self.peek() is not None:
            raise ValueError(f"Unsupported expression near {self.peek()}")

    def path(self):
        def name():
            token = self.take()
            if token.startswith("#"):
                return self.names[token]
            if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", token):
                return token
            raise ValueError(f"Unsupported attribute name {token}")

        path = [name()]
        while self.accept("."):
            path.append(name())
        return tuple(path)

    def operands(self, parse):
        result = [parse()]
        while self.accept(","):
            result.append(parse())
        return result

    def operand(self, functions):
        if self.peek() and self.peek().startswith(":"):
            return ("value", self.values[self.take()])
        if self.peek() in functions and self.tokens[self.pos + 1:self.pos + 2] == ["("]:
            function = self.take()
            self.take("(")
            args = self.operands(lambda: self.operand(functions))
            self.take(")")
            sizes = {"size": 1, "list_append": 2, "if_not_exists": 2}
            if len(args) != sizes[function]:
                raise ValueError(f"Invalid argument count for {function}")
            return (function, *args)
        return ("path", self.path())

    def predicate(self):
        if self.accept("("):
            result = self.condition()
            self.take(")")
            return result
        token = self.peek()
        arities = {"attribute_exists": 1, "attribute_not_exists": 1, "attribute_type": 2,
                   "begins_with": 2}
        if token in arities:
            self.take()
            self.take("(")
            args = self.operands(lambda: self.operand({"size"}))
            self.take(")")
            if len(args) != arities[token]:
                raise ValueError(f"Invalid argument count for {token}")
            return (token, *args)
        lhs = self.operand({"size"})
        op = self.take()
        if op == "IN":
            self.take("(")
            args = self.operands(lambda: self.operand(set()))
            self.take(")")
            if any(kind != "value" for kind, _ in args):
                raise ValueError("IN expects expression values")
            return (op, lhs, ("value", [value for _, value in args]))
        if op not in COMPARISONS:
            raise ValueError(f"Unsupported operator {op}")
        return (op, lhs, self.operand({"size"}))

    def condition(self):
        def conjunction():
            result = self.predicate()
            while self.accept("AND"):
                result = ("AND", result, self.predicate())
            return result

        result = conjunction()
        while self.accept("OR"):
            result = ("OR", result, conjunction())
        return result

    def updates(self):
        operations = []
        seen = set()
        while self.peek() is not None:
            clause = self.take()
            if clause not in {"SET", "ADD"} or clause in seen:
                raise ValueError(f"Unsupported update clause {clause}")
            seen.add(clause)

            def operation():
                path = self.path()
                if clause == "SET":
                    self.take("=")
                functions = {"if_not_exists", "list_append"}
                rhs = self.operand(functions)
                if clause == "SET" and self.accept("+"):
                    rhs = ("+", rhs, self.operand(functions))
                return (clause, path, rhs)

            operations.extend(self.operands(operation))
        if not operations:
            raise ValueError("Empty UpdateExpression")
        return operations


def _parse(expression, names, values, method):
    parser = _Expression(expression, names, values)
    result = getattr(parser, method)()
    parser.finish()
    return result


def _condition(expression, names, values):
    if expression is None:
        return None
    if isinstance(expression, str):
        return _parse(expression, names, values, "condition")
    parts = expression.get_expression()
    op, args = parts["operator"], parts["values"]
    if op in {"AND", "OR"}:
        return (op, *(_condition(arg, names, values) for arg in args))
    if op not in {*COMPARISONS, "attribute_exists", "attribute_not_exists", "attribute_type",
                  "begins_with", "IN"}:
        raise ValueError(f"Unsupported condition {op}")
    attr, *rest = args
    return (op, ("path", tuple(attr.name.split("."))), *(("value", val) for val in rest))


def _type(value):
    return next(iter(SERIALIZER.serialize(value))) if value is not MISSING else None


def _evaluate(node, item):
    op, *args = node
    if op == "path":
        return _get(item, args[0])
    if op == "value":
        return args[0]
    left = _evaluate(args[0], item)
    if op == "AND":
        return left and _evaluate(args[1], item)
    if op == "OR":
        return left or _evaluate(args[1], item)
    if op == "attribute_exists":
        return left is not MISSING
    if op == "attribute_not_exists":
        return left is MISSING
    if op == "size":
        return len(bytes_or_text(left)) if _type(left) in {"S", "B", "L", "M", "SS", "NS", "BS"} else MISSING
    right = _evaluate(args[1], item)
    if op == "if_not_exists":
        return right if left is MISSING else left
    if op == "list_append":
        return left + right
    if op == "+":
        if left is MISSING or right is MISSING:
            return MISSING
        if _type(left) != "N" or _type(right) != "N":
            raise ValueError("UpdateExpression can add only numbers")
        return DYNAMODB_CONTEXT.add(left, right)
    if op == "attribute_type":
        return _type(left) == right
    if op == "begins_with":
        return _type(left) == _type(right) and _type(left) in {"S", "B"} and bytes_or_text(
            left).startswith(bytes_or_text(right))
    if op == "IN":
        return any(_equal(left, choice) for choice in right)
    if left is MISSING or right is MISSING:
        return False
    if op == "=":
        return _equal(left, right)
    if op == "<>":
        return not _equal(left, right)
    return (_type(left) == _type(right) and _type(left) in {"S", "N", "B"}
            and COMPARISONS[op](bytes_or_text(left), bytes_or_text(right)))


def bytes_or_text(value):
    return bytes(value) if _type(value) == "B" else value


def _equal(left, right):
    if _type(left) != _type(right) or left is MISSING:
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    return left == right


def _assign(item, path, value, *, project=False):
    for name in path[:-1]:
        item = item.setdefault(name, {}) if project else item.get(name)
        if not isinstance(item, dict):
            raise ValueError("UpdateExpression parent is not a map")
    item[path[-1]] = value


def _paths(projection, names):
    if projection is None:
        return None
    parser = _Expression(projection, names, None)
    paths = parser.operands(parser.path)
    parser.finish()
    return paths


def _project(item, paths):
    if paths is None:
        return item
    projected = {}
    for path in paths:
        value = _get(item, path)
        if value is not MISSING:
            _assign(projected, path, value, project=True)
    return projected


def _return(mode, allowed, old, new=None, updated=None):
    if mode not in allowed:
        raise ValueError(f"Unsupported ReturnValues {mode}")
    item = {"ALL_OLD": old, "ALL_NEW": new, "UPDATED_NEW": updated}.get(mode)
    return {"Attributes": item} if item else {}


class PgTable:
    """One transaction per table call. Supply a context-managed connection factory."""

    def __init__(self, source, connect=psycopg.connect):
        self.source = source
        self.keys = KEYS[source]
        self.connect = connect

    def _identity(self, item):
        key = tuple(item[name] for name in self.keys)
        if any(not isinstance(value, str) or not value for value in key):
            raise ValueError("Primary keys must be nonempty strings")
        return (self.source, *(_escape(value) for value in key), *([""] if len(key) == 1 else []))

    def _read(self, conn, identity):
        row = conn.execute(
            "SELECT item, nul_escaped FROM dapier_v1.items WHERE source=%s AND pk=%s AND sk=%s",
            identity,
        ).fetchone()
        return decode_item(*row) if row else None

    def get_item(self, *, Key, ConsistentRead=False, ProjectionExpression=None,
                 ExpressionAttributeNames=None):
        paths = _paths(ProjectionExpression, ExpressionAttributeNames)
        with self.connect() as conn:
            item = self._read(conn, self._identity(Key))
        return {"Item": _project(item, paths)} if item is not None else {}

    def _write(self, operation, key, item=None, *, ConditionExpression=None,
               UpdateExpression=None, ExpressionAttributeNames=None,
               ExpressionAttributeValues=None, ReturnValues="NONE"):
        names, values = ExpressionAttributeNames, ExpressionAttributeValues
        condition = _condition(ConditionExpression, names, values)
        updates = _parse(UpdateExpression, names, values, "updates") if UpdateExpression is not None else None
        identity = self._identity(key)
        with self.connect() as conn, conn.pipeline(), conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (repr(identity),))
            # A separate read after the lock gets a fresh READ COMMITTED snapshot.
            needs_old = operation == "UpdateItem" or condition is not None or ReturnValues != "NONE"
            old = self._read(conn, identity) if needs_old else None
            if condition is not None and not _evaluate(condition, old or {}):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException",
                                             "Message": "The conditional request failed"}}, operation)
            allowed = {"NONE", "ALL_OLD"}
            changed = {}
            if operation == "UpdateItem":
                allowed |= {"ALL_NEW", "UPDATED_NEW"}
                baseline = old if old is not None else {name: key[name] for name in self.keys}
                item = deepcopy(baseline)
                for clause, path, rhs in updates:
                    if path[0] in self.keys:
                        raise ValueError("UpdateExpression cannot change a primary key")
                    value = _evaluate(rhs, baseline)
                    if clause == "ADD":
                        current = _get(baseline, path)
                        value = DYNAMODB_CONTEXT.add(Decimal(0) if current is MISSING else current, value)
                    if value is MISSING:
                        raise ValueError("UpdateExpression references a missing attribute")
                    _assign(item, path, value)
                    _assign(changed, path, value, project=True)
            result = _return(ReturnValues, allowed, old, item, changed)
            if item is None:
                conn.execute("DELETE FROM dapier_v1.items WHERE source=%s AND pk=%s AND sk=%s", identity)
                # Row security skips a row the role may not delete, without an error.
                if self._read(conn, identity) is not None:
                    raise ClientError({"Error": {"Code": "AccessDeniedException",
                                                 "Message": "This service may not delete the row"}}, operation)
            else:
                av, escaped = encode_item(item)
                conn.execute(
                    "INSERT INTO dapier_v1.items(source,pk,sk,item,nul_escaped) VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT (source,pk,sk) DO UPDATE SET item=EXCLUDED.item, nul_escaped=EXCLUDED.nul_escaped",
                    (*identity, Jsonb(av), escaped),
                )
            if "Attributes" in result:
                av, escaped = encode_item(result["Attributes"])
                result["Attributes"] = decode_item(av, escaped)
            return result

    def put_item(self, *, Item, ConditionExpression=None, ExpressionAttributeNames=None,
                 ExpressionAttributeValues=None, ReturnValues="NONE"):
        return self._write("PutItem", Item, Item, ConditionExpression=ConditionExpression,
                           ExpressionAttributeNames=ExpressionAttributeNames,
                           ExpressionAttributeValues=ExpressionAttributeValues, ReturnValues=ReturnValues)

    def update_item(self, *, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None, ReturnValues="NONE"):
        return self._write("UpdateItem", Key, UpdateExpression=UpdateExpression,
                           ConditionExpression=ConditionExpression, ExpressionAttributeNames=ExpressionAttributeNames,
                           ExpressionAttributeValues=ExpressionAttributeValues, ReturnValues=ReturnValues)

    def delete_item(self, *, Key, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None, ReturnValues="NONE"):
        return self._write("DeleteItem", Key, ConditionExpression=ConditionExpression,
                           ExpressionAttributeNames=ExpressionAttributeNames,
                           ExpressionAttributeValues=ExpressionAttributeValues, ReturnValues=ReturnValues)

    def query(self, *, KeyConditionExpression, IndexName=None, ScanIndexForward=True, **kwargs):
        if KeyConditionExpression is None:
            raise ValueError("Query requires KeyConditionExpression")
        return self._page(key_expression=KeyConditionExpression, index=IndexName,
                          forward=ScanIndexForward, **kwargs)

    def scan(self, **kwargs):
        return self._page(**kwargs)

    def newest(self, index, texts=(), since=None, **kwargs):
        """One page of the whole index, last entry first. DynamoDB has no such read.

        ``since`` is the first key to include. ``texts`` are ``(attributes, comparison, text)``:
        the attributes, joined by spaces, are equal to, start with or contain the text, whatever
        the case. The page has every such row, and may have a few others.
        """
        where, params = [], []
        if since is not None:
            where.append(sql.SQL('(dapier_v1.item_key(item, {}, nul_escaped) COLLATE "C") >= %s').format(
                sql.Literal(INDEXES[self.source, index][0])))
            params.append(_escape(since))
        for attributes, comparison, text in texts:
            # item_key for each attribute takes three times as long.
            joined = sql.SQL(" || ' ' || ").join(sql.SQL("coalesce(item #>> {}::text[], '')").format(
                sql.Literal([name, "S"])) for name in attributes)
            where.append(sql.SQL("(nul_escaped OR {})").format(sql.SQL(TEXTS[comparison]).format(joined)))
            params.append(text)
        return self._page(index=index, forward=False, extra=(where, params), **kwargs)

    def containing(self, keys, text):
        """Which of these partition keys have the text in their item, whatever the case of A to Z.

        It compares the stored JSON, so ``text`` must be plain: no quotes, separators or accents. The
        database reads the items and sends only keys. DynamoDB has no such read.
        """
        statement = """SELECT pk FROM dapier_v1.items WHERE source = %s AND pk = ANY(%s)
            AND (nul_escaped OR strpos(lower(item::text COLLATE "C"), lower(%s)) > 0)"""
        found = set()
        with self.connect() as conn:
            for start in range(0, len(keys), 1000):  # A third of a second each, far from the time limit.
                part = [_escape(key) for key in keys[start:start + 1000]]
                found.update(_unescape(key) for key, in conn.execute(statement, (self.source, part, text)))
        return found

    def oldest(self, index):
        """The first entry of the index, or None."""
        return next(iter(self._page(index=index, Limit=1)["Items"]), None)

    def index_values(self, index):
        """Every partition key in the index, in order. It reads one index entry for each."""
        present = sql.SQL("source = {} AND ").format(sql.Literal(self.source)) + sql.SQL(" AND ").join(
            sql.SQL("dapier_v1.item_key(item, {}, nul_escaped) IS NOT NULL").format(sql.Literal(name))
            for name in INDEXES[self.source, index])
        statement = sql.SQL("""
            WITH RECURSIVE found AS (
                (SELECT {key} AS value FROM dapier_v1.items WHERE {present} ORDER BY {key} LIMIT 1)
                UNION ALL
                SELECT (SELECT {key} FROM dapier_v1.items WHERE {present} AND {key} > found.value ORDER BY {key} LIMIT 1)
                FROM found WHERE found.value IS NOT NULL)
            SELECT value FROM found WHERE value IS NOT NULL""").format(present=present, key=sql.SQL(
                '(dapier_v1.item_key(item, {}, nul_escaped) COLLATE "C")').format(sql.Literal(INDEXES[self.source, index][0])))
        with self.connect() as conn:
            return [value for value, in conn.execute(statement)]

    def _page(self, *, key_expression=None, index=None, forward=True, Limit=None,
              ExclusiveStartKey=None, FilterExpression=None, ProjectionExpression=None,
              ExpressionAttributeNames=None, ExpressionAttributeValues=None, Select=None,
              ConsistentRead=False, extra=((), ())):
        if Limit is not None and (not isinstance(Limit, int) or Limit < 1):
            raise ValueError("Limit must be positive")
        if Select not in {None, "COUNT"}:
            raise ValueError(f"Unsupported Select {Select}")
        names, values = ExpressionAttributeNames, ExpressionAttributeValues
        paths = _paths(ProjectionExpression, names)
        condition = _condition(FilterExpression, names, values)
        index_keys = INDEXES[self.source, index] if index else ()
        order_keys = tuple(dict.fromkeys((*index_keys, *self.keys)))
        columns = dict(zip(self.keys, map(sql.Identifier, ["pk", "sk"])))
        where, params = [sql.SQL("source = %s")], [self.source]
        for name in index_keys:
            value = sql.SQL("dapier_v1.item_key(item, {}, nul_escaped)").format(sql.Literal(name))
            where.append(sql.SQL("{} IS NOT NULL").format(value))
            columns[name] = sql.SQL('({} COLLATE "C")').format(value)
        if key_expression is not None:
            ast = _condition(key_expression, names, values)
            terms = ast[1:] if ast[0] == "AND" else (ast,)
            valid_keys = index_keys or self.keys
            compared = set()
            for term in terms:
                if len(term) != 3:
                    raise ValueError("Unsupported key expression")
                op, left, right = term
                if (left[0] != "path" or len(left[1]) != 1 or right[0] != "value"
                        or not isinstance(right[1], str)):
                    raise ValueError("Unsupported key expression")
                name, value = left[1][0], right[1]
                if (name not in valid_keys or name in compared
                        or op not in {"=", "<", "<=", ">", ">=", "begins_with"}
                        or (name == valid_keys[0] and op != "=")):
                    raise ValueError("Unsupported key comparison")
                compared.add(name)
                value = _escape(value)
                if op == "begins_with":
                    where.append(sql.SQL("starts_with({}, %s)").format(columns[name]))
                else:
                    where.append(sql.SQL("{} {} %s").format(columns[name], sql.SQL(op)))
                params.append(value)
            if valid_keys[0] not in compared:
                raise ValueError("Query requires the partition key")
        where.extend(extra[0])
        params.extend(extra[1])
        direction = sql.SQL("ASC" if forward else "DESC")
        order = sql.SQL(", ").join(columns[name] for name in order_keys)
        if ExclusiveStartKey is not None:
            where.append(sql.SQL("({}) {} ({})").format(
                order, sql.SQL(">" if forward else "<"),
                sql.SQL(", ").join(sql.Placeholder() for _ in order_keys)))
            params.extend(_escape(ExclusiveStartKey[name]) for name in order_keys)
        # One bounded page, including a lookahead to detect another page.
        page_size = min(Limit, 500) if Limit is not None else 500
        statement = sql.SQL(
            "SELECT {},nul_escaped FROM dapier_v1.items WHERE {} ORDER BY {} LIMIT %s"
        ).format(sql.SQL("item - {}::text[]").format(sql.Literal(UNPROJECTED[index])) if index in UNPROJECTED
                 else sql.SQL("item"), sql.SQL(" AND ").join(where),
                 sql.SQL(", ").join(sql.SQL("{} {}").format(columns[name], direction) for name in order_keys))
        with self.connect() as conn:
            rows = conn.execute(statement, (*params, page_size + 1)).fetchall()
        evaluated = [decode_item(*row) for row in rows[:page_size]]
        if index in INDEX_PROJECTIONS:
            allowed = INDEX_PROJECTIONS[index]
            if paths is None:
                paths = [(name,) for name in allowed]
            if any(path[0] not in allowed for path in paths):
                raise ValueError("Attribute is not projected by the index")
        matches = [item for item in evaluated if condition is None or _evaluate(condition, item)]
        result = {"Count": len(matches), "ScannedCount": len(evaluated)}
        if Select != "COUNT":
            result["Items"] = [_project(item, paths) for item in matches]
        if len(rows) > page_size or (Limit is not None and len(evaluated) == Limit):
            result["LastEvaluatedKey"] = {name: evaluated[-1][name] for name in order_keys}
        return result


class PgDynamo:
    def __init__(self, connect=psycopg.connect):
        self.connect = connect

    def Table(self, name):
        return PgTable(name, self.connect)

    def pause_workflow(self, workflow_id, reason):
        """Pause one live workflow; its new revision, or None when there is nothing to pause."""
        # Neither character can go into the row as it is, see encode_item.
        reason = reason.replace("\x00", "").replace("\ue000", "")
        with self.connect() as conn:
            return conn.execute("SELECT dapier_v1.pause_workflow(%s,%s)", (workflow_id, reason)).fetchone()[0]

    def batch_get_item(self, *, RequestItems):
        responses = {}
        for name, request in RequestItems.items():
            unsupported = request.keys() - {"Keys", "ProjectionExpression", "ExpressionAttributeNames", "ConsistentRead"}
            if unsupported:
                raise ValueError("Unsupported BatchGetItem option")
            table = self.Table(name)
            keys = [table._identity(key)[1:] for key in request["Keys"]]
            paths = _paths(request.get("ProjectionExpression"), request.get("ExpressionAttributeNames"))
            if not keys:
                raise ValueError("BatchGetItem requires at least one key")
            placeholders = sql.SQL(", ").join(sql.SQL("(%s,%s)") for _ in keys)
            query = sql.SQL("SELECT item,nul_escaped FROM dapier_v1.items "
                            "WHERE source=%s AND (pk,sk) IN ({})").format(placeholders)
            with self.connect() as conn:
                rows = conn.execute(query, (name, *(value for key in keys for value in key)))
                responses[name] = [_project(decode_item(*row), paths) for row in rows]
        return {"Responses": responses, "UnprocessedKeys": {}}
