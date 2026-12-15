from boto3.dynamodb.conditions import Key


ACTIVE_WAITLIST_STATUSES = {"WAITING", "OFFERED"}


def first_active_waitlist_entry(waitlists, slot_id):
    parameters = {
        "KeyConditionExpression": Key("slot_id").eq(int(slot_id)),
        "ConsistentRead": True,
        "ProjectionExpression": "slot_id, patient_id, #status, waitlist_id",
        "ExpressionAttributeNames": {"#status": "status"},
    }
    while True:
        page = waitlists.query(**parameters)
        for entry in page.get("Items", []):
            if entry.get("status") in ACTIVE_WAITLIST_STATUSES:
                return entry
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return None
        parameters["ExclusiveStartKey"] = last_key
