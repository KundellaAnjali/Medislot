import logging
import os
import re
import time
import uuid
from datetime import datetime

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

try:
    from .appointment_repository import get_connection
    from .patient_workflow_common import (
        active_offer_lock_key,
        get_parameter,
        india_now,
        parse_body,
        patient_actor,
        patient_id_for_user,
        publish_event,
        publish_metric,
        response,
        slot_key,
        utc_now,
    )
    from .waitlist_workflow import (
        decline_offer,
        expire_offer,
        republish_active_offer,
    )
    from .waitlist_capacity import capacity_token_delete_action
except ImportError:
    from appointment_repository import get_connection
    from patient_workflow_common import (
        active_offer_lock_key,
        get_parameter,
        india_now,
        parse_body,
        patient_actor,
        patient_id_for_user,
        publish_event,
        publish_metric,
        response,
        slot_key,
        utc_now,
    )
    from waitlist_capacity import capacity_token_delete_action
    from waitlist_workflow import (
        decline_offer,
        expire_offer,
        republish_active_offer,
    )


logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.resource("dynamodb")
client = boto3.client("dynamodb")
serializer = TypeSerializer()
OFFERS_TABLE = os.environ["WAITLIST_OFFERS_TABLE_NAME"]
WAITLIST_TABLE = os.environ["WAITLIST_TABLE_NAME"]
SLOTS_TABLE = os.environ["SLOTS_TABLE_NAME"]
IDEMPOTENCY_TABLE = os.environ["IDEMPOTENCY_TABLE_NAME"]
offers = dynamodb.Table(OFFERS_TABLE)
waitlists = dynamodb.Table(WAITLIST_TABLE)


class OfferError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def av(value):
    return serializer.serialize(value)


def lambda_handler(event, context):
    user_id = patient_actor(event)
    if user_id is None:
        return response(401, {"message": "Patient authentication is required."})
    try:
        patient_id = patient_id_for_user(user_id)
        if not patient_id:
            return response(404, {"message": "Patient profile was not found."})
        method = event.get("httpMethod", "").upper()
        if method == "GET":
            query = {
                "IndexName": "PatientIdIndex",
                "KeyConditionExpression": Key("patient_id").eq(patient_id),
            }
            patient_offers = []
            while True:
                result = offers.query(**query)
                patient_offers.extend(result.get("Items", []))
                last_key = result.get("LastEvaluatedKey")
                if not last_key:
                    break
                query["ExclusiveStartKey"] = last_key

            now = int(time.time())
            for offer in patient_offers:
                if (
                    offer.get("status") == "ACTIVE"
                    and int(offer.get("expires_at", 0)) <= now
                ):
                    expire_offer(offer)

            return response(
                200,
                {
                    "offers": [
                        offer
                        for offer in patient_offers
                        if not (
                            offer.get("status") == "ACTIVE"
                            and int(offer.get("expires_at", 0)) <= now
                        )
                    ]
                },
            )
        if method == "POST":
            path_id = (event.get("pathParameters") or {}).get("offer_id", "")
            if not re.fullmatch(r"[1-9][0-9]{0,18}", str(path_id)):
                return response(400, {"message": "Invalid offer_id."})
            parse_body(event)
            resource = event.get("resource", "")
            path = event.get("path", "").rstrip("/")
            if resource.endswith("/decline") or path.endswith("/decline"):
                return response(
                    200,
                    decline_patient_offer(patient_id, int(path_id)),
                )
            return response(200, accept_offer(patient_id, int(path_id)))
        return response(405, {"message": "Method not allowed."})
    except ValueError as error:
        return response(400, {"message": str(error)})
    except OfferError as error:
        return response(error.status_code, {"message": str(error)})
    except Exception:
        logger.exception("Milestone 6 waitlist offer request failed")
        return response(500, {"message": "Could not process waitlist offer."})


def decline_patient_offer(patient_id, offer_id, *, now=None):
    now = now or india_now()
    offer = offers.get_item(
        Key={"offer_id": offer_id}, ConsistentRead=True
    ).get("Item")
    if not offer or int(offer.get("patient_id", -1)) != int(patient_id):
        raise OfferError(404, "Waitlist offer was not found.")
    if offer.get("status") == "DECLINED":
        republish_active_offer(int(offer["slot_id"]))
        return {"success": True, "offer_id": offer_id, "status": "DECLINED"}
    if offer.get("status") != "ACTIVE":
        raise OfferError(409, "Waitlist offer is no longer active.")
    if int(offer.get("expires_at", 0)) <= int(now.timestamp()):
        expire_offer(offer)
        raise OfferError(409, "Waitlist offer has expired.")

    if not decline_offer(offer, patient_id):
        latest = offers.get_item(
            Key={"offer_id": offer_id}, ConsistentRead=True
        ).get("Item")
        if latest and latest.get("status") == "DECLINED":
            return {"success": True, "offer_id": offer_id, "status": "DECLINED"}
        raise OfferError(409, "The offer changed while it was being declined.")
    return {"success": True, "offer_id": offer_id, "status": "DECLINED"}


def accept_offer(patient_id, offer_id, *, connection_factory=None, now=None):
    now = now or india_now()
    offer = offers.get_item(
        Key={"offer_id": offer_id}, ConsistentRead=True
    ).get("Item")
    if not offer or int(offer.get("patient_id", -1)) != patient_id:
        raise OfferError(404, "Waitlist offer was not found.")
    if offer.get("status") != "ACTIVE":
        raise OfferError(409, "Waitlist offer is no longer active.")
    if int(offer.get("expires_at", 0)) <= int(now.timestamp()):
        raise OfferError(409, "Waitlist offer has expired.")

    doctor_id = int(offer["doctor_id"])
    start_time = slot_key(offer["slot_start_time"])
    start = datetime.fromisoformat(start_time)
    if start <= now:
        raise OfferError(
            409,
            "Waitlist offer is no longer valid because the slot has started.",
        )
    connection = (connection_factory or get_connection)()
    appointment_id = None
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT patient_id FROM patients
                WHERE patient_id = %s
                FOR UPDATE
                """,
                (patient_id,),
            )
            if not cursor.fetchone():
                raise OfferError(404, "Patient profile was not found.")
            cursor.execute(
                """
                SELECT COUNT(*) AS active_count
                FROM appointments
                WHERE patient_id = %s AND doctor_id = %s
                  AND slot_start_time > %s
                  AND status = 'BOOKED'
                """,
                (
                    patient_id,
                    doctor_id,
                    now.replace(tzinfo=None),
                ),
            )
            max_active = get_parameter("patient-booking/max-active-bookings")
            if int(cursor.fetchone()["active_count"]) >= max_active:
                raise OfferError(
                    409,
                    "You already have the maximum number of upcoming appointments with this doctor.",
                )
            cursor.execute(
                """
                SELECT fee FROM doctor_consulting_types
                WHERE doctor_id = %s AND consultation_type_id = %s
                  AND is_active = TRUE
                """,
                (doctor_id, int(offer["consultation_type_id"])),
            )
            consultation = cursor.fetchone()
            if not consultation:
                raise OfferError(409, "The consultation is no longer available.")
            appointment_time = start.replace(tzinfo=None)
            cursor.execute(
                """
                INSERT INTO appointments
                    (patient_id, doctor_id, slot_id, consultation_type_id,
                     appointment_datetime, slot_start_time, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'BOOKED', UTC_TIMESTAMP(6))
                """,
                (
                    patient_id,
                    int(offer["doctor_id"]),
                    int(offer["slot_id"]),
                    int(offer["consultation_type_id"]),
                    appointment_time,
                    appointment_time,
                ),
            )
            appointment_id = int(cursor.lastrowid)
            transaction_id = f"PAY-{uuid.uuid4().hex.upper()}"
            cursor.execute(
                """
                INSERT INTO payments
                    (appointment_id, amount, transaction_id, payment_method,
                     status, created_at, paid_at)
                VALUES (%s, %s, %s, %s, 'SUCCESS', UTC_TIMESTAMP(6),
                        UTC_TIMESTAMP(6))
                """,
                (
                    appointment_id,
                    consultation["fee"],
                    transaction_id,
                    "UPI",
                ),
            )
        commit_offer(offer, appointment_id, transaction_id)
        connection.commit()
    except OfferError:
        connection.rollback()
        raise
    except ClientError as error:
        connection.rollback()
        if error.response.get("Error", {}).get("Code") == "TransactionCanceledException":
            raise OfferError(
                409, "The offer changed while it was being accepted."
            ) from error
        raise
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    event_detail = {
        "notification_id": f"appointment-booked-offer-{offer_id}",
        "appointment_id": str(appointment_id),
        "patient_id": str(patient_id),
        "doctor_id": str(offer["doctor_id"]),
        "slot_id": str(offer["slot_id"]),
        "slot_start_time": start_time,
        "status": "BOOKED",
        "source_offer_id": str(offer_id),
    }
    publish_event("AppointmentBooked", event_detail)
    publish_event(
        "WaitlistPromotionAccepted",
        {
            "notification_id": f"waitlist-promotion-accepted-{offer_id}",
            "offer_id": str(offer_id),
            "appointment_id": str(appointment_id),
            "patient_id": str(patient_id),
            "doctor_id": str(offer["doctor_id"]),
            "slot_id": str(offer["slot_id"]),
            "slot_start_time": start_time,
            "status": "ACCEPTED",
        },
    )
    publish_metric("WaitlistPromotions")
    return {
        "success": True,
        "appointment_id": appointment_id,
        "offer_id": offer_id,
        "status": "ACCEPTED",
    }


def commit_offer(offer, appointment_id, transaction_id):
    offer_id = int(offer["offer_id"])
    patient_id = int(offer["patient_id"])
    doctor_id = int(offer["doctor_id"])
    slot_id = int(offer["slot_id"])
    start_time = slot_key(offer["slot_start_time"])
    lock_key = active_offer_lock_key(doctor_id, start_time)
    entry = waitlists.get_item(
        Key={"slot_id": slot_id, "patient_id": patient_id},
        ConsistentRead=True,
    ).get("Item")
    if not entry or entry.get("waitlist_id") != offer["waitlist_id"]:
        raise OfferError(409, "Waitlist entry is no longer active.")
    transact_items = [
        {
            "Update": {
                "TableName": SLOTS_TABLE,
                "Key": {
                    "doctor_id": {"N": str(doctor_id)},
                    "slot_start_time": {"S": start_time},
                },
                "UpdateExpression": (
                    "SET version = version + :one"
                ),
                "ConditionExpression": "booked_count >= :one",
                "ExpressionAttributeValues": {
                    ":one": {"N": "1"},
                },
            }
        },
        {
            "Delete": {
                "TableName": IDEMPOTENCY_TABLE,
                "Key": {"idempotency_key": {"S": lock_key}},
                "ConditionExpression": "attribute_exists(idempotency_key)",
            }
        },
        {
            "Update": {
                "TableName": OFFERS_TABLE,
                "Key": {"offer_id": {"N": str(offer_id)}},
                "UpdateExpression": "SET #status = :accepted, appointment_id = :appointment_id",
                "ConditionExpression": (
                    "#status = :active AND patient_id = :patient_id "
                    "AND expires_at > :now"
                ),
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {
                    ":accepted": {"S": "ACCEPTED"},
                    ":active": {"S": "ACTIVE"},
                    ":patient_id": {"N": str(patient_id)},
                    ":appointment_id": {"N": str(appointment_id)},
                    ":now": {"N": str(int(utc_now().timestamp()))},
                },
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
    ]
    token_delete = capacity_token_delete_action(entry, WAITLIST_TABLE)
    if token_delete:
        transact_items.append(token_delete)
    client.transact_write_items(
        TransactItems=transact_items
    )
