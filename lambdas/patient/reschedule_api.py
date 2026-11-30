import json
import logging
import os
import re
import uuid
from datetime import datetime

import boto3

try:
    from .appointment_repository import get_connection
    from .milestone6_common import (
        RescheduleLimitReached,
        patient_actor,
        release_reschedule_count,
        reserve_reschedule_count,
        response,
    )
except ImportError:
    from appointment_repository import get_connection
    from milestone6_common import (
        RescheduleLimitReached,
        patient_actor,
        release_reschedule_count,
        reserve_reschedule_count,
        response,
    )


logger = logging.getLogger()
logger.setLevel(logging.INFO)
stepfunctions = boto3.client("stepfunctions")
STATE_MACHINE_ARN = os.environ["RESCHEDULE_STATE_MACHINE_ARN"]
IST_SLOT_TIME_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+05:30$"
)


def lambda_handler(event, context):
    user_id = patient_actor(event)
    if user_id is None:
        return response(401, {"message": "Patient authentication is required."})
    raw_id = (event.get("pathParameters") or {}).get("appointment_id", "")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", str(raw_id)):
        return response(400, {"message": "Invalid appointment_id."})
    try:
        body = json.loads(event.get("body") or "{}")
    except (TypeError, json.JSONDecodeError):
        return response(400, {"message": "Request body must be valid JSON."})
    if (
        not isinstance(body, dict)
        or set(body) != {"slot_start_time"}
        or not isinstance(body["slot_start_time"], str)
        or not IST_SLOT_TIME_PATTERN.fullmatch(body["slot_start_time"])
    ):
        return response(
            400,
            {
                "message": (
                    "Request must contain only slot_start_time as a valid "
                    "IST ISO-8601 timestamp with +05:30 offset."
                )
            },
        )
    try:
        datetime.fromisoformat(body["slot_start_time"])
    except ValueError:
        return response(
            400,
            {"message": "slot_start_time must be a valid IST ISO-8601 timestamp."},
        )
    try:
        connection = get_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT a.appointment_id
                    FROM appointments a
                    JOIN patients p ON p.patient_id = a.patient_id
                    WHERE a.appointment_id = %s AND p.user_id = %s
                    """,
                    (int(raw_id), user_id),
                )
                appointment = cursor.fetchone()
        finally:
            connection.close()
    except Exception:
        logger.exception(
            "Could not verify appointment ownership: appointment_id=%s user_id=%s",
            raw_id,
            user_id,
        )
        return response(503, {"message": "Could not verify appointment ownership."})
    if not appointment:
        return response(404, {"message": "Appointment was not found."})
    operation_id = uuid.uuid4().hex
    try:
        reserve_reschedule_count(int(raw_id), operation_id)
    except RescheduleLimitReached:
        return response(
            409,
            {
                "message": (
                    "You have completed the maximum of 2 reschedules for this appointment."
                )
            },
        )
    except Exception:
        logger.exception(
            "Could not reserve reschedule count: appointment_id=%s user_id=%s",
            raw_id,
            user_id,
        )
        try:
            release_reschedule_count(int(raw_id), operation_id)
        except Exception:
            logger.exception(
                "Could not release uncertain reschedule reservation: "
                "appointment_id=%s operation_id=%s",
                raw_id,
                operation_id,
            )
        return response(
            503, {"message": "Could not reserve reschedule eligibility."}
        )
    try:
        execution = stepfunctions.start_execution(
            stateMachineArn=STATE_MACHINE_ARN,
            name=f"reschedule-{raw_id}-{operation_id[:20]}",
            input=json.dumps(
                {
                    "user_id": user_id,
                    "appointment_id": int(raw_id),
                    "target_slot_start_time": body["slot_start_time"],
                    "operation_id": operation_id,
                }
            ),
        )
    except Exception:
        logger.exception(
            "Could not start reschedule execution: appointment_id=%s", raw_id
        )
        try:
            release_reschedule_count(int(raw_id), operation_id)
        except Exception:
            logger.exception(
                "Could not release reschedule count after start failure: "
                "appointment_id=%s operation_id=%s",
                raw_id,
                operation_id,
            )
        return response(503, {"message": "Could not start the reschedule workflow."})
    return response(
        202,
        {
            "success": True,
            "status": "PROCESSING",
            "execution_arn": execution["executionArn"],
        },
    )
