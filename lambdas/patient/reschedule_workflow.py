import logging
import os
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

try:
    from .appointment_repository import get_connection
    from .patient_workflow_common import (
        get_parameter,
        publish_event,
        publish_metric,
        india_now,
        release_reschedule_count,
        update_reschedule_operation,
        slot_key,
        utc_now,
    )
    from .waitlist_priority import first_active_waitlist_entry
except ImportError:
    from appointment_repository import get_connection
    from patient_workflow_common import (
        get_parameter,
        publish_event,
        publish_metric,
        india_now,
        release_reschedule_count,
        update_reschedule_operation,
        slot_key,
        utc_now,
    )
    from waitlist_priority import first_active_waitlist_entry


logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
dynamodb = boto3.resource("dynamodb")
client = boto3.client("dynamodb")
SLOTS_TABLE_NAME = os.environ["SLOTS_TABLE_NAME"]
IDEMPOTENCY_TABLE_NAME = os.environ["IDEMPOTENCY_TABLE_NAME"]
WAITLIST_TABLE_NAME = os.environ.get("WAITLIST_TABLE_NAME")
slots = dynamodb.Table(SLOTS_TABLE_NAME)
waitlists = (
    dynamodb.Table(WAITLIST_TABLE_NAME)
    if WAITLIST_TABLE_NAME
    else None
)


class RescheduleError(Exception):
    pass


def validate_and_claim(event, context):
    operation_id = event.get("operation_id")
    if not operation_id:
        raise RescheduleError("Reschedule operation ID is missing.")
    try:
        return _validate_and_claim(event, context, operation_id)
    except Exception:
        release_reschedule_count(int(event["appointment_id"]), operation_id)
        raise


def _validate_and_claim(event, context, operation_id):
    user_id = int(event["user_id"])
    appointment_id = int(event["appointment_id"])
    target_start = slot_key(event["target_slot_start_time"])
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.appointment_id, a.patient_id, a.doctor_id, a.slot_id,
                       a.consultation_type_id,
                       COALESCE(a.slot_start_time, a.appointment_datetime)
                           AS slot_start_time,
                       a.status
                FROM appointments a
                JOIN patients p ON p.patient_id = a.patient_id
                WHERE a.appointment_id = %s AND p.user_id = %s
                FOR UPDATE
                """,
                (appointment_id, user_id),
            )
            appointment = cursor.fetchone()
            if not appointment:
                raise RescheduleError("Appointment was not found.")
            if appointment["status"] != "BOOKED":
                raise RescheduleError("Only confirmed appointments can be rescheduled.")
            old_start = as_india(appointment["slot_start_time"])
            now = india_now()
            cutoff_hours = get_parameter("RESCHEDULE_CUTOFF_HOURS")
            if old_start - now <= timedelta(hours=cutoff_hours):
                raise RescheduleError(
                    f"Appointments cannot be rescheduled within {cutoff_hours} hours of their start."
                )
            if target_start == slot_key(old_start):
                raise RescheduleError("Choose a different appointment slot.")

        target_slot = slots.get_item(
            Key={
                "doctor_id": int(appointment["doctor_id"]),
                "slot_start_time": target_start,
            },
            ConsistentRead=True,
        ).get("Item")
        if not target_slot or int(target_slot.get("status", 0)) != 1:
            raise RescheduleError("The target slot is not available.")
        if as_india(target_start) <= now:
            raise RescheduleError("Past appointment slots cannot be selected.")
        if int(target_slot.get("consultation_type_id", -1)) != int(
            appointment["consultation_type_id"]
        ):
            raise RescheduleError(
                "Choose a slot for the appointment's consultation type."
            )
        claim_target_slot(
            int(appointment["doctor_id"]),
            target_start,
            target_slot,
            appointment_id=appointment_id,
            operation_id=operation_id,
        )
        claim = {
            "user_id": user_id,
            "appointment_id": appointment_id,
            "patient_id": int(appointment["patient_id"]),
            "doctor_id": int(appointment["doctor_id"]),
            "consultation_type_id": int(appointment["consultation_type_id"]),
            "operation_id": operation_id,
            "original_slot_id": int(appointment["slot_id"]),
            "original_slot_start_time": slot_key(old_start),
            "target_slot_id": int(target_slot["slot_id"]),
            "target_slot_start_time": target_start,
        }
        return claim
    finally:
        connection.close()


def claim_target_slot(
    doctor_id, start_time, slot, *, appointment_id, operation_id
):
    booked = int(slot.get("booked_count", 0))
    capacity = int(slot.get("capacity", 0))
    if booked >= capacity:
        raise RescheduleError("The target slot is fully booked.")
    priority_entry = None
    if capacity > 1:
        if waitlists is None:
            raise RuntimeError(
                "Waitlist storage is not configured for reschedule validation."
            )
        if first_active_waitlist_entry(waitlists, slot["slot_id"]):
            raise RescheduleError(
                "This Health Camp slot is reserved for waitlisted patients."
            )
    now = utc_now()
    marker = target_reservation_marker(appointment_id, operation_id)
    client.transact_write_items(
        TransactItems=[
            {
                "Put": {
                    "TableName": IDEMPOTENCY_TABLE_NAME,
                    "Item": {
                        "idempotency_key": {"S": marker},
                        "status": {"S": "RESERVED"},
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
                    "ConditionExpression": "attribute_not_exists(idempotency_key)",
                }
            },
            {
                "Update": {
                    "TableName": SLOTS_TABLE_NAME,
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
                        "AND slot_start_time > :now"
                    ),
                    "ExpressionAttributeNames": {
                        "#status": "status",
                        "#capacity": "capacity",
                    },
                    "ExpressionAttributeValues": {
                        ":one": {"N": "1"},
                        ":active": {"N": "1"},
                        ":booked": {"N": str(booked)},
                        ":version": {"N": str(int(slot["version"]))},
                        ":now": {"S": slot_key(india_now())},
                    },
                }
            },
        ]
    )


def target_reservation_marker(appointment_id, operation_id):
    return f"reschedule-target:{appointment_id}:{operation_id}"


def mark_target_reservation_committed(claim):
    marker = target_reservation_marker(
        claim["appointment_id"], claim["operation_id"]
    )
    try:
        client.update_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker}},
            UpdateExpression="SET #status = :committed",
            ConditionExpression="#status = :reserved",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":committed": {"S": "COMMITTED"},
                ":reserved": {"S": "RESERVED"},
            },
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
        reservation = client.get_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker}},
            ConsistentRead=True,
        ).get("Item")
        if reservation and reservation.get("status", {}).get("S") == "COMMITTED":
            return
        raise


def release_target_reservation(claim, *, only_if_reserved=False):
    marker = target_reservation_marker(
        claim["appointment_id"], claim["operation_id"]
    )
    reservation = client.get_item(
        TableName=IDEMPOTENCY_TABLE_NAME,
        Key={"idempotency_key": {"S": marker}},
        ConsistentRead=True,
    ).get("Item")
    if not reservation or reservation.get("status", {}).get("S") == "RELEASED":
        return
    status = reservation.get("status", {}).get("S")
    if only_if_reserved and status != "RESERVED":
        return

    now = utc_now()
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": IDEMPOTENCY_TABLE_NAME,
                        "Key": {"idempotency_key": {"S": marker}},
                        "UpdateExpression": "SET #status = :released",
                        "ConditionExpression": "#status = :expected",
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":released": {"S": "RELEASED"},
                            ":expected": {"S": status},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": SLOTS_TABLE_NAME,
                        "Key": {
                            "doctor_id": {"N": str(claim["doctor_id"])},
                            "slot_start_time": {
                                "S": slot_key(claim["target_slot_start_time"])
                            },
                        },
                        "UpdateExpression": (
                            "SET booked_count = booked_count - :one, "
                            "version = version + :one"
                        ),
                        "ConditionExpression": "booked_count >= :one",
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                },
            ]
        )
    except ClientError as error:
        latest = client.get_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker}},
            ConsistentRead=True,
        ).get("Item")
        if latest and latest.get("status", {}).get("S") == "RELEASED":
            return
        raise error


def restore_original_slot_if_released(claim):
    release_marker = reschedule_slot_marker(
        claim, "original-release", claim["original_slot_start_time"]
    )
    released = client.get_item(
        TableName=IDEMPOTENCY_TABLE_NAME,
        Key={"idempotency_key": {"S": release_marker}},
        ConsistentRead=True,
    ).get("Item")
    if not released:
        return False

    marker = reschedule_slot_marker(
        claim, "original-restore", claim["original_slot_start_time"]
    )
    now = utc_now()
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": IDEMPOTENCY_TABLE_NAME,
                        "Item": {
                            "idempotency_key": {"S": marker},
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
                        "ConditionExpression": "attribute_not_exists(idempotency_key)",
                    }
                },
                {
                    "Update": {
                        "TableName": SLOTS_TABLE_NAME,
                        "Key": {
                            "doctor_id": {"N": str(claim["doctor_id"])},
                            "slot_start_time": {
                                "S": slot_key(claim["original_slot_start_time"])
                            },
                        },
                        "UpdateExpression": (
                            "SET booked_count = booked_count + :one, "
                            "version = version + :one"
                        ),
                        "ConditionExpression": "booked_count < #capacity",
                        "ExpressionAttributeNames": {"#capacity": "capacity"},
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                },
            ]
        )
    except ClientError as error:
        existing = client.get_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker}},
            ConsistentRead=True,
        ).get("Item")
        if existing:
            return True
        raise error
    return True


def update_appointment(event, context):
    claim = event["claim"]
    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE appointments
                SET slot_id = %s, slot_start_time = %s, appointment_datetime = %s
                WHERE appointment_id = %s AND patient_id = %s
                  AND doctor_id = %s AND slot_id = %s
                  AND slot_start_time = %s AND status = 'BOOKED'
                """,
                (
                    claim["target_slot_id"],
                    as_db_datetime(claim["target_slot_start_time"]),
                    as_db_datetime(claim["target_slot_start_time"]),
                    claim["appointment_id"],
                    claim["patient_id"],
                    claim["doctor_id"],
                    claim["original_slot_id"],
                    as_db_datetime(claim["original_slot_start_time"]),
                ),
            )
            if cursor.rowcount != 1:
                raise RescheduleError("Appointment changed; retry the reschedule.")
        connection.commit()
        update_reschedule_operation(
            claim["operation_id"], "RESERVED", "APPLIED"
        )
        mark_target_reservation_committed(claim)
        return {"appointment_updated": True}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def release_original(event, context):
    claim = event["claim"]
    release_slot(
        claim,
        slot_id=claim["original_slot_id"],
        start_time=claim["original_slot_start_time"],
        marker_kind="original-release",
    )
    return {"released": True}


def compensate(event, context):
    claim = event.get("claim") or event["claimState"]["claim"]
    workflow_error = event.get("error")
    connection = get_connection()
    current_matches_target = False
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT slot_id, slot_start_time, status
                FROM appointments
                WHERE appointment_id = %s AND patient_id = %s
                FOR UPDATE
                """,
                (claim["appointment_id"], claim["patient_id"]),
            )
            current = cursor.fetchone()
            if not current:
                release_target_reservation(claim, only_if_reserved=True)
                release_reschedule_count(
                    claim["appointment_id"], claim["operation_id"]
                )
                raise RescheduleError(
                    "Appointment was not found during compensation."
                )
            current_start = slot_key(current["slot_start_time"])
            current_matches_target = (
                int(current["slot_id"]) == int(claim["target_slot_id"])
                and current_start == claim["target_slot_start_time"]
                and current["status"] == "BOOKED"
            )
            current_matches_original = (
                int(current["slot_id"]) == int(claim["original_slot_id"])
                and current_start == claim["original_slot_start_time"]
            )
            if current_matches_target:
                restore_original_slot_if_released(claim)
                cursor.execute(
                    """
                    UPDATE appointments
                    SET slot_id = %s, slot_start_time = %s,
                        appointment_datetime = %s
                    WHERE appointment_id = %s AND patient_id = %s
                      AND slot_id = %s AND slot_start_time = %s
                    """,
                    (
                        claim["original_slot_id"],
                        as_db_datetime(claim["original_slot_start_time"]),
                        as_db_datetime(claim["original_slot_start_time"]),
                        claim["appointment_id"],
                        claim["patient_id"],
                        claim["target_slot_id"],
                        as_db_datetime(claim["target_slot_start_time"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise RescheduleError(
                        "Could not restore the appointment during compensation."
                    )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    release_target_reservation(
        claim,
        only_if_reserved=not (current_matches_target or current_matches_original),
    )
    release_reschedule_count(claim["appointment_id"], claim["operation_id"])
    publish_metric("ReschedulesCompensated")
    result = {
        "compensated": True,
        "appointment_restored": current_matches_target,
        "appointment_is_at_target": current_matches_target,
        "appointment_is_at_original": current_matches_original,
        "reschedule_succeeded": False,
    }
    if workflow_error:
        logger.error(
            "Reschedule failed and compensation completed: "
            "appointment_id=%s error=%s",
            claim["appointment_id"],
            workflow_error,
        )
        result["workflow_error"] = workflow_error
    return result


def release_slot(claim, *, slot_id, start_time, marker_kind):
    marker = reschedule_slot_marker(claim, marker_kind, start_time)
    now = utc_now()
    start_time = slot_key(start_time)
    current_slot = slots.get_item(
        Key={
            "doctor_id": int(claim["doctor_id"]),
            "slot_start_time": start_time,
        },
        ConsistentRead=True,
    ).get("Item")
    if not current_slot:
        raise RescheduleError("Appointment slot was not found during release.")
    try:
        client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": IDEMPOTENCY_TABLE_NAME,
                        "Item": {
                            "idempotency_key": {"S": marker},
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
                        "ConditionExpression": "attribute_not_exists(idempotency_key)",
                    }
                },
                {
                    "Update": {
                        "TableName": SLOTS_TABLE_NAME,
                        "Key": {
                            "doctor_id": {"N": str(claim["doctor_id"])},
                            "slot_start_time": {"S": slot_key(start_time)},
                        },
                        "UpdateExpression": (
                            "SET booked_count = booked_count - :one, "
                            "version = version + :one"
                        ),
                        "ConditionExpression": (
                            "booked_count >= :one"
                        ),
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                },
            ]
        )
    except ClientError as error:
        existing = client.get_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker}},
            ConsistentRead=True,
        ).get("Item")
        if existing:
            return
        raise error


def reschedule_slot_marker(claim, marker_kind, start_time):
    return (
        f"reschedule:{marker_kind}:{claim['appointment_id']}:"
        f"{claim['operation_id']}:{uuid.uuid5(uuid.NAMESPACE_URL, start_time).hex[:12]}"
    )


def publish_rescheduled(event, context):
    claim = event["claim"]
    publish_event(
        "AppointmentRescheduled",
        {
            "notification_id": (
                f"appointment-rescheduled-{claim['appointment_id']}-"
                f"{claim['operation_id']}"
            ),
            "appointment_id": str(claim["appointment_id"]),
            "patient_id": str(claim["patient_id"]),
            "doctor_id": str(claim["doctor_id"]),
            "old_slot_id": str(claim["original_slot_id"]),
            "old_slot_start_time": claim["original_slot_start_time"],
            "slot_id": str(claim["target_slot_id"]),
            "slot_start_time": claim["target_slot_start_time"],
            "status": "BOOKED",
        },
    )
    publish_event(
        "SlotSeatFreed",
        {
            "notification_id": (
                f"slot-seat-freed-reschedule-{claim['appointment_id']}-"
                f"{claim['operation_id']}"
            ),
            "appointment_id": str(claim["appointment_id"]),
            "doctor_id": str(claim["doctor_id"]),
            "slot_id": str(claim["original_slot_id"]),
            "slot_start_time": claim["original_slot_start_time"],
            "status": "SEAT_FREED",
        },
    )
    update_reschedule_operation(
        claim["operation_id"], "APPLIED", "COMMITTED"
    )
    publish_metric("ReschedulesSucceeded")
    return {
        "success": True,
        "appointment_id": claim["appointment_id"],
        "status": "BOOKED",
        "slot_start_time": claim["target_slot_start_time"],
    }


def as_india(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+05:30"))
    return parsed.replace(tzinfo=ZoneInfo("Asia/Kolkata"))


def as_db_datetime(value):
    return as_india(value).replace(tzinfo=None)
