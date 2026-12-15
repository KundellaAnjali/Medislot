from datetime import datetime

from botocore.exceptions import ClientError


MAX_ACTIVE_WAITLISTS = 5
CAPACITY_TOKEN_STATUS = "CAPACITY_RESERVED"


def capacity_token_slot_id(patient_id, index):
    return -(int(patient_id) * MAX_ACTIVE_WAITLISTS + int(index) + 1)


def capacity_token_item(patient_id, slot_id, waitlist_id, index):
    token_slot_id = capacity_token_slot_id(patient_id, index)
    return {
        "slot_id": token_slot_id,
        "patient_id": int(patient_id),
        "status": CAPACITY_TOKEN_STATUS,
        "waitlist_id": str(waitlist_id),
        "waitlist_slot_id": int(slot_id),
        "capacity_token_index": int(index),
    }


def capacity_token_delete_action(entry, table_name):
    token_slot_id = entry.get("capacity_token_slot_id")
    if token_slot_id is None:
        return None
    return {
        "Delete": {
            "TableName": table_name,
            "Key": {
                "slot_id": {"N": str(int(token_slot_id))},
                "patient_id": {"N": str(int(entry["patient_id"]))},
            },
            "ConditionExpression": (
                "waitlist_id = :waitlist_id AND #status = :reserved"
            ),
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":waitlist_id": {"S": str(entry["waitlist_id"])},
                ":reserved": {"S": CAPACITY_TOKEN_STATUS},
            },
        }
    }


def reserve_existing_capacity(client, table_name, waitlists, entry, now):
    patient_id = int(entry["patient_id"])
    waitlist_id = str(entry["waitlist_id"])
    if not _is_active_future_entry(entry, now):
        return None

    assigned_token = entry.get("capacity_token_slot_id")
    if assigned_token is not None:
        token = client.get_item(
            TableName=table_name,
            Key={
                "slot_id": {"N": str(int(assigned_token))},
                "patient_id": {"N": str(patient_id)},
            },
            ConsistentRead=True,
        ).get("Item")
        if token and token.get("waitlist_id", {}).get("S") == waitlist_id:
            return int(assigned_token)
        if token:
            raise RuntimeError(
                f"Waitlist capacity token is assigned to another entry: {waitlist_id}"
            )
        token_index = (
            -int(assigned_token) - patient_id * MAX_ACTIVE_WAITLISTS - 1
        )
        if not 0 <= token_index < MAX_ACTIVE_WAITLISTS:
            raise RuntimeError(
                f"Waitlist entry has an invalid capacity token: {waitlist_id}"
            )
        _claim_existing_token(
            client,
            table_name,
            waitlists,
            entry,
            int(assigned_token),
            token_index,
            update_entry=False,
        )
        return int(assigned_token)

    for index in range(MAX_ACTIVE_WAITLISTS):
        token_slot_id = capacity_token_slot_id(patient_id, index)
        token = client.get_item(
            TableName=table_name,
            Key={
                "slot_id": {"N": str(token_slot_id)},
                "patient_id": {"N": str(patient_id)},
            },
            ConsistentRead=True,
        ).get("Item")
        if token:
            if token.get("waitlist_id", {}).get("S") == waitlist_id:
                _set_entry_token(client, table_name, waitlists, entry, token_slot_id, index)
                return token_slot_id
            continue
        try:
            _claim_existing_token(
                client,
                table_name,
                waitlists,
                entry,
                token_slot_id,
                index,
                update_entry=True,
            )
            return token_slot_id
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != (
                "TransactionCanceledException"
            ):
                raise
            current = waitlists.get_item(
                Key={
                    "slot_id": int(entry["slot_id"]),
                    "patient_id": patient_id,
                },
                ConsistentRead=True,
            ).get("Item")
            if not current or current.get("waitlist_id") != waitlist_id:
                return None
            current_token = current.get("capacity_token_slot_id")
            if current_token is not None:
                return int(current_token)
    return None


def _claim_existing_token(
    client,
    table_name,
    waitlists,
    entry,
    token_slot_id,
    index,
    *,
    update_entry,
):
    token = capacity_token_item(
        entry["patient_id"], entry["slot_id"], entry["waitlist_id"], index
    )
    transact_items = [
        {
            "Put": {
                "TableName": table_name,
                "Item": {
                    name: _attribute_value(value)
                    for name, value in token.items()
                },
                "ConditionExpression": "attribute_not_exists(slot_id)",
            }
        }
    ]
    if update_entry:
        transact_items.append(
            {
                "Update": {
                    "TableName": table_name,
                    "Key": {
                        "slot_id": {"N": str(int(entry["slot_id"]))},
                        "patient_id": {"N": str(int(entry["patient_id"]))},
                    },
                    "UpdateExpression": (
                        "SET capacity_token_slot_id = :token, "
                        "capacity_token_index = :index"
                    ),
                    "ConditionExpression": (
                        "waitlist_id = :waitlist_id "
                        "AND #status IN (:waiting, :offered) "
                        "AND attribute_not_exists(capacity_token_slot_id)"
                    ),
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        ":token": {"N": str(token_slot_id)},
                        ":index": {"N": str(index)},
                        ":waitlist_id": {"S": str(entry["waitlist_id"])},
                        ":waiting": {"S": "WAITING"},
                        ":offered": {"S": "OFFERED"},
                    },
                }
            }
        )
    else:
        transact_items.append(
            {
                "ConditionCheck": {
                    "TableName": table_name,
                    "Key": {
                        "slot_id": {"N": str(int(entry["slot_id"]))},
                        "patient_id": {"N": str(int(entry["patient_id"]))},
                    },
                    "ConditionExpression": (
                        "waitlist_id = :waitlist_id "
                        "AND capacity_token_slot_id = :token "
                        "AND #status IN (:waiting, :offered)"
                    ),
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        ":token": {"N": str(token_slot_id)},
                        ":waitlist_id": {"S": str(entry["waitlist_id"])},
                        ":waiting": {"S": "WAITING"},
                        ":offered": {"S": "OFFERED"},
                    },
                }
            }
        )
    client.transact_write_items(TransactItems=transact_items)


def _set_entry_token(client, table_name, waitlists, entry, token_slot_id, index):
    try:
        client.update_item(
            TableName=table_name,
            Key={
                "slot_id": {"N": str(int(entry["slot_id"]))},
                "patient_id": {"N": str(int(entry["patient_id"]))},
            },
            UpdateExpression=(
                "SET capacity_token_slot_id = :token, "
                "capacity_token_index = :index"
            ),
            ConditionExpression=(
                "waitlist_id = :waitlist_id "
                "AND #status IN (:waiting, :offered) "
                "AND attribute_not_exists(capacity_token_slot_id)"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":token": {"N": str(token_slot_id)},
                ":index": {"N": str(index)},
                ":waitlist_id": {"S": str(entry["waitlist_id"])},
                ":waiting": {"S": "WAITING"},
                ":offered": {"S": "OFFERED"},
            },
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != (
            "ConditionalCheckFailedException"
        ):
            raise
        current = waitlists.get_item(
            Key={
                "slot_id": int(entry["slot_id"]),
                "patient_id": int(entry["patient_id"]),
            },
            ConsistentRead=True,
        ).get("Item")
        if not current or current.get("waitlist_id") != entry["waitlist_id"]:
            return
        if int(current.get("capacity_token_slot_id", 0)) != token_slot_id:
            raise RuntimeError(
                f"Waitlist entry has conflicting capacity token: {entry['waitlist_id']}"
            ) from error


def _attribute_value(value):
    if isinstance(value, bool):
        return {"BOOL": value}
    if isinstance(value, int):
        return {"N": str(value)}
    return {"S": str(value)}


def _is_active_future_entry(entry, now):
    if entry.get("status") not in {"WAITING", "OFFERED"}:
        return False
    start_time = entry.get("slot_start_time")
    return bool(start_time and datetime.fromisoformat(str(start_time)) > now)


def release_stale_capacity_token(client, waitlists, token, patient_id, now):
    waitlist_id = token.get("waitlist_id", {}).get("S")
    slot_id = token.get("waitlist_slot_id", {}).get("N")
    if not waitlist_id or not slot_id:
        raise RuntimeError("Waitlist capacity token is missing its entry reference.")
    entry = waitlists.get_item(
        Key={"slot_id": int(slot_id), "patient_id": int(patient_id)},
        ConsistentRead=True,
    ).get("Item")
    is_active = bool(
        entry
        and entry.get("waitlist_id") == waitlist_id
        and entry.get("status") in {"WAITING", "OFFERED"}
        and datetime.fromisoformat(str(entry["slot_start_time"])) > now
    )
    if is_active:
        return False
    try:
        client.delete_item(
            TableName=waitlists.name,
            Key={
                "slot_id": token["slot_id"],
                "patient_id": {"N": str(int(patient_id))},
            },
            ConditionExpression=(
                "waitlist_id = :waitlist_id AND #status = :reserved"
            ),
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":waitlist_id": {"S": waitlist_id},
                ":reserved": {"S": CAPACITY_TOKEN_STATUS},
            },
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != (
            "ConditionalCheckFailedException"
        ):
            raise
    return True
