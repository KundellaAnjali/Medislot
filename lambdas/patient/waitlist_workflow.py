import hashlib
import logging
import os
from datetime import datetime, timedelta

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

try:
    from .patient_workflow_common import (
        MINIMUM_WAITLIST_NOTICE_MINUTES,
        active_offer_lock_key,
        get_parameter,
        india_now,
        publish_event,
        publish_metric,
        slot_key,
        utc_now,
    )
    from .waitlist_capacity import capacity_token_delete_action
except ImportError:
    from patient_workflow_common import (
        MINIMUM_WAITLIST_NOTICE_MINUTES,
        active_offer_lock_key,
        get_parameter,
        india_now,
        publish_event,
        publish_metric,
        slot_key,
        utc_now,
    )
    from waitlist_capacity import capacity_token_delete_action


logger = logging.getLogger(__name__)
serializer = TypeSerializer()
client = boto3.client("dynamodb")
dynamodb = boto3.resource("dynamodb")
WAITLIST_TABLE = os.environ["WAITLIST_TABLE_NAME"]
OFFERS_TABLE = os.environ["WAITLIST_OFFERS_TABLE_NAME"]
SLOTS_TABLE = os.environ["SLOTS_TABLE_NAME"]
IDEMPOTENCY_TABLE = os.environ["IDEMPOTENCY_TABLE_NAME"]
waitlists = dynamodb.Table(WAITLIST_TABLE)
offers = dynamodb.Table(OFFERS_TABLE)
slots = dynamodb.Table(SLOTS_TABLE)


def av(value):
    return serializer.serialize(value)


def query_all(table, **parameters):
    items = []
    while True:
        page = table.query(**parameters)
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        parameters["ExclusiveStartKey"] = last_key


def query_slot_waitlist(slot_id):
    entries = query_all(
        waitlists,
        KeyConditionExpression=Key("slot_id").eq(slot_id),
        ConsistentRead=True,
    )
    return sorted(entries, key=lambda entry: entry["joined_at"])


def scan_all(table):
    items = []
    parameters = {}
    while True:
        page = table.scan(**parameters)
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        parameters["ExclusiveStartKey"] = last_key


def offer_id_for_waitlist(waitlist_id):
    digest = hashlib.sha256(str(waitlist_id).encode("utf-8")).hexdigest()
    return (int(digest[:16], 16) & ((1 << 63) - 1)) + 1


def within_minimum_notice(start_time, now=None):
    starts_at = datetime.fromisoformat(slot_key(start_time))
    return starts_at <= (now or india_now()) + timedelta(
        minutes=MINIMUM_WAITLIST_NOTICE_MINUTES
    )


def remove_waiting_entries_for_minimum_notice(doctor_id, slot_id, start_time):
    start_time = slot_key(start_time)
    entries = [
        entry
        for entry in query_slot_waitlist(slot_id)
        if entry.get("status") == "WAITING"
        and int(entry.get("doctor_id", -1)) == int(doctor_id)
        and slot_key(entry["slot_start_time"]) == start_time
    ]
    for entry in entries:
        publish_event(
            "WaitlistRemovedLateCutoff",
            {
                "notification_id": (
                    f"waitlist-late-cutoff-{entry['waitlist_id']}"
                ),
                "waitlist_id": entry["waitlist_id"],
                "patient_id": str(entry["patient_id"]),
                "doctor_id": str(doctor_id),
                "slot_id": str(slot_id),
                "slot_start_time": start_time,
                "consultation_type_id": int(entry["consultation_type_id"]),
                "reason": (
                    "The appointment is within the 60-minute minimum-notice "
                    "window or has already started, so a waitlist offer can "
                    "no longer be made."
                ),
                "status": "REMOVED",
            },
        )
    if entries:
        for entry in entries:
            transaction = [
                {
                    "Delete": {
                        "TableName": WAITLIST_TABLE,
                        "Key": {
                            "slot_id": {"N": str(int(entry["slot_id"]))},
                            "patient_id": {
                                "N": str(int(entry["patient_id"]))
                            },
                        },
                        "ConditionExpression": (
                            "waitlist_id = :waitlist_id "
                            "AND #status = :waiting"
                        ),
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":waitlist_id": {"S": str(entry["waitlist_id"])},
                            ":waiting": {"S": "WAITING"},
                        },
                    }
                }
            ]
            token_delete = capacity_token_delete_action(entry, WAITLIST_TABLE)
            if token_delete:
                transaction.append(token_delete)
            client.transact_write_items(TransactItems=transaction)
    return len(entries)


def promote_slot(detail):
    doctor_id = int(detail["doctor_id"])
    start_time = slot_key(detail["slot_start_time"])
    slot_id = int(detail["slot_id"])
    lock_key = {"doctor_id": doctor_id, "slot_start_time": start_time}
    slot = slots.get_item(Key=lock_key, ConsistentRead=True).get("Item")
    if not slot:
        logger.info(
            "Skipping waitlist promotion because the slot no longer exists: "
            "doctor_id=%s slot_id=%s start_time=%s",
            doctor_id,
            slot_id,
            start_time,
        )
        return {"success": True, "offer_id": None, "skipped": "SLOT_NOT_FOUND"}
    if (
        int(slot.get("slot_id", -1)) != slot_id
        or int(slot.get("status", 0)) != 1
    ):
        logger.info(
            "Skipping waitlist promotion because the slot is not active: "
            "doctor_id=%s slot_id=%s start_time=%s actual_slot_id=%s status=%s",
            doctor_id,
            slot_id,
            start_time,
            slot.get("slot_id"),
            slot.get("status"),
        )
        return {"success": True, "offer_id": None, "skipped": "SLOT_INACTIVE"}
    if within_minimum_notice(start_time):
        removed_count = remove_waiting_entries_for_minimum_notice(
            doctor_id, slot_id, start_time
        )
        logger.info(
            "Skipping waitlist promotion inside the minimum-notice window: "
            "doctor_id=%s slot_id=%s start_time=%s removed_waitlists=%s",
            doctor_id,
            slot_id,
            start_time,
            removed_count,
        )
        return {
            "success": True,
            "offer_id": None,
            "skipped": "MINIMUM_NOTICE_CUTOFF",
        }
    active_lock_key = active_offer_lock_key(doctor_id, start_time)
    active_lock = client.get_item(
        TableName=IDEMPOTENCY_TABLE,
        Key={"idempotency_key": {"S": active_lock_key}},
        ConsistentRead=True,
    ).get("Item")
    if active_lock:
        result = republish_active_offer(slot_id)
        if result is not None:
            return result
        logger.error(
            "Active waitlist offer lock has no offered entry: slot_id=%s",
            slot_id,
        )
        raise RuntimeError("The active waitlist offer lock has no offered entry.")

    if int(slot.get("booked_count", 0)) >= int(slot.get("capacity", 0)):
        return {
            "success": True,
            "offer_id": None,
            "skipped": "NO_AVAILABLE_CAPACITY",
        }

    queue = query_slot_waitlist(slot_id)
    for entry in queue:
        if entry.get("status") != "WAITING":
            continue
        now = utc_now()
        offer_id = offer_id_for_waitlist(entry["waitlist_id"])
        duration_minutes = get_parameter("WAITLIST_OFFER_DURATION_MINUTES")
        expires_at = int((now + timedelta(minutes=duration_minutes)).timestamp())
        offer = {
            "offer_id": offer_id,
            "patient_id": int(entry["patient_id"]),
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "slot_start_time": start_time,
            "consultation_type_id": int(entry["consultation_type_id"]),
            "waitlist_id": entry["waitlist_id"],
            "joined_at": entry["joined_at"],
            "status": "ACTIVE",
            "expires_at": expires_at,
        }
        try:
            now = utc_now()
            client.transact_write_items(
                TransactItems=[
                    {
                        "Put": {
                            "TableName": IDEMPOTENCY_TABLE,
                            "Item": {
                                "idempotency_key": {"S": active_lock_key},
                                "created_at": {"S": now.isoformat()},
                                "expires_at": {
                                    "N": str(
                                        int(
                                            (
                                                now
                                                + timedelta(
                                                    days=get_parameter(
                                                        "RESCHEDULE_IDEMPOTENCY_TTL_DAYS"
                                                    )
                                                )
                                            ).timestamp()
                                        )
                                    )
                                },
                            },
                            "ConditionExpression": (
                                "attribute_not_exists(idempotency_key)"
                            ),
                        }
                    },
                    {
                        "Update": {
                            "TableName": SLOTS_TABLE,
                            "Key": {
                                "doctor_id": {"N": str(doctor_id)},
                                "slot_start_time": {"S": start_time},
                            },
                            "UpdateExpression": (
                                "SET booked_count = booked_count + :one, "
                                "version = version + :one"
                            ),
                            "ConditionExpression": (
                                "#status = :active AND booked_count = :booked "
                                "AND version = :version AND booked_count < #capacity "
                            ),
                            "ExpressionAttributeNames": {
                                "#status": "status",
                                "#capacity": "capacity",
                            },
                            "ExpressionAttributeValues": {
                                ":one": {"N": "1"},
                                ":active": {"N": "1"},
                                ":booked": {"N": str(int(slot.get("booked_count", 0)))},
                                ":version": {"N": str(int(slot["version"]))},
                            },
                        }
                    },
                    {
                        "Put": {
                            "TableName": OFFERS_TABLE,
                            "Item": {name: av(value) for name, value in offer.items()},
                            "ConditionExpression": "attribute_not_exists(offer_id)",
                        }
                    },
                    {
                        "Update": {
                            "TableName": WAITLIST_TABLE,
                            "Key": {
                                "slot_id": {"N": str(slot_id)},
                                "patient_id": {"N": str(entry["patient_id"])},
                            },
                            "UpdateExpression": "SET #status = :offered",
                            "ConditionExpression": (
                                "waitlist_id = :waitlist_id AND #status = :waiting"
                            ),
                            "ExpressionAttributeNames": {"#status": "status"},
                            "ExpressionAttributeValues": {
                                ":offered": {"S": "OFFERED"},
                                ":waiting": {"S": "WAITING"},
                                ":waitlist_id": {"S": entry["waitlist_id"]},
                            },
                        }
                    },
                ]
            )
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") == "TransactionCanceledException":
                current_lock = client.get_item(
                    TableName=IDEMPOTENCY_TABLE,
                    Key={"idempotency_key": {"S": active_lock_key}},
                    ConsistentRead=True,
                ).get("Item")
                if current_lock:
                    result = republish_active_offer(slot_id)
                    if result is not None:
                        return result
                    raise RuntimeError(
                        "A waitlist offer lock exists without an offered entry."
                    )
                continue
            raise
        publish_metric("WaitlistPromotions")
        publish_unconfirmed_offer(
            {
                "doctor_id": doctor_id,
                "slot_start_time": start_time,
                "offer_id": offer_id,
                "expires_at": expires_at,
            }
        )
        return {"success": True, "offer_id": offer_id}
    return {"success": True, "offer_id": None}


def republish_active_offer(slot_id):
    queue = query_slot_waitlist(slot_id)
    offered_entry = next(
        (item for item in queue if item.get("status") == "OFFERED"),
        None,
    )
    if not offered_entry:
        return None
    return publish_unconfirmed_offer(
        {"offer_id": offer_id_for_waitlist(offered_entry["waitlist_id"])}
    )


def publish_unconfirmed_offer(lock):
    offer_id = int(lock["offer_id"])
    offer = offers.get_item(
        Key={"offer_id": offer_id}, ConsistentRead=True
    ).get("Item")
    if not offer:
        raise RuntimeError(f"Active waitlist offer {offer_id} was not found.")
    publish_event(
        "WaitlistHoldOfferIssued",
        {
            "notification_id": f"waitlist-offer-issued-{offer_id}",
            "offer_id": str(offer_id),
            "patient_id": str(offer["patient_id"]),
            "doctor_id": str(offer["doctor_id"]),
            "slot_id": str(offer["slot_id"]),
            "slot_start_time": offer["slot_start_time"],
            "expires_at": offer["expires_at"],
            "status": "ACTIVE",
        },
    )
    return {"success": True, "offer_id": offer_id}


def expire_offer(offer):
    return close_offer(offer, "EXPIRED")


def decline_offer(offer, patient_id):
    if int(offer.get("patient_id", -1)) != int(patient_id):
        return False
    return close_offer(offer, "DECLINED", expected_patient_id=patient_id)


def close_offer(offer, final_status, *, expected_patient_id=None):
    if final_status not in {"EXPIRED", "DECLINED"}:
        raise ValueError("Unsupported waitlist offer final status.")
    offer_id = int(offer["offer_id"])
    patient_id = int(offer["patient_id"])
    slot_id = int(offer["slot_id"])
    doctor_id = int(offer["doctor_id"])
    start_time = slot_key(offer["slot_start_time"])
    queue = query_slot_waitlist(slot_id)
    inside_minimum_notice = within_minimum_notice(start_time)
    if inside_minimum_notice:
        remove_waiting_entries_for_minimum_notice(
            doctor_id, slot_id, start_time
        )
    next_entry = (
        next(
            (item for item in queue if item.get("status") == "WAITING"),
            None,
        )
        if not inside_minimum_notice
        and datetime.fromisoformat(start_time) > india_now()
        else None
    )
    next_offer = None
    if next_entry:
        now = utc_now()
        next_offer_id = offer_id_for_waitlist(next_entry["waitlist_id"])
        expires_at = int(
            (
                now
                + timedelta(
                    minutes=get_parameter("WAITLIST_OFFER_DURATION_MINUTES")
                )
            ).timestamp()
        )
        next_offer = {
            "offer_id": next_offer_id,
            "patient_id": int(next_entry["patient_id"]),
            "doctor_id": doctor_id,
            "slot_id": slot_id,
            "slot_start_time": start_time,
            "consultation_type_id": int(next_entry["consultation_type_id"]),
            "waitlist_id": next_entry["waitlist_id"],
            "joined_at": next_entry["joined_at"],
            "status": "ACTIVE",
            "expires_at": expires_at,
        }
    active_lock_key = active_offer_lock_key(doctor_id, start_time)
    offer_condition = "#status = :active AND expires_at <= :now"
    offer_values = {
        ":final_status": {"S": final_status},
        ":active": {"S": "ACTIVE"},
        ":now": {"N": str(int(utc_now().timestamp()))},
    }
    if final_status == "DECLINED":
        offer_condition = "#status = :active AND expires_at > :now"
        offer_values[":declined_by"] = {"N": str(int(expected_patient_id))}
        offer_condition += " AND patient_id = :declined_by"
    transact_items = [
        {
            "Update": {
                "TableName": OFFERS_TABLE,
                "Key": {"offer_id": {"N": str(offer_id)}},
                "UpdateExpression": "SET #status = :final_status",
                "ConditionExpression": offer_condition,
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": offer_values,
            }
        },
        {
            "Delete": {
                "TableName": WAITLIST_TABLE,
                "Key": {
                        "slot_id": {"N": str(slot_id)},
                        "patient_id": {"N": str(patient_id)},
                },
                "ConditionExpression": "waitlist_id = :waitlist_id",
                "ExpressionAttributeValues": {
                        ":waitlist_id": {"S": offer["waitlist_id"]}
                },
            }
        },
        {
            "Update": {
                "TableName": SLOTS_TABLE,
                "Key": {
                        "doctor_id": {"N": str(doctor_id)},
                        "slot_start_time": {"S": start_time},
                },
                "UpdateExpression": (
                        "SET version = version + :one"
                        if next_offer
                        else "SET booked_count = booked_count - :one, "
                        "version = version + :one"
                ),
                "ConditionExpression": "booked_count >= :one",
                "ExpressionAttributeValues": {":one": {"N": "1"}},
            }
        },
    ]
    offered_entry = next(
        (
            entry
            for entry in queue
            if entry.get("waitlist_id") == offer["waitlist_id"]
        ),
        None,
    )
    if offered_entry:
        token_delete = capacity_token_delete_action(
            offered_entry, WAITLIST_TABLE
        )
        if token_delete:
            transact_items.append(token_delete)
    if next_offer:
        now = utc_now()
        transact_items.extend(
            [
                {
                        "Update": {
                            "TableName": IDEMPOTENCY_TABLE,
                            "Key": {"idempotency_key": {"S": active_lock_key}},
                            "UpdateExpression": "SET expires_at = :expires",
                            "ConditionExpression": (
                                "attribute_exists(idempotency_key)"
                            ),
                            "ExpressionAttributeValues": {
                                ":expires": {
                                    "N": str(
                                        int(
                                            (
                                                now
                                                + timedelta(
                                                    days=get_parameter(
                                                        "RESCHEDULE_IDEMPOTENCY_TTL_DAYS"
                                                    )
                                                )
                                            ).timestamp()
                                        )
                                    )
                                },
                            },
                        }
                },
                {
                        "Put": {
                            "TableName": OFFERS_TABLE,
                            "Item": {
                                name: av(value) for name, value in next_offer.items()
                            },
                            "ConditionExpression": "attribute_not_exists(offer_id)",
                        }
                },
                {
                        "Update": {
                            "TableName": WAITLIST_TABLE,
                            "Key": {
                                "slot_id": {"N": str(slot_id)},
                                "patient_id": {
                                    "N": str(next_entry["patient_id"])
                                },
                            },
                            "UpdateExpression": "SET #status = :offered",
                            "ConditionExpression": (
                                "waitlist_id = :waitlist_id AND #status = :waiting"
                            ),
                            "ExpressionAttributeNames": {"#status": "status"},
                            "ExpressionAttributeValues": {
                                ":offered": {"S": "OFFERED"},
                                ":waiting": {"S": "WAITING"},
                                ":waitlist_id": {"S": next_entry["waitlist_id"]},
                            },
                        }
                },
            ]
        )
    else:
        transact_items.append(
            {
                "Delete": {
                        "TableName": IDEMPOTENCY_TABLE,
                        "Key": {"idempotency_key": {"S": active_lock_key}},
                        "ConditionExpression": "attribute_exists(idempotency_key)",
                }
            }
        )
    try:
        client.transact_write_items(TransactItems=transact_items)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "TransactionCanceledException":
            latest = offers.get_item(
                Key={"offer_id": offer_id}, ConsistentRead=True
            ).get("Item")
            return bool(latest and latest.get("status") == final_status)
        raise
    if final_status == "EXPIRED":
        publish_metric("OffersExpired")
        publish_event(
            "OfferExpired",
            {
                "notification_id": f"waitlist-offer-expired-{offer_id}",
                "offer_id": str(offer_id),
                "patient_id": str(patient_id),
                "doctor_id": str(doctor_id),
                "slot_id": str(slot_id),
                "slot_start_time": start_time,
                "status": "EXPIRED",
            },
        )
    else:
        publish_metric("OffersDeclined")
    if next_offer:
        publish_metric("WaitlistPromotions")
        publish_unconfirmed_offer(
            {
                "doctor_id": doctor_id,
                "slot_start_time": start_time,
                "offer_id": next_offer["offer_id"],
            }
        )
    return True


def expire_due_offers():
    now = int(utc_now().timestamp())
    due_offers = [
        offer
        for offer in scan_all(offers)
        if offer.get("status") == "ACTIVE"
        and int(offer.get("expires_at", 0)) <= now
    ]
    expired_count = sum(1 for offer in due_offers if expire_offer(offer))
    return expired_count
