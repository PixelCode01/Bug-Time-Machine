"""DynamoDB helpers: Decimal conversion and conditional status transitions."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from botocore.exceptions import ClientError

from shared.constants import Status
from shared.ids import utc_now_iso


class InvalidTransitionError(Exception):
    def __init__(self, crash_id: str, target: Status) -> None:
        super().__init__(f"{crash_id}: transition to {target} not allowed from current status")
        self.crash_id = crash_id
        self.target = target


def to_ddb(value: Any) -> Any:
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: to_ddb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_ddb(v) for v in value]
    return value


def from_ddb(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: from_ddb(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_ddb(v) for v in value]
    return value


def crash_key(crash_id: str) -> dict[str, str]:
    return {"pk": f"CRASH#{crash_id}", "sk": "META"}


def transition(
    table: Any,
    crash_id: str,
    *,
    allowed_from: Sequence[Status],
    to: Status,
    actor: str,
    set_fields: Mapping[str, Any] | None = None,
    remove_fields: Sequence[str] = (),
) -> None:
    """Move a crash to ``to``. Being in ``to`` already is accepted, so retries are safe."""
    now = utc_now_iso()
    names: dict[str, str] = {"#status": "status"}
    values: dict[str, Any] = {
        ":to": to.value,
        ":now": now,
        ":empty": [],
        ":h": [{"status": to.value, "at": now, "actor": actor}],
    }
    sets = [
        "#status = :to",
        "updated_at = :now",
        "history = list_append(if_not_exists(history, :empty), :h)",
    ]
    for i, (field, field_value) in enumerate((set_fields or {}).items()):
        names[f"#f{i}"] = field
        values[f":v{i}"] = to_ddb(field_value)
        sets.append(f"#f{i} = :v{i}")
    expression = "SET " + ", ".join(sets)
    if remove_fields:
        removes = []
        for j, field in enumerate(remove_fields):
            names[f"#r{j}"] = field
            removes.append(f"#r{j}")
        expression += " REMOVE " + ", ".join(removes)
    allowed = list(dict.fromkeys([*allowed_from, to]))
    placeholders = []
    for k, status in enumerate(allowed):
        values[f":s{k}"] = status.value
        placeholders.append(f":s{k}")
    try:
        table.update_item(
            Key=crash_key(crash_id),
            UpdateExpression=expression,
            ConditionExpression=f"#status IN ({', '.join(placeholders)})",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
    except ClientError as err:
        if err.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            raise InvalidTransitionError(crash_id, to) from err
        raise
