"""
ZK Device → ERPNext Attendance Sync
"""

import datetime
import json
import logging
import os
import time
from logging.handlers import RotatingFileHandler
from typing import Optional

import requests
from pickledb import PickleDB
from zk import ZK

import local_config as config

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EMPLOYEE_NOT_FOUND_ERROR = "No Employee found for the given employee field value"
EMPLOYEE_INACTIVE_ERROR = "Transactions cannot be created for an Inactive Employee"
DUPLICATE_CHECKIN_ERROR = "This employee already has a log with the same timestamp"

_ALL_ALLOWLISTED_ERRORS = [
    EMPLOYEE_NOT_FOUND_ERROR,
    EMPLOYEE_INACTIVE_ERROR,
    DUPLICATE_CHECKIN_ERROR,
]

ERPNEXT_VERSION: int = getattr(config, "ERPNEXT_VERSION", 14)
DEVICE_PUNCH_IN: list[int] = getattr(config, "device_punch_values_IN", [0, 4])
DEVICE_PUNCH_OUT: list[int] = getattr(config, "device_punch_values_OUT", [1, 5])
TIMESTAMP_FMT = "%Y-%m-%d %H:%M:%S.%f"
DATE_FMT = "%Y%m%d"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_allowlisted_errors() -> list[str]:
    if not hasattr(config, "allowed_exceptions"):
        return list(_ALL_ALLOWLISTED_ERRORS)
    return [_ALL_ALLOWLISTED_ERRORS[i - 1] for i in config.allowed_exceptions]


ALLOWLISTED_ERRORS = _build_allowlisted_errors()


def _safe_parse_dt(value: Optional[str], fmt: str) -> Optional[datetime.datetime]:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except Exception:
        try:
            return datetime.datetime.strptime(value, fmt)
        except Exception:
            return None


def _safe_get_error_str(response: requests.Response) -> str:
    try:
        body = response.json()
        if "exc" in body:
            return json.loads(body["exc"])[0]
        return json.dumps(body)
    except Exception:
        return str(response.__dict__)


def _apply_fn_to_key(obj: dict, key: str, fn) -> dict:
    obj[key] = fn(obj[key])
    return obj


def _get_dump_path(device_id: str, device_ip: str) -> str:
    safe_ip = device_ip.replace(".", "_")
    return os.path.join(
        config.LOGS_DIRECTORY, f"{device_id}_{safe_ip}_last_fetch_dump.json"
    )


def _get_last_line(filepath: str) -> Optional[str]:
    """Return the last non-empty line of *filepath*, or None if missing/empty."""
    if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
        return None

    if os.path.getsize(filepath) < 5_000:
        last = None
        with open(filepath) as fh:
            for last in fh:
                pass
        return last

    with open(filepath, "rb") as fh:
        fh.seek(-2, os.SEEK_END)
        while fh.read(1) != b"\n":
            fh.seek(-2, os.SEEK_CUR)
        return fh.readline().decode()


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def setup_logger(
    name: str,
    log_file: str,
    level: int = logging.INFO,
    formatter: Optional[logging.Formatter] = None,
) -> logging.Logger:
    formatter = formatter or logging.Formatter(
        "%(asctime)s\t%(levelname)s\t%(message)s"
    )
    handler = RotatingFileHandler(log_file, maxBytes=10_000_000, backupCount=50)
    handler.setFormatter(formatter)
    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.hasHandlers():
        logger.addHandler(handler)
    return logger


def _log_path(filename: str) -> str:
    return os.path.join(config.LOGS_DIRECTORY, filename)


# ---------------------------------------------------------------------------
# ERPNext API
# ---------------------------------------------------------------------------


def _auth_headers() -> dict:
    return {
        "Authorization": f"token {config.ERPNEXT_API_KEY}:{config.ERPNEXT_API_SECRET}",
        "Accept": "application/json",
    }


def send_to_erpnext(
    employee_field_value,
    timestamp: datetime.datetime,
    device_id: Optional[str] = None,
    log_type: Optional[str] = None,
    latitude=None,
    longitude=None,
) -> tuple[int, str]:
    app = "hrms" if ERPNEXT_VERSION > 13 else "erpnext"
    url = (
        f"{config.ERPNEXT_URL}/api/method/"
        f"{app}.hr.doctype.employee_checkin.employee_checkin"
        f".add_log_based_on_employee_field"
    )
    payload = {
        "employee_field_value": employee_field_value,
        "timestamp": str(timestamp),
        "device_id": device_id,
        "log_type": log_type,
        "latitude": latitude,
        "longitude": longitude,
    }
    response = requests.post(url, headers=_auth_headers(), json=payload)

    if response.status_code == 200:
        name = response.json()["message"]["name"]
        return 200, name

    error_str = _safe_get_error_str(response)
    error_logger.error(
        "\t".join(
            [
                "ERPNext API error",
                str(employee_field_value),
                str(timestamp.timestamp()),
                str(device_id),
                str(log_type),
                error_str,
            ]
        )
    )
    return response.status_code, error_str


def send_shift_sync_to_erpnext(
    shift_type_name: str, sync_timestamp: datetime.datetime
) -> int:
    url = f"{config.ERPNEXT_URL}/api/resource/Shift Type/{shift_type_name}"
    payload = {"last_sync_of_checkin": str(sync_timestamp)}
    try:
        response = requests.put(url, headers=_auth_headers(), json=payload)
        if response.status_code == 200:
            info_logger.info(
                "\t".join(
                    [
                        "Shift Type synced",
                        shift_type_name,
                        str(sync_timestamp.timestamp()),
                    ]
                )
            )
        else:
            error_logger.error(
                "\t".join(
                    [
                        "Shift Type sync error",
                        shift_type_name,
                        str(sync_timestamp.timestamp()),
                        _safe_get_error_str(response),
                    ]
                )
            )
        return response.status_code
    except Exception:
        error_logger.exception(
            "\t".join(
                [
                    "Exception syncing Shift Type",
                    shift_type_name,
                    str(sync_timestamp.timestamp()),
                ]
            )
        )
        return 500


def get_shift_type_device_mapping() -> list[dict]:
    url = f'{config.ERPNEXT_URL}/api/resource/Shift Type?fields=["name","related_device_id"]'
    info_logger.info(f"Fetching Shift Type Device Mapping: {url}")
    response = requests.get(url, headers=_auth_headers())
    mapping = []
    if response.status_code == 200:
        for st in response.json().get("data", []):
            if st.get("related_device_id"):
                mapping.append(
                    {
                        "shift_type_name": [st["name"]],
                        "related_device_id": [
                            d.strip() for d in st["related_device_id"].split(",")
                        ],
                    }
                )
    config.shift_type_device_mapping = mapping
    return mapping


# ---------------------------------------------------------------------------
# Device
# ---------------------------------------------------------------------------


def get_all_attendance_from_device(
    ip: str,
    port: int = 4370,
    timeout: int = 30,
    device_id: Optional[str] = None,
    clear_from_device_on_fetch: bool = False,
) -> list[dict]:
    zk = ZK(ip, port=port, timeout=timeout)
    conn = None
    try:
        conn = zk.connect()
        info_logger.info(f"{ip}\tDisabling device: {conn.disable_device()}")

        attendances = conn.get_attendance()
        info_logger.info(f"{ip}\tFetched {len(attendances)} records")

        status.set(f"{device_id}_push_timestamp", None)
        status.set(f"{device_id}_pull_timestamp", str(datetime.datetime.now()))
        status.save()

        if attendances:
            dump_path = _get_dump_path(device_id, ip)
            with open(dump_path, "w") as fh:
                fh.write(
                    json.dumps(
                        [a.__dict__ for a in attendances],
                        default=datetime.datetime.timestamp,
                    )
                )
            if clear_from_device_on_fetch:
                info_logger.info(f"{ip}\tClearing device: {conn.clear_attendance()}")

        info_logger.info(f"{ip}\tEnabling device: {conn.enable_device()}")
        return [a.__dict__ for a in attendances]

    except Exception:
        error_logger.exception(f"{ip} exception when fetching from device")
        raise RuntimeError("Device fetch failed.")
    finally:
        if conn:
            conn.disconnect()


# ---------------------------------------------------------------------------
# Core sync logic
# ---------------------------------------------------------------------------


def _resolve_punch_direction(punch_value: int, device_direction: str) -> Optional[str]:
    if device_direction != "AUTO":
        return device_direction
    if punch_value in DEVICE_PUNCH_OUT:
        return "OUT"
    if punch_value in DEVICE_PUNCH_IN:
        return "IN"
    return None


def _find_resume_index(logs: list[dict], success_log_path: str) -> int:
    """Return the index of the first log entry we should process."""
    last_line = _get_last_line(success_log_path)
    import_start = _safe_parse_dt(config.IMPORT_START_DATE, DATE_FMT)

    if not last_line and not import_start:
        return 0

    last_user_id: Optional[str] = None
    last_ts: Optional[datetime.datetime] = None

    if last_line:
        parts = last_line.split("\t")
        last_user_id, raw_ts = parts[4], parts[5]
        last_ts = datetime.datetime.fromtimestamp(float(raw_ts))

    if import_start:
        if last_ts is None or last_ts < import_start:
            last_ts = import_start
            last_user_id = None

    for i, log in enumerate(logs):
        if last_user_id and last_ts:
            if str(log["user_id"]) == last_user_id and log["timestamp"] == last_ts:
                return i + 1  # resume *after* this entry
        elif last_ts and log["timestamp"] >= last_ts:
            return i

    return 0


def pull_process_and_push_data(
    device: dict, device_attendance_logs: Optional[list] = None
):
    device_id = device["device_id"]
    success_log_path = _log_path(f"attendance_success_log_{device_id}.log")
    failed_log_path = _log_path(f"attendance_failed_log_{device_id}.log")
    success_logger = setup_logger(f"success_{device_id}", success_log_path)
    failed_logger = setup_logger(f"failed_{device_id}", failed_log_path, logging.ERROR)

    if not device_attendance_logs:
        device_attendance_logs = get_all_attendance_from_device(
            device["ip"],
            device_id=device_id,
            clear_from_device_on_fetch=device["clear_from_device_on_fetch"],
        )
        if not device_attendance_logs:
            return

    start_index = _find_resume_index(device_attendance_logs, success_log_path)

    for log in device_attendance_logs[start_index:]:
        punch_direction = _resolve_punch_direction(
            log["punch"], device["punch_direction"]
        )
        status_code, message = send_to_erpnext(
            log["user_id"],
            log["timestamp"],
            device_id,
            punch_direction,
            latitude=device["latitude"],
            longitude=device["longitude"],
        )

        row = "\t".join(
            [
                message,
                str(log["uid"]),
                str(log["user_id"]),
                str(log["timestamp"].timestamp()),
                str(log["punch"]),
                str(log["status"]),
                json.dumps(log, default=str),
            ]
        )

        if status_code == 200:
            success_logger.info(row)
        else:
            failed_logger.error(f"{status_code}\t{row}")
            if not any(err in message for err in ALLOWLISTED_ERRORS):
                raise RuntimeError(
                    "ERPNext API call failed — stopping to avoid data loss."
                )


def update_shift_last_sync_timestamp(shift_type_device_mapping: list[dict]):
    for mapping in shift_type_device_mapping:
        pull_timestamps = []
        all_pushed = True

        for device_id in mapping["related_device_id"]:
            if not status.get(f"{device_id}_push_timestamp"):
                all_pushed = False
                break
            ts = _safe_parse_dt(
                status.get(f"{device_id}_pull_timestamp"), TIMESTAMP_FMT
            )
            if ts:
                pull_timestamps.append(ts)

        if not all_pushed or not pull_timestamps:
            continue

        min_pull_ts = min(pull_timestamps)

        # backward-compat: accept plain string shift names
        shift_names = mapping["shift_type_name"]
        if isinstance(shift_names, str):
            shift_names = [shift_names]

        for shift in shift_names:
            try:
                current_sync = _safe_parse_dt(
                    status.get(f"{shift}_sync_timestamp"), TIMESTAMP_FMT
                )
                if current_sync and min_pull_ts <= current_sync:
                    continue
                if send_shift_sync_to_erpnext(shift, min_pull_ts) == 200:
                    status.set(f"{shift}_sync_timestamp", str(min_pull_ts))
                    status.save()
            except Exception:
                error_logger.exception(
                    f"Exception in update_shift_last_sync_timestamp for shift: {shift}"
                )


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------


def main():
    try:
        last_lift_off = _safe_parse_dt(status.get("lift_off_timestamp"), TIMESTAMP_FMT)
        due = datetime.datetime.now() - datetime.timedelta(
            minutes=config.PULL_FREQUENCY
        )
        if last_lift_off and last_lift_off >= due:
            return  # not yet time

        status.set("lift_off_timestamp", str(datetime.datetime.now()))
        status.save()
        info_logger.info("Cleared for lift off!")

        for device in config.devices:
            device_id = device["device_id"]
            info_logger.info(f"Processing device: {device_id}")
            dump_file = _get_dump_path(device_id, device["ip"])

            cached_logs = None
            if os.path.exists(dump_file):
                error_logger.error(
                    f"Dump file found for {device_id} — previous run may have crashed. Retrying."
                )
                with open(dump_file) as fh:
                    raw = fh.read()
                if raw:
                    cached_logs = [
                        _apply_fn_to_key(
                            entry, "timestamp", datetime.datetime.fromtimestamp
                        )
                        for entry in json.loads(raw)
                    ]

            try:
                pull_process_and_push_data(device, cached_logs)
                status.set(f"{device_id}_push_timestamp", str(datetime.datetime.now()))
                status.save()
                if os.path.exists(dump_file):
                    os.remove(dump_file)
                info_logger.info(f"Successfully processed device: {device_id}")
            except Exception:
                error_logger.exception(
                    f"Exception processing device: {json.dumps(device, default=str)}"
                )

        if hasattr(config, "shift_type_device_mapping"):
            update_shift_last_sync_timestamp(config.shift_type_device_mapping)

        status.set("mission_accomplished_timestamp", str(datetime.datetime.now()))
        status.save()
        info_logger.info("Mission accomplished!")

    except Exception:
        error_logger.exception("Unhandled exception in main()")


def infinite_loop(sleep_time: int = 15):
    print("Service running...")
    while True:
        try:
            main()
        except BaseException as exc:
            print(exc)
        time.sleep(sleep_time)


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------

os.makedirs(config.LOGS_DIRECTORY, exist_ok=True)

error_logger = setup_logger("error_logger", _log_path("error.log"), logging.ERROR)
info_logger = setup_logger("info_logger", _log_path("logs.log"))
status = PickleDB(_log_path("status.json"))

if __name__ == "__main__":
    get_shift_type_device_mapping()
    infinite_loop()
