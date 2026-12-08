import hashlib
import json
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError

try:
    from .appointment_repository import (
        AppointmentRepository,
        AppointmentRepositoryError,
    )
    from .refund_service import RefundService, RefundServiceError
    from .waitlist_capacity import capacity_token_delete_action
except ImportError:
    from appointment_repository import (
        AppointmentRepository,
        AppointmentRepositoryError,
    )
    from refund_service import RefundService, RefundServiceError
    from waitlist_capacity import capacity_token_delete_action


logger = logging.getLogger()
logger.setLevel(logging.INFO)
SLOTS_TABLE_NAME = os.environ["SLOTS_TABLE_NAME"]
IDEMPOTENCY_TABLE_NAME = os.environ["IDEMPOTENCY_TABLE_NAME"]
EVENT_BUS_NAME = os.environ.get("EVENT_BUS_NAME", "default")
WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]
WAITLIST_OFFERS_TABLE_NAME = os.environ["WAITLIST_OFFERS_TABLE_NAME"]
ddb = boto3.resource("dynamodb")
ddb_client = boto3.client("dynamodb")
eventbridge = boto3.client("events")
slots_table = ddb.Table(SLOTS_TABLE_NAME)
waitlists_table = ddb.Table(WAITLIST_TABLE_NAME)
IDEMPOTENCY_TTL_DAYS = 90
cloudwatch = boto3.client("cloudwatch")
SLOT_DEACTIVATION_RETRIES = 5
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


class CancellationError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


class AppointmentCancellationService:
    def __init__(self, repository=None, refund_service=None):
        self.repository = repository or AppointmentRepository()
        self.refund_service = refund_service or RefundService()

    def cancel(self, role, user_id, appointment_id, single_appointment=False):
        if role not in {"PATIENT", "DOCTOR"}:
            raise CancellationError(403, "Only patients or doctors can cancel appointments.")
        try:
            result = self.repository.cancel_appointments(
                role=role,
                user_id=user_id,
                appointment_id=appointment_id,
                refund_service=self.refund_service,
                now=datetime.now(INDIA_TIMEZONE),
                deactivate_slot=deactivate_slot,
                single_appointment=single_appointment,
            )
        except RefundServiceError as error:
            logger.exception("Could not calculate appointment refund")
            raise CancellationError(
                503, "Refund processing is temporarily unavailable."
            ) from error
        except AppointmentRepositoryError as error:
            raise CancellationError(error.status_code, str(error)) from error
        cancelled_appointments = result.get("cancelled_appointments", [])
        for cancellation in cancelled_appointments:
            try:
                booked_count = release_cancelled_seat(cancellation)
                try:
                    cloudwatch.put_metric_data(
                        Namespace="medislot",
                        MetricData=[
                            {
                                "MetricName": "RefundAmountTotal",
                                "Value": float(cancellation["refund_amount"]),
                                "Unit": "None",
                            }
                        ],
                    )
                except Exception:
                    logger.exception(
                        "Could not publish refund metric appointment_id=%s",
                        cancellation.get("appointment_id"),
                    )
                cancellation_event = {
                    key: value
                    for key, value in cancellation.items()
                    if key not in {"refund_tier", "_notification"}
                }
                cancellation_event["cancelled_by"] = role
                cancellation_event["notification_id"] = (
                    f"appointment-cancelled-{cancellation['appointment_id']}-{role.lower()}"
                )
                cancellation_event["patient_email"] = cancellation[
                    "_notification"
                ]["email"]
                cancellation_event["patient_first_name"] = (
                    cancellation["_notification"]["first_name"] or ""
                )
                if role == "DOCTOR":
                    cancellation_event["reason"] = (
                        "The doctor cancelled this slot, so the appointment "
                        "is no longer available."
                        if not single_appointment
                        else "The doctor cancelled this appointment."
                    )
                seat_event = {
                    "appointment_id": str(cancellation["appointment_id"]),
                    "doctor_id": str(cancellation["doctor_id"]),
                    "slot_id": str(cancellation["slot_id"]),
                    "slot_start_time": cancellation["slot_start_time"],
                    "booked_count": booked_count,
                    "status": "SEAT_FREED",
                }
                publish_cancellation_events(cancellation_event, seat_event)
            except CancellationError:
                raise
            except (BotoCoreError, ClientError, KeyError, TypeError, ValueError) as error:
                logger.exception(
                    "Could not release or publish cancellation for appointment_id=%s",
                    cancellation.get("appointment_id"),
                )
                raise CancellationError(
                    503, "Cancellation was saved, but follow-up processing failed."
                ) from error
            cancellation.pop("_notification", None)
        if role == "DOCTOR" and not single_appointment and cancelled_appointments:
            try:
                remove_waitlists_for_doctor_cancelled_slot(
                    cancelled_appointments[0]
                )
            except CancellationError:
                raise
            except (BotoCoreError, ClientError, KeyError, TypeError, ValueError):
                logger.exception(
                    "Could not remove waitlists for doctor-cancelled slot_id=%s",
                    cancelled_appointments[0].get("slot_id"),
                )
                raise CancellationError(
                    503,
                    "The appointment was cancelled, but its waitlist could not be removed.",
                )
        for tier_count in result.pop("tier_counts", []):
            try:
                cloudwatch.put_metric_data(
                    Namespace="medislot",
                    MetricData=[
                        {
                            "MetricName": "CancellationsByTier",
                            "Dimensions": [
                                {"Name": "Tier", "Value": tier_count["tier"]}
                            ],
                            "Value": tier_count["count"],
                            "Unit": "Count",
                        }
                    ],
                )
            except Exception:
                logger.exception(
                    "Could not publish cancellation metric tier=%s",
                    tier_count["tier"],
                )
        return result

    def mark_no_show(self, role, user_id, appointment_id):
        if role != "DOCTOR":
            raise CancellationError(403, "Only the assigned doctor can mark a no-show.")
        try:
            result = self.repository.mark_no_show(
                user_id=user_id,
                appointment_id=appointment_id,
                refund_service=self.refund_service,
                now=datetime.now(INDIA_TIMEZONE),
            )
            try:
                cloudwatch.put_metric_data(
                    Namespace="medislot",
                    MetricData=[
                        {
                            "MetricName": "RefundAmountTotal",
                            "Value": float(result["refund_amount"]),
                            "Unit": "None",
                        }
                    ],
                )
            except (BotoCoreError, ClientError):
                logger.exception(
                    "Could not publish no-show refund metric appointment_id=%s",
                    result.get("appointment_id"),
                )
            publish_outcome_events(result)
            return result
        except RefundServiceError as error:
            logger.exception("Could not calculate no-show refund")
            raise CancellationError(
                503, "Refund processing is temporarily unavailable."
            ) from error
        except AppointmentRepositoryError as error:
            raise CancellationError(error.status_code, str(error)) from error

    def mark_completed(self, role, user_id, appointment_id):
        if role != "DOCTOR":
            raise CancellationError(403, "Only the assigned doctor can complete an appointment.")
        try:
            result = self.repository.mark_completed(
                user_id=user_id,
                appointment_id=appointment_id,
                now=datetime.now(INDIA_TIMEZONE),
            )
            publish_completed_event(result)
            return result
        except AppointmentRepositoryError as error:
            raise CancellationError(error.status_code, str(error)) from error


def release_cancelled_seat(cancellation):
    appointment_id = str(cancellation["appointment_id"])
    marker_key = f"seat-release:{appointment_id}"
    now = datetime.now(INDIA_TIMEZONE)
    start_time = slot_key_value(cancellation["slot_start_time"])
    current_slot = slots_table.get_item(
        Key={
            "doctor_id": int(cancellation["doctor_id"]),
            "slot_start_time": start_time,
        },
        ConsistentRead=True,
    ).get("Item")
    if not current_slot:
        raise CancellationError(
            503, "The cancelled appointment slot could not be located."
        )
    try:
        ddb_client.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": IDEMPOTENCY_TABLE_NAME,
                        "Item": {
                            "idempotency_key": {"S": marker_key},
                            "appointment_id": {"N": appointment_id},
                            "created_at": {"S": now.isoformat()},
                            "expires_at": {
                                "N": str(
                                    int(
                                        (
                                            now
                                            + timedelta(days=IDEMPOTENCY_TTL_DAYS)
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
                        "TableName": SLOTS_TABLE_NAME,
                        "Key": {
                            "doctor_id": {
                                "N": str(cancellation["doctor_id"])
                            },
                            "slot_start_time": {
                                "S": slot_key_value(
                                    cancellation["slot_start_time"]
                                )
                            },
                        },
                        "UpdateExpression": (
                            "SET booked_count = booked_count - :one, "
                            "version = version + :one"
                        ),
                        "ConditionExpression": (
                            "attribute_exists(doctor_id) "
                            "AND attribute_exists(slot_start_time) "
                            "AND booked_count >= :one "
                        ),
                        "ExpressionAttributeValues": {
                            ":one": {"N": "1"}
                        },
                    }
                },
            ]
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != (
            "TransactionCanceledException"
        ):
            raise
        marker = ddb_client.get_item(
            TableName=IDEMPOTENCY_TABLE_NAME,
            Key={"idempotency_key": {"S": marker_key}},
            ConsistentRead=True,
        )
        if not marker.get("Item"):
            raise

    slot = slots_table.get_item(
        Key={
            "doctor_id": int(cancellation["doctor_id"]),
            "slot_start_time": start_time,
        },
        ConsistentRead=True,
    ).get("Item")
    if not slot:
        raise CancellationError(
            503, "The cancelled appointment slot could not be located."
        )
    utilization = 100 * int(slot["booked_count"]) / int(slot["capacity"])
    try:
        cloudwatch.put_metric_data(
            Namespace="medislot",
            MetricData=[
                {
                    "MetricName": "SlotUtilisationPercent",
                    "Value": utilization,
                    "Unit": "Percent",
                }
            ],
        )
    except Exception:
        logger.exception("Could not publish slot utilization metric")
    return int(slot["booked_count"])


def publish_cancellation_events(cancellation_event, seat_event):
    refund_event = {
        "notification_id": (
            f"refund-recorded-{cancellation_event['appointment_id']}"
        ),
        "appointment_id": cancellation_event["appointment_id"],
        "patient_id": cancellation_event["patient_id"],
        "doctor_id": cancellation_event["doctor_id"],
        "refund_amount": cancellation_event["refund_amount"],
        "deduction_amount": cancellation_event["deduction_amount"],
        "refund_percentage": cancellation_event["refund_percentage"],
        "refund_reason": cancellation_event["refund_reason"],
        "status": "RECORDED",
    }
    result = eventbridge.put_events(
        Entries=[
            {
                "EventBusName": EVENT_BUS_NAME,
                "Source": "medislot.appointments",
                "DetailType": "AppointmentCancelled",
                "Detail": json.dumps(cancellation_event, separators=(",", ":")),
            },
            {
                "EventBusName": EVENT_BUS_NAME,
                "Source": "medislot.appointments",
                "DetailType": "SlotSeatFreed",
                "Detail": json.dumps(seat_event, separators=(",", ":")),
            },
            {
                "EventBusName": EVENT_BUS_NAME,
                "Source": "medislot.appointments",
                "DetailType": "RefundRecorded",
                "Detail": json.dumps(refund_event, separators=(",", ":")),
            },
        ]
    )
    entries = result.get("Entries", [])
    if (
        result.get("FailedEntryCount", 0)
        or len(entries) != 3
        or any(not entry.get("EventId") for entry in entries)
    ):
        raise CancellationError(
            503, "Cancellation was saved, but its events could not be published."
        )


def remove_waitlists_for_doctor_cancelled_slot(cancellation):
    doctor_id = int(cancellation["doctor_id"])
    slot_id = int(cancellation["slot_id"])
    start_time = slot_key_value(cancellation["slot_start_time"])
    query = {
        "KeyConditionExpression": Key("slot_id").eq(slot_id),
        "ConsistentRead": True,
    }
    entries = []
    while True:
        page = waitlists_table.query(**query)
        entries.extend(
            entry
            for entry in page.get("Items", [])
            if int(entry.get("doctor_id", -1)) == doctor_id
            and slot_key_value(entry["slot_start_time"]) == start_time
        )
        last_key = page.get("LastEvaluatedKey")
        if not last_key:
            break
        query["ExclusiveStartKey"] = last_key

    publish_waitlist_removal_events(
        entries,
        detail_type="WaitlistRemovedDoctorCancellation",
        reason="The doctor cancelled this slot, so it is no longer available.",
    )

    waiting_entries = []
    for entry in entries:
        if entry.get("status") == "OFFERED":
            cancel_active_offer_for_slot(entry, doctor_id, start_time)
        else:
            waiting_entries.append(entry)

    if waiting_entries:
        for entry in waiting_entries:
            transaction = [
                {
                    "Delete": {
                        "TableName": WAITLIST_TABLE_NAME,
                        "Key": {
                            "slot_id": {
                                "N": str(int(entry["slot_id"]))
                            },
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
            token_delete = capacity_token_delete_action(
                entry, WAITLIST_TABLE_NAME
            )
            if token_delete:
                transaction.append(token_delete)
            ddb_client.transact_write_items(TransactItems=transaction)


def publish_waitlist_removal_events(entries, *, detail_type, reason):
    for entry in entries:
        detail = {
            "notification_id": (
                f"waitlist-doctor-cancelled-{entry['waitlist_id']}"
                if detail_type == "WaitlistRemovedDoctorCancellation"
                else f"waitlist-late-cutoff-{entry['waitlist_id']}"
            ),
            "waitlist_id": entry["waitlist_id"],
            "patient_id": str(entry["patient_id"]),
            "doctor_id": str(entry["doctor_id"]),
            "slot_id": str(entry["slot_id"]),
            "slot_start_time": entry["slot_start_time"],
            "consultation_type_id": int(entry["consultation_type_id"]),
            "reason": reason,
            "status": "REMOVED",
        }
        try:
            result = eventbridge.put_events(
                Entries=[
                    {
                        "EventBusName": EVENT_BUS_NAME,
                        "Source": "medislot.appointments",
                        "DetailType": detail_type,
                        "Detail": json.dumps(detail, separators=(",", ":")),
                    }
                ]
            )
        except (BotoCoreError, ClientError) as error:
            logger.exception(
                "Could not publish waitlist-removal notification: "
                "waitlist_id=%s event=%s",
                entry["waitlist_id"],
                detail_type,
            )
            raise CancellationError(
                503,
                "The slot was cancelled, but waitlist notifications could not be sent.",
            ) from error
        published = result.get("Entries", [])
        if (
            result.get("FailedEntryCount", 0)
            or len(published) != 1
            or not published[0].get("EventId")
        ):
            raise CancellationError(
                503,
                "The slot was cancelled, but waitlist notifications could not be sent.",
            )


def cancel_active_offer_for_slot(entry, doctor_id, start_time):
    waitlist_id = str(entry["waitlist_id"])
    digest = hashlib.sha256(waitlist_id.encode("utf-8")).hexdigest()
    offer_id = (int(digest[:16], 16) & ((1 << 63) - 1)) + 1
    lock_key = f"waitlist-active-offer:{doctor_id}:{start_time}"
    try:
        transact_items = [
            {
                "Update": {
                    "TableName": WAITLIST_OFFERS_TABLE_NAME,
                    "Key": {"offer_id": {"N": str(offer_id)}},
                    "UpdateExpression": "SET #status = :cancelled",
                    "ConditionExpression": (
                        "#status = :active AND waitlist_id = :waitlist_id"
                    ),
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        ":cancelled": {"S": "CANCELLED"},
                        ":active": {"S": "ACTIVE"},
                        ":waitlist_id": {"S": waitlist_id},
                    },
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
                        "SET booked_count = booked_count - :one, "
                        "version = version + :one"
                    ),
                    "ConditionExpression": "booked_count >= :one",
                    "ExpressionAttributeValues": {":one": {"N": "1"}},
                }
            },
            {
                "Delete": {
                    "TableName": WAITLIST_TABLE_NAME,
                    "Key": {
                        "slot_id": {"N": str(entry["slot_id"])},
                        "patient_id": {"N": str(entry["patient_id"])},
                    },
                    "ConditionExpression": "waitlist_id = :waitlist_id",
                    "ExpressionAttributeValues": {
                        ":waitlist_id": {"S": waitlist_id}
                    },
                }
            },
            {
                "Delete": {
                    "TableName": IDEMPOTENCY_TABLE_NAME,
                    "Key": {"idempotency_key": {"S": lock_key}},
                }
            },
        ]
        token_delete = capacity_token_delete_action(
            entry, WAITLIST_TABLE_NAME
        )
        if token_delete:
            transact_items.append(token_delete)
        ddb_client.transact_write_items(TransactItems=transact_items)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != (
            "TransactionCanceledException"
        ):
            raise
        current = waitlists_table.get_item(
            Key={
                "slot_id": int(entry["slot_id"]),
                "patient_id": int(entry["patient_id"]),
            },
            ConsistentRead=True,
        ).get("Item")
        if current and current.get("waitlist_id") == waitlist_id:
            raise


def publish_outcome_events(result):
    appointment_event = {
        "notification_id": f"appointment-no-show-{result['appointment_id']}",
        "appointment_id": str(result["appointment_id"]),
        "patient_id": str(result["patient_id"]),
        "doctor_id": str(result["doctor_id"]),
        "slot_id": str(result["slot_id"]),
        "slot_start_time": result["slot_start_time"],
        "status": "NO_SHOW",
        "refund_amount": str(result["refund_amount"]),
        "refund_reason": result["refund_reason"],
    }
    refund_event = {
        "notification_id": f"refund-recorded-no-show-{result['appointment_id']}",
        "appointment_id": str(result["appointment_id"]),
        "patient_id": str(result["patient_id"]),
        "doctor_id": str(result["doctor_id"]),
        "refund_amount": str(result["refund_amount"]),
        "refund_reason": result["refund_reason"],
    }
    entries = [
        {
            "EventBusName": EVENT_BUS_NAME,
            "Source": "medislot.appointments",
            "DetailType": detail_type,
            "Detail": json.dumps(detail, separators=(",", ":")),
        }
        for detail_type, detail in (
            ("AppointmentNoShow", appointment_event),
            ("RefundRecorded", refund_event),
        )
    ]
    response = eventbridge.put_events(Entries=entries)
    if response.get("FailedEntryCount", 0) or len(response.get("Entries", [])) != 2:
        raise CancellationError(
            503, "No-show was saved, but its events could not be published."
        )


def publish_completed_event(result):
    detail = {
        "notification_id": f"appointment-completed-{result['appointment_id']}",
        "appointment_id": str(result["appointment_id"]),
        "patient_id": str(result["patient_id"]),
        "doctor_id": str(result["doctor_id"]),
        "slot_id": str(result["slot_id"]),
        "slot_start_time": result["slot_start_time"],
        "status": "COMPLETED",
    }
    response = eventbridge.put_events(
        Entries=[
            {
                "EventBusName": EVENT_BUS_NAME,
                "Source": "medislot.appointments",
                "DetailType": "AppointmentCompleted",
                "Detail": json.dumps(detail, separators=(",", ":")),
            }
        ]
    )
    if response.get("FailedEntryCount", 0) or not response.get("Entries", [{}])[0].get(
        "EventId"
    ):
        raise CancellationError(
            503, "Appointment was completed, but its event could not be published."
        )


def deactivate_slot(doctor_id, slot_start_time):
    for _ in range(SLOT_DEACTIVATION_RETRIES):
        result = slots_table.get_item(
            Key={
                "doctor_id": doctor_id,
                "slot_start_time": slot_key_value(slot_start_time),
            },
            ConsistentRead=True,
        )
        slot = result.get("Item")
        if not slot:
            raise AppointmentRepositoryError(
                503, "The appointment slot could not be located for cancellation."
            )
        if slot.get("doctor_cancelled") and int(slot.get("status", 0)) == 0:
            return
        try:
            slots_table.update_item(
                Key={
                    "doctor_id": doctor_id,
                    "slot_start_time": slot_key_value(slot_start_time),
                },
                UpdateExpression=(
                    "SET #status = :inactive, doctor_cancelled = :cancelled, "
                    "version = version + :one"
                ),
                ConditionExpression="version = :version",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":inactive": 0,
                    ":cancelled": True,
                    ":version": int(slot["version"]),
                    ":one": 1,
                },
            )
            return
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != (
                "ConditionalCheckFailedException"
            ):
                raise
    raise AppointmentRepositoryError(
        409, "The slot changed repeatedly. Retry the cancellation."
    )


def slot_key_value(value):
    if isinstance(value, datetime):
        slot_start = value
    else:
        slot_start = datetime.fromisoformat(
            value.replace("Z", "+05:30")
        )
    if slot_start.tzinfo is None:
        slot_start = slot_start.replace(tzinfo=INDIA_TIMEZONE)
    else:
        slot_start = slot_start.replace(tzinfo=INDIA_TIMEZONE)
    precision = "microseconds" if slot_start.microsecond else "seconds"
    return slot_start.isoformat(timespec=precision)
