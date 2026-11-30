import json
import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from botocore.exceptions import ClientError

try:
    from .appointment_repository import get_connection
except ImportError:
    from appointment_repository import get_connection


logger = logging.getLogger(__name__)
ENVIRONMENT = os.environ.get("ENVIRONMENT_NAME", "")
EVENT_BUS_NAME = os.environ.get("EVENT_BUS_NAME", "default")
ssm = boto3.client("ssm")
eventbridge = boto3.client("events")
cloudwatch = boto3.client("cloudwatch")
dynamodb = boto3.client("dynamodb")
parameter_cache = {}
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


def response(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload, default=str),
    }


def patient_actor(event):
    authorizer = event.get("requestContext", {}).get("authorizer", {})
    user_id = authorizer.get("userId")
    if authorizer.get("role") != "PATIENT" or not user_id:
        return None
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def doctor_actor(event):
    authorizer = event.get("requestContext", {}).get("authorizer", {})
    user_id = authorizer.get("userId")
    if authorizer.get("role") != "DOCTOR" or not user_id:
        return None
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def parse_body(event):
    try:
        value = json.loads(event.get("body") or "{}")
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("Request body must be valid JSON.") from error
    if not isinstance(value, dict):
        raise ValueError("Request body must be a JSON object.")
    return value


def get_parameter(parameter_name, *, integer=True):
    if parameter_name not in parameter_cache:
        if not ENVIRONMENT:
            raise RuntimeError("Milestone 6 environment is not configured.")
        result = ssm.get_parameter(
            Name=f"/medislot/{ENVIRONMENT}/{parameter_name}"
        )
        parameter_cache[parameter_name] = result["Parameter"]["Value"]
    value = parameter_cache[parameter_name]
    return int(value) if integer else value


class RescheduleLimitReached(Exception):
    pass


def reschedule_count_key(appointment_id):
    return f"reschedule-count:{int(appointment_id)}"


def reschedule_operation_key(operation_id):
    return f"reschedule-operation:{operation_id}"


def get_reschedule_count(appointment_id):
    result = dynamodb.get_item(
        TableName=f"{ENVIRONMENT}-idempotency-keys",
        Key={
            "idempotency_key": {
                "S": reschedule_count_key(appointment_id)
            }
        },
        ConsistentRead=True,
    )
    item = result.get("Item")
    return int(item.get("reschedule_count", {}).get("N", "0")) if item else 0


def reserve_reschedule_count(appointment_id, operation_id):
    now = utc_now()
    ttl_days = get_parameter("RESCHEDULE_IDEMPOTENCY_TTL_DAYS")
    table_name = f"{ENVIRONMENT}-idempotency-keys"
    try:
        dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": table_name,
                        "Item": {
                            "idempotency_key": {
                                "S": reschedule_operation_key(operation_id)
                            },
                            "status": {"S": "RESERVED"},
                            "created_at": {"S": now.isoformat()},
                            "expires_at": {
                                "N": str(
                                    int(
                                        (now + timedelta(days=ttl_days)).timestamp()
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
                        "TableName": table_name,
                        "Key": {
                            "idempotency_key": {
                                "S": reschedule_count_key(appointment_id)
                            }
                        },
                        "UpdateExpression": (
                            "SET reschedule_count = "
                            "if_not_exists(reschedule_count, :zero) + :one"
                        ),
                        "ConditionExpression": (
                            "attribute_not_exists(reschedule_count) "
                            "OR reschedule_count < :maximum"
                        ),
                        "ExpressionAttributeValues": {
                            ":zero": {"N": "0"},
                            ":one": {"N": "1"},
                            ":maximum": {"N": "2"},
                        },
                    }
                },
            ]
        )
    except ClientError as error:
        if (
            error.response.get("Error", {}).get("Code")
            == "TransactionCanceledException"
            and get_reschedule_count(appointment_id) >= 2
        ):
            raise RescheduleLimitReached from error
        raise


def update_reschedule_operation(operation_id, expected_status, new_status):
    try:
        dynamodb.update_item(
            TableName=f"{ENVIRONMENT}-idempotency-keys",
            Key={
                "idempotency_key": {
                    "S": reschedule_operation_key(operation_id)
                }
            },
            UpdateExpression="SET #status = :new_status",
            ConditionExpression="#status = :expected_status",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":expected_status": {"S": expected_status},
                ":new_status": {"S": new_status},
            },
        )
    except Exception:
        item = dynamodb.get_item(
            TableName=f"{ENVIRONMENT}-idempotency-keys",
            Key={
                "idempotency_key": {
                    "S": reschedule_operation_key(operation_id)
                }
            },
            ConsistentRead=True,
        ).get("Item")
        if item and item.get("status", {}).get("S") == new_status:
            return
        raise


def release_reschedule_count(appointment_id, operation_id):
    table_name = f"{ENVIRONMENT}-idempotency-keys"
    try:
        dynamodb.transact_write_items(
            TransactItems=[
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {
                            "idempotency_key": {
                                "S": reschedule_operation_key(operation_id)
                            }
                        },
                        "UpdateExpression": "SET #status = :reverted",
                        "ConditionExpression": (
                            "#status IN (:reserved, :applied)"
                        ),
                        "ExpressionAttributeNames": {"#status": "status"},
                        "ExpressionAttributeValues": {
                            ":reserved": {"S": "RESERVED"},
                            ":applied": {"S": "APPLIED"},
                            ":reverted": {"S": "REVERTED"},
                        },
                    }
                },
                {
                    "Update": {
                        "TableName": table_name,
                        "Key": {
                            "idempotency_key": {
                                "S": reschedule_count_key(appointment_id)
                            }
                        },
                        "UpdateExpression": (
                            "SET reschedule_count = reschedule_count - :one"
                        ),
                        "ConditionExpression": "reschedule_count >= :one",
                        "ExpressionAttributeValues": {":one": {"N": "1"}},
                    }
                },
            ]
        )
    except Exception:
        item = dynamodb.get_item(
            TableName=table_name,
            Key={
                "idempotency_key": {
                    "S": reschedule_operation_key(operation_id)
                }
            },
            ConsistentRead=True,
        ).get("Item")
        if not item:
            return
        status = item.get("status", {}).get("S") if item else None
        if status in {"REVERTED", "COMMITTED"}:
            return
        raise


def publish_metric(name, value=1, unit="Count", dimensions=None):
    metric = {"MetricName": name, "Value": value, "Unit": unit}
    if dimensions:
        metric["Dimensions"] = [
            {"Name": dimension, "Value": dimension_value}
            for dimension, dimension_value in dimensions.items()
        ]
    try:
        cloudwatch.put_metric_data(
            Namespace="medislot",
            MetricData=[metric],
        )
    except Exception:
        logger.exception("Could not publish business metric: name=%s", name)


def publish_event(detail_type, detail):
    result = eventbridge.put_events(
        Entries=[
            {
                "EventBusName": EVENT_BUS_NAME,
                "Source": "medislot.appointments",
                "DetailType": detail_type,
                "Detail": json.dumps(detail, separators=(",", ":"), default=str),
            }
        ]
    )
    entries = result.get("Entries", [])
    if result.get("FailedEntryCount", 0) or len(entries) != 1 or not entries[0].get(
        "EventId"
    ):
        raise RuntimeError(f"Could not publish {detail_type} event.")
    return entries[0]["EventId"]


def patient_id_for_user(user_id, connection_factory=None):
    connection = (connection_factory or get_connection)()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT patient_id FROM patients WHERE user_id = %s",
                (user_id,),
            )
            patient = cursor.fetchone()
            return int(patient["patient_id"]) if patient else None
    finally:
        connection.close()


def slot_key(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+05:30"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=INDIA_TIMEZONE)
    else:
        parsed = parsed.replace(tzinfo=INDIA_TIMEZONE)
    precision = "microseconds" if parsed.microsecond else "seconds"
    return parsed.isoformat(timespec=precision)


def active_offer_lock_key(doctor_id, start_time):
    return f"waitlist-active-offer:{doctor_id}:{slot_key(start_time)}"


def utc_now():
    return datetime.now(timezone.utc)


def india_now():
    return datetime.now(INDIA_TIMEZONE)
