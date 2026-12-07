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
    from .milestone6_common import (
        parse_body,
        patient_actor,
        patient_id_for_user,
        get_connection,
        india_now,
        response,
        publish_event,
        slot_key,
    )
except ImportError:
    from milestone6_common import (
        parse_body,
        patient_actor,
        patient_id_for_user,
        get_connection,
        india_now,
        response,
        publish_event,
        slot_key,
    )


logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.resource("dynamodb")
client = boto3.client("dynamodb")
serializer = TypeSerializer()
WAITLIST_TABLE = os.environ["WAITLIST_TABLE_NAME"]
SLOTS_TABLE = os.environ["SLOTS_TABLE_NAME"]
MAX_ACTIVE_WAITLISTS = 5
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
    if not is_full(slot):
        raise WaitlistError(409, "Waitlists are available only for full slots.")
    if patient_has_active_booking(patient_id, doctor_id, slot_id):
        raise WaitlistError(
            409,
            "You already have an active appointment for this slot.",
        )
    if len(active_waitlists_for_patient(patient_id, now)) >= MAX_ACTIVE_WAITLISTS:
        raise WaitlistError(
            409,
            f"You can have at most {MAX_ACTIVE_WAITLISTS} active waitlists at a time.",
        )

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
    }
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": WAITLIST_TABLE,
                        "Item": {name: av(value) for name, value in waitlist_item.items()},
                        "ConditionExpression": "attribute_not_exists(slot_id)",
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": SLOTS_TABLE,
                        "Key": {
                            "doctor_id": {"N": str(doctor_id)},
                            "slot_start_time": {"S": start_time},
                        },
                        "ConditionExpression": (
                            "#status = :active AND booked_count >= #capacity"
                        ),
                        "ExpressionAttributeNames": {
                            "#status": "status",
                            "#capacity": "capacity",
                        },
                        "ExpressionAttributeValues": {
                            ":active": {"N": "1"},
                        },
                    }
                },
            ]
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "TransactionCanceledException":
            raise
        existing = waitlists.get_item(
            Key={"slot_id": slot_id, "patient_id": patient_id},
            ConsistentRead=True,
        ).get("Item")
        if existing:
            raise WaitlistError(409, "You are already waitlisted for this slot.") from error
        raise WaitlistError(
            409, "The slot is no longer full or has changed. Refresh availability."
        ) from error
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
    now = india_now()
    remove_waitlists_inside_minimum_notice(patient_id, now)
    waitlists = active_waitlists_for_patient(patient_id, now)
    return {"waitlists": enrich_waitlist_details(waitlists)}


def remove_waitlists_inside_minimum_notice(patient_id, now):
    cutoff = now + timedelta(minutes=60)
    entries = [
        item
        for item in query_patient_waitlists(patient_id)
        if item.get("status") == "WAITING"
        and datetime.fromisoformat(slot_key(item["slot_start_time"])) <= cutoff
    ]
    for entry in entries:
        publish_event(
            "WaitlistRemovedLateCutoff",
            {
                "notification_id": f"waitlist-late-cutoff-{entry['waitlist_id']}",
                "waitlist_id": entry["waitlist_id"],
                "patient_id": str(patient_id),
                "doctor_id": str(entry["doctor_id"]),
                "slot_id": str(entry["slot_id"]),
                "slot_start_time": slot_key(entry["slot_start_time"]),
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
        with waitlists.batch_writer() as batch:
            for entry in entries:
                batch.delete_item(
                    Key={
                        "slot_id": int(entry["slot_id"]),
                        "patient_id": int(patient_id),
                    }
                )
    return len(entries)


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
