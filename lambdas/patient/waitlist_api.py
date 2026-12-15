import logging
import os
import re
import uuid
from datetime import datetime, timedelta

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

try:
    from .patient_workflow_common import (
        parse_body,
        patient_actor,
        patient_id_for_user,
        get_connection,
        india_now,
        MINIMUM_WAITLIST_NOTICE_MINUTES,
        response,
        publish_event,
        slot_key,
    )
    from .waitlist_capacity import (
        MAX_ACTIVE_WAITLISTS,
        capacity_token_delete_action,
        capacity_token_item,
        capacity_token_slot_id,
        release_stale_capacity_token,
        reserve_existing_capacity,
    )
    from .waitlist_priority import first_active_waitlist_entry
except ImportError:
    from patient_workflow_common import (
        parse_body,
        patient_actor,
        patient_id_for_user,
        get_connection,
        india_now,
        MINIMUM_WAITLIST_NOTICE_MINUTES,
        response,
        publish_event,
        slot_key,
    )
    from waitlist_capacity import (
        MAX_ACTIVE_WAITLISTS,
        capacity_token_delete_action,
        capacity_token_item,
        capacity_token_slot_id,
        release_stale_capacity_token,
        reserve_existing_capacity,
    )
    from waitlist_priority import first_active_waitlist_entry


logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.resource("dynamodb")
client = boto3.client("dynamodb")
serializer = TypeSerializer()
WAITLIST_TABLE = os.environ["WAITLIST_TABLE_NAME"]
SLOTS_TABLE = os.environ["SLOTS_TABLE_NAME"]
waitlists = dynamodb.Table(WAITLIST_TABLE)
slots = dynamodb.Table(SLOTS_TABLE)


def av(value):
    return serializer.serialize(value)


def query_patient_waitlists(patient_id):
    items = []
    parameters = {
        "IndexName": "PatientIdIndex",
        "KeyConditionExpression": Key("patient_id").eq(patient_id),
    }
    while True:
        page = waitlists.query(**parameters)
        items.extend(page.get("Items", []))
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            return items
        parameters["ExclusiveStartKey"] = last_key


def lambda_handler(event, context):
    user_id = patient_actor(event)
    if user_id is None:
        return response(401, {"message": "Patient authentication is required."})
    try:
        patient_id = patient_id_for_user(user_id)
        if not patient_id:
            return response(404, {"message": "Patient profile was not found."})
        method = event.get("httpMethod", "").upper()
        if method == "POST":
            return response(201, join_waitlist(patient_id, parse_body(event)))
        if method == "GET":
            return response(200, list_waitlists(patient_id))
        if method == "DELETE":
            waitlist_id = (event.get("pathParameters") or {}).get("waitlist_id")
            return response(200, leave_waitlist(patient_id, waitlist_id))
        return response(405, {"message": "Method not allowed."})
    except ValueError as error:
        return response(400, {"message": str(error)})
    except WaitlistError as error:
        return response(error.status_code, {"message": str(error)})
    except Exception:
        logger.exception("Milestone 6 waitlist request failed")
        return response(500, {"message": "Could not process waitlist request."})


class WaitlistError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


IST_SLOT_TIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+05:30$"
)


def join_waitlist(patient_id, body):
    required = {"doctor_id", "slot_id", "slot_start_time"}
    allowed = required | {"consultation_type_id"}
    if not required.issubset(body) or set(body) - allowed:
        raise ValueError(
            "Request must include doctor_id, slot_id, and slot_start_time."
        )
    try:
        doctor_id = int(body["doctor_id"])
        slot_id = int(body["slot_id"])
    except (TypeError, ValueError) as error:
        raise ValueError("doctor_id and slot_id must be positive integers.") from error
    if doctor_id < 1 or slot_id < 1:
        raise ValueError("doctor_id and slot_id must be positive integers.")
    if not isinstance(body["slot_start_time"], str) or not IST_SLOT_TIME_PATTERN.fullmatch(
        body["slot_start_time"]
    ):
        raise ValueError("slot_start_time must be an IST timestamp with +05:30 offset.")
    start_time = slot_key(body["slot_start_time"])
    now = india_now()
    parsed_start = datetime.fromisoformat(start_time)
    if parsed_start <= now:
        raise WaitlistError(409, "Past appointment slots cannot be waitlisted.")

    slot = slots.get_item(
        Key={"doctor_id": doctor_id, "slot_start_time": start_time},
        ConsistentRead=True,
    ).get("Item")
    if not slot or int(slot.get("slot_id", -1)) != slot_id:
        raise WaitlistError(404, "Appointment slot was not found.")
    if int(slot.get("status", 0)) != 1:
        raise WaitlistError(409, "This appointment slot is not active.")
    priority_entry = None
    if not is_full(slot):
        if int(slot.get("capacity", 0)) <= 1:
            raise WaitlistError(409, "Waitlists are available only for full slots.")
        priority_entry = first_active_waitlist_entry(waitlists, slot_id)
        if not priority_entry:
            raise WaitlistError(409, "Waitlists are available only for full slots.")
    if parsed_start <= now + timedelta(minutes=MINIMUM_WAITLIST_NOTICE_MINUTES):
        raise WaitlistError(
            409,
            "This slot is already booked and starts within one hour. "
            "You cannot join the waitlist.",
        )
    if patient_has_active_booking(patient_id, doctor_id, slot_id):
        raise WaitlistError(
            409,
            "You already have an active appointment for this slot.",
        )
    active_entries = active_waitlists_for_patient(patient_id, now)
    if len(active_entries) >= MAX_ACTIVE_WAITLISTS:
        raise WaitlistError(
            409,
            f"You have reached the limit of {MAX_ACTIVE_WAITLISTS} active waitlists.",
        )
    for entry in active_entries:
        reserve_existing_capacity(
            client, WAITLIST_TABLE, waitlists, entry, now
        )

    available_index = get_available_capacity_index(patient_id, now)

    waitlist_id = uuid.uuid4().hex
    joined_at = now.isoformat(timespec="microseconds") + "#" + waitlist_id
    consultation_type_id = int(
        body.get("consultation_type_id", slot["consultation_type_id"])
    )
    waitlist_item = {
        "slot_id": slot_id,
        "patient_id": patient_id,
        "joined_at": joined_at,
        "waitlist_id": waitlist_id,
        "doctor_id": doctor_id,
        "slot_start_time": start_time,
        "consultation_type_id": consultation_type_id,
        "status": "WAITING",
        "capacity_token_slot_id": capacity_token_slot_id(
            patient_id, available_index
        ),
        "capacity_token_index": available_index,
    }
    for _ in range(MAX_ACTIVE_WAITLISTS):
        waitlist_item["capacity_token_slot_id"] = capacity_token_slot_id(
            patient_id, available_index
        )
        waitlist_item["capacity_token_index"] = available_index
        capacity_token = capacity_token_item(
            patient_id, slot_id, waitlist_id, available_index
        )
        try:
            transaction = [
                {
                    "Put": {
                        "TableName": WAITLIST_TABLE,
                        "Item": {
                            name: av(value)
                            for name, value in waitlist_item.items()
                        },
                        "ConditionExpression": "attribute_not_exists(slot_id)",
                    }
                },
                {
                    "Put": {
                        "TableName": WAITLIST_TABLE,
                        "Item": {
                            name: av(value)
                            for name, value in capacity_token.items()
                        },
                        "ConditionExpression": "attribute_not_exists(slot_id)",
                    }
                },
            ]
            if priority_entry and int(priority_entry["patient_id"]) != patient_id:
                transaction.append(
                    {
                        "ConditionCheck": {
                            "TableName": WAITLIST_TABLE,
                            "Key": {
                                "slot_id": {
                                    "N": str(int(priority_entry["slot_id"]))
                                },
                                "patient_id": {
                                    "N": str(int(priority_entry["patient_id"]))
                                },
                            },
                            "ConditionExpression": (
                                "waitlist_id = :waitlist_id AND "
                                "(#status = :waiting OR #status = :offered)"
                            ),
                            "ExpressionAttributeNames": {"#status": "status"},
                            "ExpressionAttributeValues": {
                                ":waitlist_id": {
                                    "S": str(priority_entry["waitlist_id"])
                                },
                                ":waiting": {"S": "WAITING"},
                                ":offered": {"S": "OFFERED"},
                            },
                        }
                    }
                )
            transaction.append(
                {
                    "ConditionCheck": {
                        "TableName": SLOTS_TABLE,
                        "Key": {
                            "doctor_id": {"N": str(doctor_id)},
                            "slot_start_time": {"S": start_time},
                        },
                        "ConditionExpression": (
                            "#status = :active AND "
                            "(booked_count >= #capacity OR "
                            "(#capacity > :one AND booked_count = :booked_count))"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                            "#capacity": "capacity",
                        },
                        "ExpressionAttributeValues": {
                            ":active": {"N": "1"},
                            ":one": {"N": "1"},
                            ":booked_count": {
                                "N": str(int(slot.get("booked_count", 0)))
                            },
                        },
                    }
                }
            )
            client.transact_write_items(TransactItems=transaction)
            break
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != (
                "TransactionCanceledException"
            ):
                raise
            existing = waitlists.get_item(
                Key={"slot_id": slot_id, "patient_id": patient_id},
                ConsistentRead=True,
            ).get("Item")
            if existing:
                raise WaitlistError(
                    409, "You are already waitlisted for this slot."
                ) from error
            occupied_token = client.get_item(
                TableName=WAITLIST_TABLE,
                Key={
                    "slot_id": {
                        "N": str(
                            capacity_token_slot_id(patient_id, available_index)
                        )
                    },
                    "patient_id": {"N": str(patient_id)},
                },
                ConsistentRead=True,
            ).get("Item")
            if not occupied_token:
                raise WaitlistError(
                    409,
                    "The slot is no longer full or has changed. Refresh availability.",
                ) from error
            available_index = get_available_capacity_index(patient_id, now)
    else:
        raise WaitlistError(
            409,
            f"You have reached the limit of {MAX_ACTIVE_WAITLISTS} active waitlists.",
        )
    publish_event(
        "WaitlistJoined",
        {
            "notification_id": f"waitlist-joined-{waitlist_id}",
            "waitlist_id": waitlist_id,
            "patient_id": str(patient_id),
            "doctor_id": str(doctor_id),
            "slot_id": str(slot_id),
            "slot_start_time": start_time,
            "status": "WAITING",
        },
    )
    return {
        "success": True,
        "waitlist_id": waitlist_id,
        "status": "WAITING",
        "joined_at": joined_at,
    }


def get_patient_capacity_tokens(patient_id):
    tokens = []
    for index in range(MAX_ACTIVE_WAITLISTS):
        token = client.get_item(
            TableName=WAITLIST_TABLE,
            Key={
                "slot_id": {
                    "N": str(capacity_token_slot_id(patient_id, index))
                },
                "patient_id": {"N": str(int(patient_id))},
            },
            ConsistentRead=True,
        ).get("Item")
        if token:
            tokens.append(token)
    return tokens


def get_available_capacity_index(patient_id, now):
    capacity_tokens = get_patient_capacity_tokens(patient_id)
    for token in capacity_tokens:
        release_stale_capacity_token(
            client, waitlists, token, patient_id, now
        )
    capacity_tokens = get_patient_capacity_tokens(patient_id)
    if len(capacity_tokens) >= MAX_ACTIVE_WAITLISTS:
        raise WaitlistError(
            409,
            f"You have reached the limit of {MAX_ACTIVE_WAITLISTS} active waitlists.",
        )
    reserved_indices = {
        int(token["capacity_token_index"]["N"])
        for token in capacity_tokens
    }
    return next(
        index
        for index in range(MAX_ACTIVE_WAITLISTS)
        if index not in reserved_indices
    )


def is_full(slot):
    return int(slot.get("booked_count", 0)) >= int(slot.get("capacity", 0))


def patient_has_active_booking(patient_id, doctor_id, slot_id):
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1
                FROM appointments
                WHERE patient_id = %s
                  AND doctor_id = %s
                  AND slot_id = %s
                  AND status = 'BOOKED'
                LIMIT 1
                """,
                (patient_id, doctor_id, slot_id),
            )
            return cursor.fetchone() is not None
    finally:
        connection.close()


def list_waitlists(patient_id):
    waitlists = active_waitlists_for_patient(patient_id, india_now())
    return {"waitlists": enrich_waitlist_details(waitlists)}


def active_waitlists_for_patient(patient_id, now):
    return [
        item
        for item in query_patient_waitlists(patient_id)
        if item.get("status") in {"WAITING", "OFFERED"}
        and datetime.fromisoformat(slot_key(item["slot_start_time"])) > now
    ]


def enrich_waitlist_details(waitlist_items):
    if not waitlist_items:
        return waitlist_items

    conditions = []
    parameters = []
    for item in waitlist_items:
        conditions.append(
            "(d.doctor_id = %s AND ct.consultation_type_id = %s)"
        )
        parameters.extend(
            (int(item["doctor_id"]), int(item["consultation_type_id"]))
        )

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT d.doctor_id,
                       TRIM(CONCAT_WS(' ', d.first_name, d.last_name))
                           AS doctor_name,
                       GROUP_CONCAT(
                           DISTINCT s.specialization_name
                           ORDER BY s.specialization_name
                           SEPARATOR ', '
                       ) AS specialization,
                       h.hospital_name AS hospital,
                       ct.consultation_type_id,
                       ct.consultation_name AS consultation_type,
                       dct.fee
                FROM doctors d
                LEFT JOIN hospitals h ON h.hospital_id = d.hospital_id
                LEFT JOIN doctor_specializations ds
                  ON ds.doctor_id = d.doctor_id
                LEFT JOIN specializations s
                  ON s.specialization_id = ds.specialization_id
                LEFT JOIN doctor_consulting_types dct
                  ON dct.doctor_id = d.doctor_id
                LEFT JOIN consultation_types ct
                  ON ct.consultation_type_id = dct.consultation_type_id
                WHERE {" OR ".join(conditions)}
                GROUP BY d.doctor_id, d.first_name, d.last_name,
                         h.hospital_name, ct.consultation_type_id,
                         ct.consultation_name, dct.fee
                """,
                tuple(parameters),
            )
            details_by_pair = {
                (int(row["doctor_id"]), int(row["consultation_type_id"])): row
                for row in cursor.fetchall()
                if row["consultation_type_id"] is not None
            }
    finally:
        connection.close()

    for item in waitlist_items:
        pair = (int(item["doctor_id"]), int(item["consultation_type_id"]))
        details = details_by_pair.get(pair)
        if details is None:
            logger.warning(
                "Doctor or consultation details were not found for waitlist_id=%s",
                item.get("waitlist_id"),
            )
            item.update(
                {
                    "doctor_name": None,
                    "specialization": None,
                    "hospital": None,
                    "consultation_type": None,
                    "fee": None,
                }
            )
            continue
        item.update(
            {
                "doctor_name": details["doctor_name"],
                "specialization": details["specialization"],
                "hospital": details["hospital"],
                "consultation_type": details["consultation_type"],
                "fee": details["fee"],
            }
        )
    return waitlist_items


def leave_waitlist(patient_id, waitlist_id):
    if not isinstance(waitlist_id, str) or not waitlist_id:
        raise ValueError("waitlist_id is required.")
    entry = next(
        (
            item for item in query_patient_waitlists(patient_id)
            if item.get("waitlist_id") == waitlist_id
            and item.get("status") == "WAITING"
        ),
        None,
    )
    if not entry:
        raise WaitlistError(404, "Waitlist entry was not found.")
    if entry.get("status") != "WAITING":
        raise WaitlistError(
            409, "A waitlist entry with an active offer cannot be removed."
        )
    slot_id = int(entry["slot_id"])
    transaction = [
        {
            "Delete": {
                "TableName": WAITLIST_TABLE,
                "Key": {
                    "slot_id": {"N": str(slot_id)},
                    "patient_id": {"N": str(patient_id)},
                },
                "ConditionExpression": (
                    "patient_id = :patient AND waitlist_id = :waitlist "
                    "AND #status = :waiting"
                ),
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {
                    ":patient": {"N": str(patient_id)},
                    ":waitlist": {"S": waitlist_id},
                    ":waiting": {"S": "WAITING"},
                },
            }
        }
    ]
    token_delete = capacity_token_delete_action(entry, WAITLIST_TABLE)
    if token_delete:
        transaction.append(token_delete)
    try:
        client.transact_write_items(TransactItems=transaction)
    except ClientError as error:
        logger.exception("Could not remove waitlist_id=%s", waitlist_id)
        raise WaitlistError(409, "The waitlist entry changed; refresh and retry.") from error
    publish_event(
        "WaitlistLeft",
        {
            "notification_id": f"waitlist-left-{waitlist_id}",
            "waitlist_id": waitlist_id,
            "patient_id": str(patient_id),
            "slot_id": str(slot_id),
            "status": "REMOVED",
        },
    )
    return {"success": True, "waitlist_id": waitlist_id, "status": "REMOVED"}
