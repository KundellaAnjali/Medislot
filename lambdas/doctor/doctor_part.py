import json
import logging
import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from time import perf_counter
from zoneinfo import ZoneInfo

import boto3
import pymysql
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError
from slot_queries import query_slots_in_range
lambda_client = boto3.client("lambda")
eventbridge = boto3.client("events")

logger = logging.getLogger()
logger.setLevel(logging.INFO)

ENVIRONMENT = os.environ["ENVIRONMENT_NAME"]
SLOT_TABLE_NAME = os.environ["SLOTS_TABLE_NAME"]
WAITLIST_TABLE_NAME = os.environ["WAITLIST_TABLE_NAME"]
PHOTO_BUCKET_NAME = os.environ["PHOTO_BUCKET_NAME"]
EVENT_BUS_NAME = os.environ.get("EVENT_BUS_NAME", "default")

ssm = boto3.client("ssm")
s3 = boto3.client("s3")
cloudwatch = boto3.client("cloudwatch")
dynamodb = boto3.resource("dynamodb")
slots_table = dynamodb.Table(SLOT_TABLE_NAME)
waitlists_table = dynamodb.Table(WAITLIST_TABLE_NAME)
parameter_cache = {}
METRIC_NAMESPACE = "MediSlot/Doctor"
INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")

CONSULTATION_RULES = {
    "Quick Consult": (15, 1),
    "Standard Consult": (30, 1),
    "Detailed Consult": (60, 1),
    "Health Camp Session": (60, None),
}


class ConflictError(Exception):
    pass


def publish_metric(metric_name, value, unit="Count"):
    try:
        cloudwatch.put_metric_data(
            Namespace=METRIC_NAMESPACE,
            MetricData=[
                {
                    "MetricName": metric_name,
                    "Value": value,
                    "Unit": unit,
                }
            ],
        )
    except Exception:
        logger.exception("Could not publish CloudWatch metric %s", metric_name)


def get_parameter(name):
    if name not in parameter_cache:
        response = ssm.get_parameter(Name=name)
        parameter_cache[name] = response["Parameter"]["Value"]
    return parameter_cache[name]


def queue_slot_materialization(start_date, end_date):
    result = lambda_client.invoke(
        FunctionName=f"{ENVIRONMENT}-slot-materializer",
        InvocationType="Event",
        Payload=json.dumps(
            {
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
            }
        ).encode("utf-8"),
    )
    if result.get("StatusCode") != 202:
        raise RuntimeError("Slot materialization invocation was not accepted")
    logger.info(
        "Slot materialization queued: start_date=%s end_date=%s",
        start_date,
        end_date,
    )


def restore_blackout_slot_locks(locked_slots):
    for key, original_status in locked_slots:
        try:
            slots_table.update_item(
                Key=key,
                UpdateExpression="SET #status = :original",
                ConditionExpression="#status = :locked AND booked_count = :zero",
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":original": original_status,
                    ":locked": -1,
                    ":zero": 0,
                },
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != (
                "ConditionalCheckFailedException"
            ):
                raise


def lock_unbooked_slots_for_blackout(doctor_id, start_utc, end_utc):
    query_args = {
        "KeyConditionExpression": Key("doctor_id").eq(doctor_id),
    }
    locked_slots = []
    try:
        while True:
            result = slots_table.query(**query_args)
            for slot in result.get("Items", []):
                slot_start = parse_india_datetime(slot["slot_start_time"])
                slot_end = parse_india_datetime(slot["slot_end_time"])
                if slot_start >= end_utc or slot_end <= start_utc:
                    continue

                key = {
                    "doctor_id": doctor_id,
                    "slot_start_time": slot["slot_start_time"],
                }
                for _ in range(3):
                    current = slots_table.get_item(
                        Key=key,
                        ConsistentRead=True,
                    ).get("Item")
                    if not current:
                        break
                    if int(current.get("booked_count", 0)) > 0:
                        raise ConflictError(
                            "A slot in this blackout range already has an "
                            "appointment. Cancel or move the appointment first."
                        )

                    original_status = int(current.get("status", 1))
                    if original_status not in {0, 1}:
                        raise ConflictError(
                            "A slot in this range is being updated. Please retry."
                        )
                    try:
                        slots_table.update_item(
                            Key=key,
                            UpdateExpression="SET #status = :locked",
                            ConditionExpression=(
                                "#status = :original AND booked_count = :zero"
                            ),
                            ExpressionAttributeNames={"#status": "status"},
                            ExpressionAttributeValues={
                                ":locked": -1,
                                ":original": original_status,
                                ":zero": 0,
                            },
                        )
                        locked_slots.append((key, original_status))
                        break
                    except ClientError as error:
                        if error.response["Error"]["Code"] != (
                            "ConditionalCheckFailedException"
                        ):
                            raise
                else:
                    raise ConflictError(
                        "A slot in this range changed while checking. Please retry."
                    )

            last_key = result.get("LastEvaluatedKey")
            if not last_key:
                return locked_slots
            query_args["ExclusiveStartKey"] = last_key
    except Exception:
        restore_blackout_slot_locks(locked_slots)
        raise


def remove_or_block_blackout_slot(doctor_id, slot):
    key = {
        "doctor_id": doctor_id,
        "slot_start_time": slot["slot_start_time"],
    }
    for _ in range(3):
        current = slots_table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not current:
            return

        booked_count = int(current.get("booked_count", 0))
        status = int(current.get("status", 1))
        try:
            if booked_count > 0:
                slots_table.update_item(
                    Key=key,
                    UpdateExpression="SET #status = :blocked",
                    ConditionExpression=(
                        "booked_count = :booked_count AND #status = :status"
                    ),
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":blocked": 0,
                        ":booked_count": booked_count,
                        ":status": status,
                    },
                )
            else:
                slots_table.delete_item(
                    Key=key,
                    ConditionExpression=(
                        "attribute_exists(slot_start_time) "
                        "AND (attribute_not_exists(booked_count) "
                        "OR booked_count = :zero) AND #status = :status"
                    ),
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":zero": 0,
                        ":status": status,
                    },
                )
            return
        except ClientError as error:
            if error.response["Error"]["Code"] != (
                "ConditionalCheckFailedException"
            ):
                raise

    raise RuntimeError(
        "Could not safely reconcile blackout slot for doctor "
        f"{doctor_id} at {slot['slot_start_time']}"
    )


def get_connection():
    return pymysql.connect(
        host=get_parameter(f"/medislot/{ENVIRONMENT}/rds-host"),
        port=int(get_parameter(f"/medislot/{ENVIRONMENT}/rds-port")),
        user=get_parameter(f"/medislot/{ENVIRONMENT}/rds-user"),
        password=ssm.get_parameter(
            Name=f"/medislot/{ENVIRONMENT}/rds-password",
            WithDecryption=True,
        )["Parameter"]["Value"],
        database=get_parameter(f"/medislot/{ENVIRONMENT}/rds-database"),
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )


def response(status_code, payload):
    return {
        "statusCode": status_code,
        "headers": {
            "Content-Type": "application/json",
            "Access-Control-Allow-Origin": "*",
        },
        "body": json.dumps(payload, default=str),
    }


def request_body(event):
    raw_body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64

        raw_body = base64.b64decode(raw_body).decode("utf-8")
    body = json.loads(raw_body)
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")
    return body


def get_actor(event):
    authorizer = event.get("requestContext", {}).get("authorizer", {})
    role = authorizer.get("role")
    user_id = authorizer.get("userId")
    if role != "DOCTOR":
        raise PermissionError("Doctor access required")
    if not user_id:
        raise PermissionError("Doctor identity is missing")
    return int(user_id)


def doctor_id_for_user(cursor, user_id):
    cursor.execute(
        "SELECT doctor_id FROM doctors WHERE user_id = %s",
        (user_id,),
    )
    doctor = cursor.fetchone()
    if not doctor:
        raise LookupError("Doctor profile not found")
    return doctor["doctor_id"]


def get_profile(cursor, doctor_id):
    cursor.execute(
        """
        SELECT d.doctor_id, u.email, d.first_name, d.last_name, d.phone_number,
               d.license_number, d.experience_years, d.qualification,
               d.profile_image_key, d.languages, d.is_verified,
               h.hospital_name, h.city, h.address, h.phone_number AS hospital_phone
        FROM doctors d
        JOIN users u ON u.user_id = d.user_id
        LEFT JOIN hospitals h ON h.hospital_id = d.hospital_id
        WHERE d.doctor_id = %s
        """,
        (doctor_id,),
    )
    profile = cursor.fetchone()
    cursor.execute(
        """
        SELECT s.specialization_id, s.specialization_name
        FROM doctor_specializations ds
        JOIN specializations s ON s.specialization_id = ds.specialization_id
        WHERE ds.doctor_id = %s
        ORDER BY s.specialization_name
        """,
        (doctor_id,),
    )
    profile["specializations"] = cursor.fetchall()
    cursor.execute(
        "SELECT specialization_id, specialization_name FROM specializations "
        "ORDER BY specialization_name"
    )
    profile["available_specializations"] = cursor.fetchall()
    profile["specialization_names"] = [
        item["specialization_name"] for item in profile["specializations"]
    ]
    profile["is_verified"] = bool(profile["is_verified"])
    profile["profile_image_url"] = (
        s3.generate_presigned_url(
            "get_object",
            Params={"Bucket": PHOTO_BUCKET_NAME, "Key": profile["profile_image_key"]},
            ExpiresIn=3600,
        )
        if profile["profile_image_key"]
        else None
    )
    return profile


def refresh_doctor_verification(cursor, doctor_id):
    cursor.execute(
        """
        SELECT d.first_name, d.last_name, d.phone_number, d.license_number,
               d.experience_years, d.qualification, d.profile_image_key,
               d.languages, h.hospital_name, h.city, h.address,
               (SELECT COUNT(*) FROM doctor_specializations ds
                WHERE ds.doctor_id = d.doctor_id) AS specialization_count
        FROM doctors d
        LEFT JOIN hospitals h ON h.hospital_id = d.hospital_id
        WHERE d.doctor_id = %s
        """,
        (doctor_id,),
    )
    profile = cursor.fetchone()
    required_text = (
        "first_name",
        "last_name",
        "phone_number",
        "license_number",
        "qualification",
        "languages",
        "profile_image_key",
        "hospital_name",
        "city",
        "address",
    )
    complete = all(
        isinstance(profile[field], str) and profile[field].strip()
        for field in required_text
    )
    complete = (
        complete
        and profile["experience_years"] is not None
        and int(profile["experience_years"]) >= 0
        and int(profile["specialization_count"]) > 0
    )
    cursor.execute(
        "UPDATE doctors SET is_verified = %s WHERE doctor_id = %s",
        (complete, doctor_id),
    )
    return complete


def require_verified_doctor(cursor, doctor_id):
    cursor.execute(
        "SELECT is_verified FROM doctors WHERE doctor_id = %s",
        (doctor_id,),
    )
    doctor = cursor.fetchone()
    if not doctor or not doctor["is_verified"]:
        raise PermissionError("Before profile completion, you are not allowed to do this.")


def validate_consultation(body):
    name = body.get("consultation_name")
    if name not in CONSULTATION_RULES:
        raise ValueError("Unsupported consultation type")
    expected_duration, fixed_capacity = CONSULTATION_RULES[name]
    duration = int(body.get("duration_minutes", expected_duration))
    capacity = int(body.get("capacity", fixed_capacity or 2))
    if duration != expected_duration:
        raise ValueError("Duration does not match the consultation type")
    if fixed_capacity is not None and capacity != fixed_capacity:
        raise ValueError("This consultation type has a capacity of 1")
    if fixed_capacity is None and not 2 <= capacity <= 10:
        raise ValueError("Health Camp capacity must be between 2 and 10")
    try:
        fee = Decimal(str(body["fee"]))
    except (KeyError, InvalidOperation):
        raise ValueError("A valid fee is required") from None
    if not fee.is_finite() or fee < 0 or fee.as_tuple().exponent < -2:
        raise ValueError("Fee must be a non-negative amount with up to 2 decimals")
    return name, duration, capacity, fee


def parse_sql_time(value):
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    seconds = int(value.total_seconds())
    return (datetime.min + timedelta(seconds=seconds)).time()


def india_iso(value):
    return value.astimezone(INDIA_TIMEZONE).isoformat(timespec="seconds")


def india_day_bounds(day):
    start = datetime.combine(day, time.min, tzinfo=INDIA_TIMEZONE)
    end = datetime.combine(
        day + timedelta(days=1),
        time.min,
        tzinfo=INDIA_TIMEZONE,
    )
    return start, end


def parse_india_datetime(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+05:30"))
    return parsed.replace(tzinfo=INDIA_TIMEZONE)


def slots_for_availability_pattern(
    doctor_id, consultation_id, day_name, start_time, end_time
):
    query_args = {
        "KeyConditionExpression": Key("doctor_id").eq(doctor_id),
    }
    matching_slots = []
    while True:
        result = slots_table.query(**query_args)
        for slot in result.get("Items", []):
            if int(slot.get("consultation_type_id", -1)) != consultation_id:
                continue
            slot_start = parse_india_datetime(slot["slot_start_time"])
            local_day = slot.get("local_date")
            if isinstance(local_day, str):
                local_day = date.fromisoformat(local_day)
            elif isinstance(local_day, datetime):
                local_day = local_day.date()
            else:
                local_day = slot_start.date()
            if local_day.strftime("%A").upper() != day_name:
                continue
            slot_time = slot_start.timetz().replace(tzinfo=None)
            if start_time <= slot_time < end_time:
                matching_slots.append(slot)
        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break
        query_args["ExclusiveStartKey"] = last_key
    return matching_slots


def slots_for_consultation_type(doctor_id, consultation_id):
    query_args = {
        "KeyConditionExpression": Key("doctor_id").eq(doctor_id),
    }
    matching_slots = []
    while True:
        result = slots_table.query(**query_args)
        matching_slots.extend(
            slot
            for slot in result.get("Items", [])
            if int(slot.get("consultation_type_id", -1)) == consultation_id
        )
        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            break
        query_args["ExclusiveStartKey"] = last_key
    return matching_slots


def retire_availability_slots(doctor_id, slots):
    retired_slots = []
    try:
        for slot in slots:
            original_status = int(slot.get("status", 1))
            if original_status not in {0, 1}:
                continue
            key = {
                "doctor_id": doctor_id,
                "slot_start_time": slot["slot_start_time"],
            }
            try:
                slots_table.update_item(
                    Key=key,
                    UpdateExpression="SET #status = :retiring",
                    ConditionExpression="#status = :original AND booked_count = :zero",
                    ExpressionAttributeNames={"#status": "status"},
                    ExpressionAttributeValues={
                        ":retiring": -1,
                        ":original": original_status,
                        ":zero": 0,
                    },
                )
            except ClientError as error:
                if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                current = slots_table.get_item(Key=key, ConsistentRead=True).get("Item")
                if current and int(current.get("booked_count", 0)) > 0:
                    raise ConflictError(
                        "Availability cannot be removed or changed while appointments "
                        "are booked during that time."
                    ) from error
                continue
            retired_slots.append((key, original_status))
    except Exception:
        restore_open_availability_slots(retired_slots)
        raise
    return retired_slots


def restore_open_availability_slots(retired_slots):
    for key, original_status in retired_slots:
        slots_table.update_item(
            Key=key,
            UpdateExpression="SET #status = :original",
            ConditionExpression="#status = :retiring AND booked_count = :zero",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":original": original_status,
                ":retiring": -1,
                ":zero": 0,
            },
        )


def consultation_type_has_slots(doctor_id, consultation_id):
    query_args = {
        "KeyConditionExpression": Key("doctor_id").eq(doctor_id),
        "FilterExpression": Attr("consultation_type_id").eq(consultation_id),
        "ProjectionExpression": "consultation_type_id",
        "Limit": 1,
    }
    while True:
        result = slots_table.query(**query_args)
        if result.get("Items"):
            return True
        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            return False
        query_args["ExclusiveStartKey"] = last_key


def delete_slots_for_blackout(doctor_id, start_utc, end_utc):
    query_args = {
        "KeyConditionExpression": Key("doctor_id").eq(doctor_id),
    }

    while True:
        result = slots_table.query(**query_args)

        for slot in result.get("Items", []):

            slot_start = parse_india_datetime(slot["slot_start_time"])
            slot_end = parse_india_datetime(slot["slot_end_time"])

            if slot_start < end_utc and slot_end > start_utc:
                delete_waitlists_for_slot(int(slot["slot_id"]))
                remove_or_block_blackout_slot(doctor_id, slot)

        if "LastEvaluatedKey" not in result:
            break

        query_args["ExclusiveStartKey"] = result["LastEvaluatedKey"]


def delete_waitlists_for_slot(slot_id):
    query_args = {
        "KeyConditionExpression": Key("slot_id").eq(slot_id),
    }

    while True:
        result = waitlists_table.query(**query_args)
        entries = result.get("Items", [])
        if entries:
            publish_blackout_waitlist_removals(entries)
            for entry in entries:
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
                                "waitlist_id = :waitlist_id"
                            ),
                            "ExpressionAttributeValues": {
                                ":waitlist_id": {
                                    "S": str(entry["waitlist_id"])
                                },
                            },
                        }
                    }
                ]
                token_slot_id = entry.get("capacity_token_slot_id")
                if token_slot_id is not None:
                    transaction.append(
                        {
                            "Delete": {
                                "TableName": WAITLIST_TABLE_NAME,
                                "Key": {
                                    "slot_id": {
                                        "N": str(int(token_slot_id))
                                    },
                                    "patient_id": {
                                        "N": str(int(entry["patient_id"]))
                                    },
                                },
                                "ConditionExpression": (
                                    "waitlist_id = :waitlist_id "
                                    "AND #status = :reserved"
                                ),
                                "ExpressionAttributeNames": {
                                    "#status": "status"
                                },
                                "ExpressionAttributeValues": {
                                    ":waitlist_id": {
                                        "S": str(entry["waitlist_id"])
                                    },
                                    ":reserved": {
                                        "S": "CAPACITY_RESERVED"
                                    },
                                },
                            }
                        }
                    )
                waitlists_table.meta.client.transact_write_items(
                    TransactItems=transaction
                )

        last_key = result.get("LastEvaluatedKey")
        if not last_key:
            return
        query_args["ExclusiveStartKey"] = last_key


def publish_blackout_waitlist_removals(entries):
    for offset in range(0, len(entries), 10):
        batch = entries[offset : offset + 10]
        result = eventbridge.put_events(
            Entries=[
                {
                    "EventBusName": EVENT_BUS_NAME,
                    "Source": "medislot.appointments",
                    "DetailType": "WaitlistRemovedBlackout",
                    "Detail": json.dumps(
                        {
                            "notification_id": (
                                f"waitlist-blackout-removed-{entry['waitlist_id']}"
                            ),
                            "waitlist_id": entry["waitlist_id"],
                            "patient_id": str(entry["patient_id"]),
                            "doctor_id": str(entry["doctor_id"]),
                            "slot_id": str(entry["slot_id"]),
                            "slot_start_time": entry["slot_start_time"],
                            "consultation_type_id": int(
                                entry["consultation_type_id"]
                            ),
                            "reason": (
                                "The doctor is unavailable due to a scheduled blackout."
                            ),
                            "status": "REMOVED",
                        },
                        separators=(",", ":"),
                    ),
                }
                for entry in batch
            ],
        )
        published_entries = result.get("Entries", [])
        failed_count = result.get("FailedEntryCount", 0)
        if (
            failed_count
            or len(published_entries) != len(batch)
            or any(
                entry.get("ErrorCode") or not entry.get("EventId")
                for entry in published_entries
            )
        ):
            failures = [
                entry
                for entry in published_entries
                if entry.get("ErrorCode") or not entry.get("EventId")
            ]
            logger.error(
                "Could not publish blackout waitlist removal notifications: "
                "failed_count=%s expected_count=%s returned_count=%s failures=%s",
                failed_count,
                len(batch),
                len(published_entries),
                failures,
            )
            raise RuntimeError(
                "Could not publish all blackout waitlist removal notifications."
            )


def route_doctor_api(event):
    user_id = get_actor(event)
    method = event.get("httpMethod", "GET").upper()
    proxy = (event.get("pathParameters") or {}).get("proxy")
    if proxy is None:
        route_path = event.get("resource", "")
        route_parts = route_path.strip("/").split("/")
        if not route_path or "{proxy+}" in route_parts:
            route_path = event.get("path", "")
            route_parts = route_path.strip("/").split("/")
        try:
            doctors_index = route_parts.index("doctors")
        except ValueError:
            proxy = ""
        else:
            if (
                doctors_index + 1 < len(route_parts)
                and route_parts[doctors_index + 1] == "me"
            ):
                suffix = route_parts[doctors_index + 2 :]
                proxy = (
                    "/".join(suffix)
                    if suffix and not any(part.startswith("{") for part in suffix)
                    else ""
                )
            else:
                proxy = ""
    path = "/me"
    if proxy:
        path += "/" + proxy.strip("/")
    query = event.get("queryStringParameters") or {}
    body = request_body(event) if event.get("body") else {}

    connection = get_connection()
    try:
        with connection.cursor() as cursor:
            doctor_id = doctor_id_for_user(cursor, user_id)
            parts = path.strip("/").split("/")

            if parts == ["me"] and method == "GET":
                return response(200, get_profile(cursor, doctor_id))

            if parts == ["me"] and method == "PUT":
                update_doctor_profile(connection, cursor, doctor_id, body)
                return response(200, get_profile(cursor, doctor_id))

            if parts == ["me", "photo"] and method == "POST":
                result = create_photo_upload(cursor, doctor_id, body)
                return result

            if parts == ["me", "photo", "confirm"] and method == "POST":
                result = confirm_photo_upload(connection, cursor, doctor_id, body)
                return result

            if parts[:2] == ["me", "consultation-types"]:
                if method != "GET":
                    require_verified_doctor(cursor, doctor_id)
                return consultation_types_route(
                    connection, cursor, doctor_id, method, parts[2:], body
                )

            if parts == ["me", "availability"]:
                if method != "GET":
                    require_verified_doctor(cursor, doctor_id)
                return availability_route(
                    connection, cursor, doctor_id, method, body
                )

            if parts[:2] == ["me", "blackouts"]:
                if method != "GET":
                    require_verified_doctor(cursor, doctor_id)
                return blackouts_route(
                    connection, cursor, doctor_id, method, parts[2:], body, query
                )

            if parts == ["me", "schedule"] and method == "GET":
                return get_day_schedule(cursor, doctor_id, query)

            raise LookupError("Doctor endpoint not found")
    finally:
        connection.close()


def update_doctor_profile(connection, cursor, doctor_id, body):
    allowed = {
        "first_name",
        "last_name",
        "phone_number",
        "license_number",
        "experience_years",
        "qualification",
        "languages",
    }
    values = {key: body[key] for key in allowed if key in body}
    if "experience_years" in values:
        values["experience_years"] = int(values["experience_years"])
        if values["experience_years"] < 0:
            raise ValueError("Experience years cannot be negative")
    hospital_fields = {"hospital_name", "city", "address", "hospital_phone"}
    if hospital_fields.intersection(body):
        name = str(body.get("hospital_name", "")).strip()
        if not name:
            raise ValueError("hospital_name is required when updating hospital details")
        cursor.execute(
            """
            SELECT hospital_id FROM hospitals
            WHERE hospital_name = %s AND city <=> %s AND address <=> %s
            LIMIT 1
            """,
            (name, body.get("city"), body.get("address")),
        )
        hospital = cursor.fetchone()
        if hospital:
            hospital_id = hospital["hospital_id"]
        else:
            cursor.execute(
                """
                INSERT INTO hospitals (hospital_name, city, address, phone_number)
                VALUES (%s, %s, %s, %s)
                """,
                (name, body.get("city"), body.get("address"), body.get("hospital_phone")),
            )
            hospital_id = cursor.lastrowid
        values["hospital_id"] = hospital_id

    if values:
        assignments = ", ".join(f"{field} = %s" for field in values)
        cursor.execute(
            f"UPDATE doctors SET {assignments} WHERE doctor_id = %s",
            (*values.values(), doctor_id),
        )

    if "specializations" in body:
        submitted_names = body["specializations"]
        if isinstance(submitted_names, str):
            submitted_names = submitted_names.split(",")
        if not isinstance(submitted_names, list):
            raise ValueError("specializations must be a comma-separated string or list")
        names_by_lowercase = {}
        for item in submitted_names:
            name = str(item).strip()
            if name:
                names_by_lowercase[name.casefold()] = name
        cursor.execute(
            "DELETE FROM doctor_specializations WHERE doctor_id = %s",
            (doctor_id,),
        )
        for name in names_by_lowercase.values():
            cursor.execute(
                """
                INSERT INTO specializations (specialization_name)
                VALUES (%s)
                ON DUPLICATE KEY UPDATE
                    specialization_id = LAST_INSERT_ID(specialization_id)
                """,
                (name,),
            )
            cursor.execute(
                """
                INSERT INTO doctor_specializations (doctor_id, specialization_id)
                VALUES (%s, %s)
                """,
                (doctor_id, cursor.lastrowid),
            )
    elif "specialization_ids" in body:
        specialization_ids = body["specialization_ids"]
        if not isinstance(specialization_ids, list):
            raise ValueError("specialization_ids must be a list")
        normalized_ids = sorted({int(item) for item in specialization_ids})
        cursor.execute(
            "DELETE FROM doctor_specializations WHERE doctor_id = %s",
            (doctor_id,),
        )
        for specialization_id in normalized_ids:
            cursor.execute(
                """
                INSERT INTO doctor_specializations (doctor_id, specialization_id)
                VALUES (%s, %s)
                """,
                (doctor_id, specialization_id),
            )
    refresh_doctor_verification(cursor, doctor_id)
    connection.commit()


def create_photo_upload(cursor, doctor_id, body):
    content_type = body.get("content_type")
    extensions = {
        "image/jpeg": "jpg",
        "image/png": "png",
        "image/webp": "webp",
    }
    if content_type not in extensions:
        raise ValueError("content_type must be image/jpeg, image/png, or image/webp")
    key = f"doctors/{doctor_id}/profile.{extensions[content_type]}"
    upload_url = s3.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": PHOTO_BUCKET_NAME,
            "Key": key,
            "ContentType": content_type,
        },
        ExpiresIn=300,
    )
    return response(200, {"upload_url": upload_url, "key": key, "expires_in": 300})


def confirm_photo_upload(connection, cursor, doctor_id, body):
    key = body.get("key", "")
    if not key.startswith(f"doctors/{doctor_id}/profile.") or key.rsplit(".", 1)[-1] not in {
        "jpg", "png", "webp"
    }:
        raise ValueError("Invalid profile photo key")
    try:
        metadata = s3.head_object(Bucket=PHOTO_BUCKET_NAME, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey"}:
            raise ValueError("Upload the profile photo before confirming it") from None
        raise
    if metadata.get("ContentLength", 0) <= 0 or metadata["ContentLength"] > 5 * 1024 * 1024:
        raise ValueError("Profile photo must be between 1 byte and 5 MB")
    if metadata.get("ContentType") not in {"image/jpeg", "image/png", "image/webp"}:
        raise ValueError("Unsupported profile photo type")
    cursor.execute(
        "UPDATE doctors SET profile_image_key = %s WHERE doctor_id = %s",
        (key, doctor_id),
    )
    verified = refresh_doctor_verification(cursor, doctor_id)
    connection.commit()
    return response(200, {"message": "Profile photo saved", "is_verified": verified})


def get_or_create_consultation_type(cursor, name, duration):
    cursor.execute(
        """
        SELECT consultation_type_id FROM consultation_types
        WHERE consultation_name = %s AND duration_minutes = %s
        ORDER BY consultation_type_id LIMIT 1
        """,
        (name, duration),
    )
    row = cursor.fetchone()
    if row:
        return row["consultation_type_id"]
    cursor.execute(
        """
        INSERT INTO consultation_types
            (consultation_name, duration_minutes)
        VALUES (%s, %s)
        """,
        (name, duration),
    )
    return cursor.lastrowid


def consultation_types_route(connection, cursor, doctor_id, method, tail, body):
    if not tail and method == "GET":
        cursor.execute(
            """
            SELECT ct.consultation_type_id, ct.consultation_name,
                   ct.duration_minutes, dct.capacity, dct.fee, dct.is_active
            FROM doctor_consulting_types dct
            JOIN consultation_types ct
              ON ct.consultation_type_id = dct.consultation_type_id
            WHERE dct.doctor_id = %s AND dct.is_active = TRUE
            ORDER BY ct.consultation_type_id
            """,
            (doctor_id,),
        )
        return response(200, {"consultation_types": cursor.fetchall()})

    if not tail and method == "POST":
        name, duration, capacity, fee = validate_consultation(body)
        consultation_id = get_or_create_consultation_type(
            cursor, name, duration
        )
        cursor.execute(
            """
            SELECT capacity FROM doctor_consulting_types
            WHERE consultation_type_id = %s AND doctor_id = %s
            """,
            (consultation_id, doctor_id),
        )
        existing = cursor.fetchone()
        if (
            existing
            and int(existing["capacity"]) != capacity
            and consultation_type_has_slots(doctor_id, consultation_id)
        ):
            raise ConflictError(
                "This consultation type's capacity can't be changed "
                "after slots are generated."
            )
        cursor.execute(
            """
            INSERT INTO doctor_consulting_types
                (consultation_type_id, doctor_id, capacity, fee, is_active)
            VALUES (%s, %s, %s, %s, TRUE)
            ON DUPLICATE KEY UPDATE
                capacity = VALUES(capacity),
                fee = VALUES(fee),
                is_active = TRUE
            """,
            (consultation_id, doctor_id, capacity, fee),
        )
        connection.commit()
        return response(201, {"consultation_type_id": consultation_id})

    if len(tail) == 1:
        consultation_id = int(tail[0])
        cursor.execute(
            """
                        SELECT ct.consultation_name, ct.duration_minutes,
                                     dct.capacity,
                                     dct.fee, dct.is_active
                        FROM doctor_consulting_types dct
                        JOIN consultation_types ct
                            ON ct.consultation_type_id = dct.consultation_type_id
                        WHERE dct.consultation_type_id = %s
                          AND dct.doctor_id = %s
                          AND dct.is_active = TRUE
            """,
            (consultation_id, doctor_id),
        )
        current = cursor.fetchone()
        if not current:
            raise LookupError("Consultation type not found")
        if method == "PUT":
            merged = {**current, **body}
            name, duration, capacity, fee = validate_consultation(merged)
            type_changed = (
                name != current["consultation_name"]
                or duration != int(current["duration_minutes"])
                or capacity != int(current["capacity"])
            )
            if type_changed and consultation_type_has_slots(
                doctor_id, consultation_id
            ):
                raise ConflictError(
                    "This consultation type can't be changed after slots are generated."
                )
            target_id = get_or_create_consultation_type(
                cursor, name, duration
            )
            if target_id != consultation_id:
                cursor.execute(
                    """
                    SELECT capacity FROM doctor_consulting_types
                    WHERE consultation_type_id = %s AND doctor_id = %s
                    """,
                    (target_id, doctor_id),
                )
                target = cursor.fetchone()
                if (
                    target
                    and int(target["capacity"]) != capacity
                    and consultation_type_has_slots(doctor_id, target_id)
                ):
                    raise ConflictError(
                        "This consultation type's capacity can't be changed "
                        "after slots are generated."
                    )
            cursor.execute(
                """
                INSERT INTO doctor_consulting_types
                    (consultation_type_id, doctor_id, capacity, fee, is_active)
                VALUES (%s, %s, %s, %s, TRUE)
                ON DUPLICATE KEY UPDATE
                    capacity = VALUES(capacity),
                    fee = VALUES(fee),
                    is_active = TRUE
                """,
                (target_id, doctor_id, capacity, fee),
            )
            if target_id != consultation_id:
                cursor.execute(
                    """
                    UPDATE availability_patterns
                    SET consultation_type_id = %s
                    WHERE doctor_id = %s AND consultation_type_id = %s
                      AND is_active = TRUE
                    """,
                    (target_id, doctor_id, consultation_id),
                )
            if target_id != consultation_id:
                cursor.execute(
                    """
                    UPDATE doctor_consulting_types
                    SET is_active = FALSE
                    WHERE consultation_type_id = %s AND doctor_id = %s
                    """,
                    (consultation_id, doctor_id),
                )
            connection.commit()
            return response(200, {"message": "Consultation type updated"})
        if method == "DELETE":
            slots_to_remove = slots_for_consultation_type(
                doctor_id, consultation_id
            )
            if any(
                int(slot.get("booked_count", 0)) > 0
                for slot in slots_to_remove
            ):
                raise ConflictError(
                    "This consultation type cannot be deactivated while "
                    "appointments are booked in its slots."
                )
            retired_slots = retire_availability_slots(
                doctor_id, slots_to_remove
            )
            try:
                cursor.execute(
                    """
                    UPDATE availability_patterns
                    SET is_active = FALSE
                    WHERE consultation_type_id = %s AND doctor_id = %s
                      AND is_active = TRUE
                    """,
                    (consultation_id, doctor_id),
                )
                cursor.execute(
                    """
                    UPDATE doctor_consulting_types
                    SET is_active = FALSE
                    WHERE consultation_type_id = %s AND doctor_id = %s
                    """,
                    (consultation_id, doctor_id),
                )
                connection.commit()
            except Exception:
                restore_open_availability_slots(retired_slots)
                raise

            for slot in slots_to_remove:
                key = {
                    "doctor_id": doctor_id,
                    "slot_start_time": slot["slot_start_time"],
                }
                try:
                    slots_table.delete_item(
                        Key=key,
                        ConditionExpression="booked_count = :zero",
                        ExpressionAttributeValues={":zero": 0},
                    )
                except ClientError as error:
                    if error.response["Error"]["Code"] != (
                        "ConditionalCheckFailedException"
                    ):
                        raise
                    if slots_table.get_item(
                        Key=key, ConsistentRead=True
                    ).get("Item"):
                        raise ConflictError(
                            "Consultation type could not be deactivated because "
                            "a slot changed while the update was being saved. "
                            "Please reload and try again."
                        ) from error
            logger.info(
                "Consultation type %s deactivated for doctor %s",
                consultation_id,
                doctor_id,
            )
            return response(200, {"message": "Consultation type deactivated"})
    raise LookupError("Consultation type endpoint not found")


def availability_route(connection, cursor, doctor_id, method, body):
    if method == "GET":
        cursor.execute(
            """
            SELECT ap.pattern_id, ap.consultation_type_id, ap.day_of_week,
                   ap.start_time, ap.end_time
            FROM availability_patterns ap
                        JOIN doctor_consulting_types dct
                            ON dct.consultation_type_id = ap.consultation_type_id
                         AND dct.doctor_id = ap.doctor_id
                        WHERE ap.doctor_id = %s
                          AND ap.is_active = TRUE
                          AND dct.is_active = TRUE
            ORDER BY ap.day_of_week, ap.start_time
            """,
            (doctor_id,),
        )
        patterns = cursor.fetchall()
        for pattern in patterns:
            pattern["start_time"] = parse_sql_time(pattern["start_time"]).strftime("%H:%M")
            pattern["end_time"] = parse_sql_time(pattern["end_time"]).strftime("%H:%M")
        return response(200, {"patterns": patterns})
    if method != "PUT":
        raise LookupError("Availability endpoint not found")

    patterns = body.get("patterns")
    if not isinstance(patterns, list):
        raise ValueError("patterns must be a list")
    normalized = []
    for pattern in patterns:
        try:
            consultation_id = int(pattern["consultation_type_id"])
            day_name = str(pattern["day_of_week"]).upper()
            start = time.fromisoformat(pattern["start_time"])
            end = time.fromisoformat(pattern["end_time"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Each pattern needs a consultation type, weekday, start, and end") from None
        if day_name not in {
            "MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY",
            "FRIDAY", "SATURDAY", "SUNDAY",
        }:
            raise ValueError("day_of_week must be a weekday name")
        if start >= end:
            raise ValueError("Pattern end_time must be after start_time")
        if any(
            existing_day == day_name
            and start < existing_end
            and end > existing_start
            for _, existing_day, existing_start, existing_end in normalized
        ):
            raise ValueError(
                f"Hours overlap an existing block on {day_name.title()}; choose a different time."
            )
        cursor.execute(
            """
                        SELECT consultation_type_id FROM doctor_consulting_types
                        WHERE consultation_type_id = %s AND doctor_id = %s
                            AND is_active = TRUE
            """,
            (consultation_id, doctor_id),
        )
        if not cursor.fetchone():
            raise ValueError("Consultation type does not belong to this doctor")
        normalized.append((consultation_id, day_name, start, end))

    requested_patterns = set(normalized)
    cursor.execute(
        """
        SELECT pattern_id, consultation_type_id, day_of_week, start_time, end_time
        FROM availability_patterns
        WHERE doctor_id = %s AND is_active = TRUE
        """,
        (doctor_id,),
    )
    existing_patterns = cursor.fetchall()
    existing_values = set()
    removed_patterns = []
    for pattern in existing_patterns:
        value = (
            int(pattern["consultation_type_id"]),
            str(pattern["day_of_week"]).upper(),
            parse_sql_time(pattern["start_time"]),
            parse_sql_time(pattern["end_time"]),
        )
        existing_values.add(value)
        if value not in requested_patterns:
            removed_patterns.append(value)
    added_pattern_count = len(requested_patterns - existing_values)

    slots_to_remove = []
    for consultation_id, day_name, start, end in removed_patterns:
        matched_slots = slots_for_availability_pattern(
            doctor_id,
            consultation_id,
            day_name,
            start,
            end,
        )
        if any(int(slot.get("booked_count", 0)) > 0 for slot in matched_slots):
            raise ConflictError(
                "Availability cannot be removed or changed while appointments "
                "are booked during that time."
            )
        slots_to_remove.extend(matched_slots)
    slots_to_remove = list(
        {
            (doctor_id, slot["slot_start_time"]): slot
            for slot in slots_to_remove
        }.values()
    )

    retired_slots = retire_availability_slots(doctor_id, slots_to_remove)
    try:
        for pattern in existing_patterns:
            value = (
                int(pattern["consultation_type_id"]),
                str(pattern["day_of_week"]).upper(),
                parse_sql_time(pattern["start_time"]),
                parse_sql_time(pattern["end_time"]),
            )
            if value not in requested_patterns:
                cursor.execute(
                    """
                    UPDATE availability_patterns
                    SET is_active = FALSE
                    WHERE pattern_id = %s
                    """,
                    (pattern["pattern_id"],),
                )

        for consultation_id, day_name, start, end in normalized:
            value = (consultation_id, day_name, start, end)
            if value in existing_values:
                continue
            cursor.execute(
                """
                INSERT INTO availability_patterns
                    (doctor_id, consultation_type_id, day_of_week, start_time, end_time)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (doctor_id, consultation_id, day_name, start, end),
            )
        connection.commit()
    except Exception:
        restore_open_availability_slots(retired_slots)
        raise
    for slot in slots_to_remove:
        key = {
            "doctor_id": doctor_id,
            "slot_start_time": slot["slot_start_time"],
        }
        try:
            slots_table.delete_item(
                Key=key,
                ConditionExpression="booked_count = :zero",
                ExpressionAttributeValues={":zero": 0},
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            if slots_table.get_item(Key=key, ConsistentRead=True).get("Item"):
                raise ConflictError(
                    "Availability could not be removed because a slot changed "
                    "while the update was being saved. Please reload and try again."
                ) from error
    window_days = int(
        get_parameter(f"/medislot/{ENVIRONMENT}/booking-window-days")
    )
    if not 1 <= window_days <= 90:
        raise ValueError("booking-window-days must be between 1 and 90")
    start_day = datetime.now(INDIA_TIMEZONE).date()
    queue_slot_materialization(
        start_day,
        start_day + timedelta(days=window_days - 1),
    )
    logger.info("Availability saved for doctor %s: %s patterns", doctor_id, len(normalized))
    return response(
        200,
        {
            "patterns_saved": len(normalized),
            "patterns_added": added_pattern_count,
            "patterns_removed": len(removed_patterns),
        },
    )


def blackouts_route(connection, cursor, doctor_id, method, tail, body, query):
    if tail == ["booked-appointments"] and method == "GET":
        try:
            start_day = date.fromisoformat(query.get("start_date", ""))
            end_day = date.fromisoformat(query.get("end_date", ""))
        except (TypeError, ValueError) as error:
            raise ValueError(
                "start_date and end_date must use YYYY-MM-DD format"
            ) from error
        if end_day < start_day:
            raise ValueError("end_date must be on or after start_date")
        start_ist, _ = india_day_bounds(start_day)
        _, end_ist = india_day_bounds(end_day)
        cursor.execute(
            """
            SELECT MIN(appointment_id) AS appointment_id
            FROM appointments
            WHERE doctor_id = %s
              AND status = 'BOOKED'
              AND COALESCE(slot_start_time, appointment_datetime) >= %s
              AND COALESCE(slot_start_time, appointment_datetime) < %s
              AND COALESCE(slot_start_time, appointment_datetime) > %s
            GROUP BY slot_id,
                     COALESCE(slot_start_time, appointment_datetime)
            ORDER BY COALESCE(slot_start_time, appointment_datetime)
            """,
            (
                doctor_id,
                start_ist.replace(tzinfo=None),
                end_ist.replace(tzinfo=None),
                datetime.now(INDIA_TIMEZONE).replace(tzinfo=None),
            ),
        )
        appointment_ids = [
            int(row["appointment_id"]) for row in cursor.fetchall()
        ]
        return response(
            200,
            {
                "appointment_ids": appointment_ids,
                "slot_count": len(appointment_ids),
            },
        )
    if not tail and method == "GET":
        cursor.execute(
            """
            SELECT blackout_id, start_date, end_date
            FROM blackout_dates
            WHERE doctor_id = %s
            ORDER BY start_date
            """,
            (doctor_id,),
        )
        blackouts = cursor.fetchall()
        for blackout in blackouts:
            blackout["start_display"] = blackout["start_date"].strftime("%d %b %Y")
            blackout["end_display"] = blackout["end_date"].strftime("%d %b %Y")
        return response(200, {"blackouts": blackouts})
    if not tail and method == "POST":
        try:
            start_day = date.fromisoformat(body.get("start_date", ""))
            end_day = date.fromisoformat(body.get("end_date", ""))
        except (TypeError, ValueError) as error:
            raise ValueError(
                "start_date and end_date must use YYYY-MM-DD format"
            ) from error
        if end_day < start_day:
            raise ValueError("end_date must be on or after start_date")
        if start_day < datetime.now(INDIA_TIMEZONE).date():
            raise ValueError("start_date must be today or a future date")
        start_ist, _ = india_day_bounds(start_day)
        _, end_ist = india_day_bounds(end_day)
        locked_slots = lock_unbooked_slots_for_blackout(
            doctor_id,
            start_ist,
            end_ist,
        )
        committed = False
        try:
            cursor.execute(
                """
                INSERT INTO blackout_dates (doctor_id, start_date, end_date)
                VALUES (%s, %s, %s)
                """,
                (doctor_id, start_day, end_day),
            )
            blackout_id = cursor.lastrowid
            connection.commit()
            committed = True

            delete_slots_for_blackout(
                doctor_id,
                start_ist,
                end_ist,
            )
            queue_slot_materialization(
                start_day,
                end_day,
            )
        except Exception:
            if not committed:
                restore_blackout_slot_locks(locked_slots)
            raise

        logger.info(
            "Blackout %s added for doctor %s; slot regeneration queued",
            blackout_id,
            doctor_id,
        )
        return response(201, {"blackout_id": blackout_id})
    if len(tail) == 1 and method == "DELETE":
        blackout_id = int(tail[0])

        cursor.execute(
            """
            SELECT blackout_id, start_date, end_date
            FROM blackout_dates
            WHERE blackout_id = %s
            AND doctor_id = %s
            """,
            (blackout_id, doctor_id),
        )

        removed_blackout = cursor.fetchone()

        if not removed_blackout:
            raise LookupError("Blackout date not found")

        affected_day = removed_blackout["start_date"]
        last_affected_day = removed_blackout["end_date"]

        cursor.execute(
            """
            DELETE FROM blackout_dates
            WHERE blackout_id = %s AND doctor_id = %s
            """,
            (blackout_id, doctor_id),
        )

        connection.commit()
        queue_slot_materialization(affected_day, last_affected_day)

        logger.info(
            "Blackout %s removed for doctor %s; slot regeneration queued for %s through %s",
            blackout_id,
            doctor_id,
            affected_day,
            last_affected_day,
        )

        return response(
            200,
            {
                "message": "Blackout date deleted"
            }
        )
    raise LookupError("Blackout endpoint not found")


def get_day_schedule(cursor, doctor_id, query):
    if not query.get("date"):
        raise ValueError("date query parameter is required (YYYY-MM-DD)")
    local_day = date.fromisoformat(query["date"])
    start_utc, end_utc = india_day_bounds(local_day)
    slots = query_slots_in_range(
        slots_table,
        doctor_id,
        india_iso(start_utc),
        india_iso(end_utc - timedelta(seconds=1)),
    )
    consultation_ids = {
        int(item["consultation_type_id"]) for item in slots
    }
    consultation_details = {}
    if consultation_ids:
        placeholders = ",".join(["%s"] * len(consultation_ids))
        cursor.execute(
            f"""
            SELECT ct.consultation_type_id, ct.consultation_name,
                   ct.duration_minutes, dct.fee
            FROM consultation_types ct
            LEFT JOIN doctor_consulting_types dct
              ON dct.consultation_type_id = ct.consultation_type_id
             AND dct.doctor_id = %s
            WHERE ct.consultation_type_id IN ({placeholders})
            """,
            (doctor_id, *tuple(consultation_ids)),
        )
        consultation_details = {
            int(row["consultation_type_id"]): row
            for row in cursor.fetchall()
        }
    slot_ids = [int(item["slot_id"]) for item in slots]
    appointments_by_slot = {}
    if slot_ids:
        placeholders = ",".join(["%s"] * len(slot_ids))
        cursor.execute(
            f"""
            SELECT a.slot_id, a.appointment_id, a.patient_id,
                   a.created_at, p.first_name, p.last_name,
                   p.phone_number, a.status
            FROM appointments a
            JOIN patients p ON p.patient_id = a.patient_id
            WHERE a.doctor_id = %s AND a.slot_id IN ({placeholders})
              AND a.status IN ('BOOKED', 'COMPLETED', 'NO_SHOW')
            ORDER BY a.appointment_id
            """,
            (doctor_id, *slot_ids),
        )
        for appointment in cursor.fetchall():
            appointments_by_slot.setdefault(int(appointment["slot_id"]), []).append(
                appointment
            )
    for item in slots:
        item["appointments"] = appointments_by_slot.get(int(item["slot_id"]), [])
        consultation = consultation_details.get(
            int(item["consultation_type_id"]), {}
        )
        item["consultation_name"] = consultation.get("consultation_name", "")
        item["duration_minutes"] = consultation.get("duration_minutes")
        item["consultation_fee"] = consultation.get("fee")
        item["slot_start_time"] = india_iso(
            parse_india_datetime(item["slot_start_time"])
        )
        item["slot_end_time"] = india_iso(
            parse_india_datetime(item["slot_end_time"])
        )
        item["start_time"] = item["slot_start_time"]
        item["end_time"] = item["slot_end_time"]
    slots.sort(
        key=lambda item: parse_india_datetime(item["slot_start_time"])
    )
    return response(200, {"date": local_day.isoformat(), "slots": slots})


def lambda_handler(event, context):
    started_at = perf_counter()
    try:
        result = route_doctor_api(event)
    except PermissionError as error:
        result = response(403, {"message": str(error)})
    except ConflictError as error:
        result = response(409, {"message": str(error)})
    except LookupError as error:
        result = response(404, {"message": str(error)})
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        result = response(400, {"message": str(error)})
    except pymysql.err.IntegrityError:
        logger.exception("Doctor API rejected a conflicting database change")
        result = response(409, {"message": "The requested change conflicts with existing data"})
    except Exception:
        logger.exception("Doctor API request failed")
        result = response(500, {"message": "Internal server error"})
    status_code = result["statusCode"]
    duration_ms = (perf_counter() - started_at) * 1000
    metric_data = [
        ("DoctorApiRequests", 1, "Count"),
        ("DoctorApiDurationMs", duration_ms, "Milliseconds"),
    ]
    if status_code >= 400:
        metric_data.append(("DoctorApiErrors", 1, "Count"))
    for metric_name, value, unit in metric_data:
        publish_metric(metric_name, value, unit)
    logger.info(
        "Doctor API request completed: method=%s path=%s status=%s duration_ms=%.2f",
        event.get("httpMethod", "GET"),
        (event.get("pathParameters") or {}).get("proxy", "/me"),
        status_code,
        duration_ms,
    )
    return result
