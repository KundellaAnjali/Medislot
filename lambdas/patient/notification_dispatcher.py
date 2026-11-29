import hashlib
import json
import logging
import os
import time

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import BotoCoreError, ClientError


logger = logging.getLogger()
logger.setLevel(logging.INFO)
dynamodb = boto3.resource("dynamodb")
sns = boto3.client("sns")
cloudwatch = boto3.client("cloudwatch")
notifications = dynamodb.Table(os.environ["NOTIFICATIONS_TABLE_NAME"])
topic_arn = os.environ["NOTIFICATION_TOPIC_ARN"]
MAX_ATTEMPTS = int(os.environ.get("MAX_NOTIFICATION_ATTEMPTS", "5"))
LEASE_SECONDS = 120
RETRY_BASE_SECONDS = 60
RETRY_MAX_SECONDS = 3600
RETRY_BATCH_SIZE = 100


def notification_record_id(notification_ref):
    digest = hashlib.sha256(notification_ref.encode("utf-8")).hexdigest()
    return int(digest[:15], 16)


def lambda_handler(event, context):
    dispatched = 0
    for record in event.get("Records", []):
        envelope = json.loads(record["body"])
        detail_type = envelope.get("detail-type", "UnknownEvent")
        detail = envelope.get("detail") or {}
        notification_ref = str(
            detail.get("notification_id")
            or f"{envelope.get('id', 'unknown')}-{detail_type}"
        )
        try:
            dispatch_one(notification_ref, detail_type, detail, envelope)
        except Exception:
            logger.exception(
                "Notification dispatch failed: notification_id=%s event=%s",
                notification_ref,
                detail_type,
            )
            raise
        dispatched += 1
    return {"success": True, "dispatched": dispatched}


def dispatch_one(notification_ref, detail_type, detail, envelope):
    now = int(time.time())
    message = {
        "notification_id": notification_ref,
        "notification_type": detail_type,
        "occurred_at": envelope.get("time"),
        "correlation_id": detail.get("correlation_id"),
        "detail": detail,
    }
    notification_id = notification_record_id(notification_ref)
    item = {
        "notification_id": notification_id,
        "notification_ref": notification_ref,
        "event_type": detail_type,
        "payload": json.dumps(message, default=str, separators=(",", ":")),
        "delivery_status": "PENDING",
        "attempt_count": 0,
        "retry_after": now,
        "created_at": now,
    }
    try:
        notifications.put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(notification_id)",
        )
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") != (
            "ConditionalCheckFailedException"
        ):
            raise
        existing = notifications.get_item(
            Key={"notification_id": notification_id},
            ConsistentRead=True,
        ).get("Item")
        if not existing:
            raise RuntimeError(
                f"Notification record {notification_ref} disappeared after a duplicate insert."
            ) from error
        if existing.get("notification_ref") != notification_ref:
            raise RuntimeError(
                f"Notification record key collision for {notification_ref}."
            ) from error
        if existing.get("delivery_status") in {"SENT", "FAILED_FINAL"}:
            return False

    return _send_notification(notification_id)


def retry_failed_lambda_handler(event, context):
    now = int(time.time())
    retried = 0
    for status in ("FAILED", "SENDING"):
        result = notifications.query(
            IndexName="DeliveryStatusRetryAfterIndex",
            KeyConditionExpression=(
                Key("delivery_status").eq(status)
                & Key("retry_after").lte(now)
            ),
            Limit=RETRY_BATCH_SIZE,
            ScanIndexForward=True,
        )
        for item in result.get("Items", []):
            try:
                _send_notification(int(item["notification_id"]))
            except Exception:
                logger.exception(
                    "Could not retry failed notification: notification_id=%s",
                    item.get("notification_ref"),
                )
                raise
            retried += 1
    return {"success": True, "retried": retried}


def _send_notification(notification_id):
    now = int(time.time())
    try:
        claim = notifications.update_item(
            Key={"notification_id": notification_id},
            UpdateExpression=(
                "SET delivery_status = :sending, lease_until = :lease, "
                "retry_after = :lease, "
                "last_attempt_at = :now ADD attempt_count :one"
            ),
            ConditionExpression=(
                "delivery_status = :pending OR "
                "(delivery_status = :failed AND retry_after <= :now) OR "
                "(delivery_status = :sending AND lease_until <= :now)"
            ),
            ExpressionAttributeValues={
                ":sending": "SENDING",
                ":pending": "PENDING",
                ":failed": "FAILED",
                ":now": now,
                ":lease": now + LEASE_SECONDS,
                ":one": 1,
            },
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == (
            "ConditionalCheckFailedException"
        ):
            logger.info(
                "Notification is already sent, in progress, or not due: id=%s",
                notification_id,
            )
            return False
        raise

    payload = json.loads(claim["payload"])
    message_attributes = {
        "notification_type": {
            "DataType": "String",
            "StringValue": claim["event_type"],
        }
    }
    patient_id = (payload.get("detail") or {}).get("patient_id")
    if patient_id is not None:
        message_attributes["patient_id"] = {
            "DataType": "String",
            "StringValue": str(patient_id),
        }
    try:
        result = sns.publish(
            TopicArn=topic_arn,
            Subject=f"MediSlot {claim['event_type']}",
            Message=json.dumps(payload, default=str, separators=(",", ":")),
            MessageAttributes=message_attributes,
        )
    except (BotoCoreError, ClientError) as error:
        _record_failure(notification_id, claim, error)
        return False

    notifications.update_item(
        Key={"notification_id": notification_id},
        UpdateExpression=(
            "SET delivery_status = :sent, sent_at = :now, "
            "sns_message_id = :message_id REMOVE lease_until, retry_after, last_error"
        ),
        ConditionExpression="delivery_status = :sending",
        ExpressionAttributeValues={
            ":sent": "SENT",
            ":now": int(time.time()),
            ":message_id": result["MessageId"],
            ":sending": "SENDING",
        },
    )
    try:
        cloudwatch.put_metric_data(
            Namespace="medislot",
            MetricData=[
                {
                    "MetricName": "NotificationsDispatched",
                    "Value": 1,
                    "Unit": "Count",
                }
            ],
        )
    except (BotoCoreError, ClientError):
        logger.exception(
            "Could not publish notification metric: id=%s", notification_id
        )
    return True


def _record_failure(notification_id, claim, error):
    attempts = int(claim["attempt_count"])
    final = attempts >= MAX_ATTEMPTS
    delay = min(RETRY_BASE_SECONDS * (2 ** max(attempts - 1, 0)), RETRY_MAX_SECONDS)
    now = int(time.time())
    values = {
        ":status": "FAILED_FINAL" if final else "FAILED",
        ":now": now,
        ":error": str(error)[:1000],
        ":sending": "SENDING",
        ":retry_after": now + delay,
    }
    update_expression = (
        "SET delivery_status = :status, failed_at = :now, "
        "last_error = :error, retry_after = :retry_after REMOVE lease_until"
    )
    if final:
        values[":retry_after"] = now
    notifications.update_item(
        Key={"notification_id": notification_id},
        UpdateExpression=update_expression,
        ConditionExpression="delivery_status = :sending",
        ExpressionAttributeValues=values,
    )
    logger.error(
        "SNS publish failed: notification_id=%s attempts=%s final=%s error=%s",
        claim.get("notification_ref"),
        attempts,
        final,
        str(error)[:1000],
    )
    if final:
        try:
            cloudwatch.put_metric_data(
                Namespace="medislot",
                MetricData=[
                    {
                        "MetricName": "NotificationsFailedFinal",
                        "Value": 1,
                        "Unit": "Count",
                    }
                ],
            )
        except (BotoCoreError, ClientError):
            logger.exception(
                "Could not publish final notification failure metric: id=%s",
                claim.get("notification_ref"),
            )
