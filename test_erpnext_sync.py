"""
Tests for erpnext_sync.py

Run with:
    pytest test_erpnext_sync.py -v                        # unit tests only (default)
    pytest test_erpnext_sync.py -v --live                 # unit tests + live integration tests
    pytest test_erpnext_sync.py -v -k "Live"              # live integration tests only

Live tests hit your real ERPNext server using the credentials in local_config.py.
They generate a batch of mock attendance logs and POST them as real Employee Checkins,
then clean up after themselves (checkins are deleted on teardown).

Prerequisites for live tests:
  - ERPNext server must be reachable at ERPNEXT_URL
  - At least one active Employee must exist; set LIVE_TEST_EMPLOYEE_ID below
    to that employee's field value (default: looks it up automatically)
"""

import datetime
import json
import os
import random
import sys
import types
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests

# ---------------------------------------------------------------------------
# Toggle: set this to the Employee ID / biometric ID to use in live tests.
# Leave as None to auto-detect the first active employee from the server.
# ---------------------------------------------------------------------------
LIVE_TEST_EMPLOYEE_ID = None  # e.g. "HR-EMP-00001" or "1"

# ---------------------------------------------------------------------------
# Minimal fake config so importing the module doesn't blow up in unit tests
# ---------------------------------------------------------------------------

fake_config = types.ModuleType("local_config")
fake_config.ERPNEXT_URL = "http://erp.test"
fake_config.ERPNEXT_API_KEY = "key"
fake_config.ERPNEXT_API_SECRET = "secret"
fake_config.LOGS_DIRECTORY = "/tmp/zk_test_logs"
fake_config.PULL_FREQUENCY = 30
fake_config.IMPORT_START_DATE = None
fake_config.devices = []
fake_config.ERPNEXT_VERSION = 14
fake_config.device_punch_values_IN = [0, 4]
fake_config.device_punch_values_OUT = [1, 5]
sys.modules["local_config"] = fake_config

# Stub out heavy third-party deps before import
sys.modules.setdefault("zk", types.ModuleType("zk"))
sys.modules["zk"].ZK = MagicMock()

pickle_mod = types.ModuleType("pickledb")


class _FakePickleDB:
    def __init__(self, *a, **kw):
        self._store: dict = {}

    def get(self, key):
        return self._store.get(key)

    def set(self, key, value):
        self._store[key] = value

    def save(self):
        pass


pickle_mod.PickleDB = _FakePickleDB
sys.modules.setdefault("pickledb", pickle_mod)

os.makedirs(fake_config.LOGS_DIRECTORY, exist_ok=True)

import erpnext_sync as zka  # noqa: E402  (must come after stubs)


# ---------------------------------------------------------------------------
# pytest hook: register --live flag
# ---------------------------------------------------------------------------


def pytest_addoption(parser):
    parser.addoption(
        "--live",
        action="store_true",
        default=False,
        help="Run live integration tests against the real ERPNext server",
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_log(user_id="42", uid=1, punch=0, status_val=1, ts=None):
    return {
        "user_id": user_id,
        "uid": uid,
        "punch": punch,
        "status": status_val,
        "timestamp": ts or datetime.datetime(2024, 1, 15, 9, 0, 0),
    }


def make_mock_attendance_batch(
    employee_id: str, n: int = 3, base_date: datetime.datetime = None
):
    """
    Generate n days of IN/OUT pairs for a given employee.
    Defaults to starting 2 days ago so timestamps are in the past.
    Returns a flat list of log dicts alternating IN (punch=0) and OUT (punch=1).
    """
    base_date = base_date or (
        datetime.datetime.now().replace(hour=8, minute=0, second=0, microsecond=0)
        - datetime.timedelta(days=n + 1)
    )
    logs = []
    uid_counter = random.randint(10000, 99999)
    for i in range(n):
        day = base_date + datetime.timedelta(days=i)
        logs.append(
            {
                "user_id": employee_id,
                "uid": uid_counter + (i * 2),
                "punch": 0,  # IN
                "status": 1,
                "timestamp": day.replace(hour=9, minute=random.randint(0, 29)),
            }
        )
        logs.append(
            {
                "user_id": employee_id,
                "uid": uid_counter + (i * 2) + 1,
                "punch": 1,  # OUT
                "status": 1,
                "timestamp": day.replace(hour=18, minute=random.randint(0, 29)),
            }
        )
    return logs


# ---------------------------------------------------------------------------
# Live test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def live_config(request):
    """
    Loads real local_config.py and patches zka to use real credentials.
    Skipped automatically if --live is not passed.
    """
    if not request.config.getoption("--live"):
        pytest.skip("Pass --live to run integration tests")

    sys.modules.pop("local_config", None)
    try:
        import importlib

        real_cfg = importlib.import_module("local_config")
    except ModuleNotFoundError:
        pytest.skip("local_config.py not found — cannot run live tests")
    finally:
        sys.modules["local_config"] = fake_config  # always restore for unit tests

    # Patch the module-level config values zka reads at call time
    zka.config.ERPNEXT_URL = real_cfg.ERPNEXT_URL
    zka.config.ERPNEXT_API_KEY = real_cfg.ERPNEXT_API_KEY
    zka.config.ERPNEXT_API_SECRET = real_cfg.ERPNEXT_API_SECRET
    zka.config.ERPNEXT_VERSION = getattr(real_cfg, "ERPNEXT_VERSION", 15)
    zka.ERPNEXT_VERSION = zka.config.ERPNEXT_VERSION
    return real_cfg


@pytest.fixture(scope="session")
def live_employee_id(live_config):
    """Resolve the employee ID to use for live tests (auto-detects if not set above)."""
    if LIVE_TEST_EMPLOYEE_ID:
        return LIVE_TEST_EMPLOYEE_ID

    headers = {
        "Authorization": f"token {live_config.ERPNEXT_API_KEY}:{live_config.ERPNEXT_API_SECRET}",
        "Accept": "application/json",
    }
    params = {
        "filters": '[["status","=","Active"]]',
        "fields": '["name","attendance_device_id"]',
        "limit": 1,
    }
    resp = requests.get(
        f"{live_config.ERPNEXT_URL}/api/resource/Employee",
        headers=headers,
        params=params,
        timeout=10,
    )
    assert resp.status_code == 200, f"Could not fetch employees: {resp.text}"
    data = resp.json().get("data", [])
    assert data, "No active employees found — create one or set LIVE_TEST_EMPLOYEE_ID"
    emp = data[0]
    emp_id = emp.get("attendance_device_id") or emp.get("name")
    print(f"\n[live] Using employee: {emp_id}")
    return emp_id


@pytest.fixture
def created_checkins(live_config):
    """
    Collects checkin document names created during a test and deletes them on teardown.
    Use by appending to the list: created_checkins.append(name)
    """
    names = []
    yield names
    headers = {
        "Authorization": f"token {live_config.ERPNEXT_API_KEY}:{live_config.ERPNEXT_API_SECRET}",
        "Accept": "application/json",
    }
    for name in names:
        url = f"{live_config.ERPNEXT_URL}/api/resource/Employee Checkin/{name}"
        resp = requests.delete(url, headers=headers, timeout=10)
        status = "OK" if resp.status_code == 202 else f"FAILED ({resp.status_code})"
        print(f"[live] Cleanup {name}: {status}")


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------


class TestSafeParseDt:
    def test_valid_timestamp(self):
        result = zka._safe_parse_dt("2024-01-15 09:00:00.000000", zka.TIMESTAMP_FMT)
        assert result == datetime.datetime(2024, 1, 15, 9, 0, 0)

    def test_returns_none_for_none(self):
        assert zka._safe_parse_dt(None, zka.TIMESTAMP_FMT) is None

    def test_returns_none_for_garbage(self):
        assert zka._safe_parse_dt("not-a-date", zka.TIMESTAMP_FMT) is None

    def test_valid_date_fmt(self):
        result = zka._safe_parse_dt("20240115", zka.DATE_FMT)
        assert result == datetime.datetime(2024, 1, 15)

    def test_parses_without_microseconds(self):
        # Regression: str(datetime) produces no microseconds — parser must tolerate this
        result = zka._safe_parse_dt("2024-01-15 09:00:00", zka.TIMESTAMP_FMT)
        assert result == datetime.datetime(2024, 1, 15, 9, 0, 0)


class TestSafeGetErrorStr:
    def _mock_response(self, body=None, raise_json=False):
        r = Mock()
        if raise_json:
            r.json.side_effect = ValueError("no json")
            r.__dict__ = {"status_code": 500}
        else:
            r.json.return_value = body
        return r

    def test_extracts_exc_traceback(self):
        body = {"exc": json.dumps(["Traceback line 1"])}
        r = self._mock_response(body)
        assert zka._safe_get_error_str(r) == "Traceback line 1"

    def test_returns_json_dump_without_exc(self):
        body = {"message": "Something went wrong"}
        r = self._mock_response(body)
        assert "Something went wrong" in zka._safe_get_error_str(r)

    def test_falls_back_to_dict_repr(self):
        r = self._mock_response(raise_json=True)
        assert isinstance(zka._safe_get_error_str(r), str)


class TestResolvePunchDirection:
    def test_fixed_in(self):
        assert zka._resolve_punch_direction(0, "IN") == "IN"

    def test_fixed_out(self):
        assert zka._resolve_punch_direction(1, "OUT") == "OUT"

    def test_auto_detects_in(self):
        assert zka._resolve_punch_direction(0, "AUTO") == "IN"
        assert zka._resolve_punch_direction(4, "AUTO") == "IN"

    def test_auto_detects_out(self):
        assert zka._resolve_punch_direction(1, "AUTO") == "OUT"
        assert zka._resolve_punch_direction(5, "AUTO") == "OUT"

    def test_auto_unknown_returns_none(self):
        assert zka._resolve_punch_direction(99, "AUTO") is None


class TestApplyFnToKey:
    def test_transforms_value(self):
        obj = {"ts": 1705312800.0}
        result = zka._apply_fn_to_key(obj, "ts", datetime.datetime.fromtimestamp)
        assert isinstance(result["ts"], datetime.datetime)

    def test_returns_same_object(self):
        obj = {"x": 1}
        assert zka._apply_fn_to_key(obj, "x", lambda v: v * 2) is obj


class TestGetDumpPath:
    def test_replaces_dots_in_ip(self):
        path = zka._get_dump_path("DEV1", "192.168.1.100")
        assert "192_168_1_100" in path
        assert "DEV1" in path

    def test_ends_with_json(self):
        assert zka._get_dump_path("D", "1.2.3.4").endswith(".json")


class TestGetLastLine:
    def test_returns_none_for_missing_file(self, tmp_path):
        assert zka._get_last_line(str(tmp_path / "nope.log")) is None

    def test_returns_none_for_empty_file(self, tmp_path):
        f = tmp_path / "empty.log"
        f.write_text("")
        assert zka._get_last_line(str(f)) is None

    def test_single_line_small_file(self, tmp_path):
        f = tmp_path / "small.log"
        f.write_text("only line\n")
        assert zka._get_last_line(str(f)).strip() == "only line"

    def test_multi_line_small_file(self, tmp_path):
        f = tmp_path / "multi.log"
        f.write_text("line1\nline2\nline3\n")
        assert zka._get_last_line(str(f)).strip() == "line3"

    def test_large_file_last_line(self, tmp_path):
        f = tmp_path / "large.log"
        lines = [f"log entry number {i}\n" for i in range(300)]
        f.write_text("".join(lines))
        assert zka._get_last_line(str(f)).strip() == "log entry number 299"


class TestFindResumeIndex:
    BASE_TS = datetime.datetime(2024, 1, 15, 9, 0, 0)

    def _logs(self, n=5):
        return [
            make_log(
                user_id=str(i), uid=i, ts=self.BASE_TS + datetime.timedelta(hours=i)
            )
            for i in range(n)
        ]

    def test_starts_at_zero_with_no_log_and_no_start_date(self, tmp_path):
        fake_config.IMPORT_START_DATE = None
        assert zka._find_resume_index(self._logs(), str(tmp_path / "missing.log")) == 0

    def test_resumes_after_matching_entry(self, tmp_path):
        fake_config.IMPORT_START_DATE = None
        logs = self._logs(5)
        entry = logs[2]
        last_line = (
            "\t".join(
                [
                    "OK",
                    "CHK-001",
                    "x",
                    "x",
                    str(entry["user_id"]),
                    str(entry["timestamp"].timestamp()),
                ]
            )
            + "\n"
        )
        f = tmp_path / "success.log"
        f.write_text(last_line)
        assert zka._find_resume_index(logs, str(f)) == 3

    def test_import_start_date_skips_earlier_entries(self, tmp_path):
        fake_config.IMPORT_START_DATE = "20240115"
        assert zka._find_resume_index(self._logs(5), str(tmp_path / "missing.log")) == 0
        fake_config.IMPORT_START_DATE = None

    def test_import_start_date_future_returns_zero(self, tmp_path):
        fake_config.IMPORT_START_DATE = "20300101"
        assert zka._find_resume_index(self._logs(5), str(tmp_path / "missing.log")) == 0
        fake_config.IMPORT_START_DATE = None


class TestBuildAllowlistedErrors:
    def test_all_errors_by_default(self):
        if hasattr(fake_config, "allowed_exceptions"):
            delattr(fake_config, "allowed_exceptions")
        assert zka._build_allowlisted_errors() == list(zka._ALL_ALLOWLISTED_ERRORS)

    def test_subset_by_index(self):
        fake_config.allowed_exceptions = [1, 3]
        errors = zka._build_allowlisted_errors()
        assert errors == [zka.EMPLOYEE_NOT_FOUND_ERROR, zka.DUPLICATE_CHECKIN_ERROR]
        del fake_config.allowed_exceptions


class TestSendToErpnext:
    TS = datetime.datetime(2024, 1, 15, 9, 0, 0)

    @patch("erpnext_sync.requests.post")
    def test_success_returns_200_and_name(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=Mock(return_value={"message": {"name": "CHK-001"}}),
        )
        code, name = zka.send_to_erpnext("EMP001", self.TS, "DEV1", "IN")
        assert code == 200 and name == "CHK-001"

    @patch("erpnext_sync.requests.post")
    def test_failure_returns_status_and_error(self, mock_post):
        mock_post.return_value = Mock(
            status_code=404,
            json=Mock(return_value={"message": zka.EMPLOYEE_NOT_FOUND_ERROR}),
        )
        code, msg = zka.send_to_erpnext("UNKNOWN", self.TS)
        assert code == 404
        assert zka.EMPLOYEE_NOT_FOUND_ERROR in msg

    @patch("erpnext_sync.requests.post")
    def test_correct_url_for_v14(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=Mock(return_value={"message": {"name": "CHK-002"}}),
        )
        zka.ERPNEXT_VERSION = 14
        zka.send_to_erpnext("EMP", self.TS)
        assert "hrms" in mock_post.call_args[0][0]

    @patch("erpnext_sync.requests.post")
    def test_correct_url_for_v13(self, mock_post):
        mock_post.return_value = Mock(
            status_code=200,
            json=Mock(return_value={"message": {"name": "CHK-003"}}),
        )
        zka.ERPNEXT_VERSION = 13
        zka.send_to_erpnext("EMP", self.TS)
        assert "erpnext" in mock_post.call_args[0][0]
        zka.ERPNEXT_VERSION = 14


class TestSendShiftSyncToErpnext:
    TS = datetime.datetime(2024, 1, 15, 9, 0, 0)

    @patch("erpnext_sync.requests.put")
    def test_success_returns_200(self, mock_put):
        mock_put.return_value = Mock(status_code=200)
        assert zka.send_shift_sync_to_erpnext("Morning", self.TS) == 200

    @patch("erpnext_sync.requests.put")
    def test_failure_returns_non_200(self, mock_put):
        mock_put.return_value = Mock(
            status_code=500,
            json=Mock(return_value={"message": "Internal Error"}),
        )
        assert zka.send_shift_sync_to_erpnext("Morning", self.TS) == 500

    @patch("erpnext_sync.requests.put")
    def test_exception_returns_500(self, mock_put):
        mock_put.side_effect = ConnectionError("network down")
        assert zka.send_shift_sync_to_erpnext("Morning", self.TS) == 500


class TestGetShiftTypeDeviceMapping:
    @patch("erpnext_sync.requests.get")
    def test_parses_response_correctly(self, mock_get):
        mock_get.return_value = Mock(
            status_code=200,
            json=Mock(
                return_value={
                    "data": [
                        {"name": "Morning", "related_device_id": "D1,D2"},
                        {"name": "Night", "related_device_id": "D3"},
                        {"name": "NoDevice", "related_device_id": None},
                    ]
                }
            ),
        )
        mapping = zka.get_shift_type_device_mapping()
        assert len(mapping) == 2
        assert mapping[0]["shift_type_name"] == ["Morning"]
        assert mapping[0]["related_device_id"] == ["D1", "D2"]

    @patch("erpnext_sync.requests.get")
    def test_empty_data_returns_empty_list(self, mock_get):
        mock_get.return_value = Mock(
            status_code=200, json=Mock(return_value={"data": []})
        )
        assert zka.get_shift_type_device_mapping() == []

    @patch("erpnext_sync.requests.get")
    def test_non_200_returns_empty_list(self, mock_get):
        mock_get.return_value = Mock(status_code=403)
        assert zka.get_shift_type_device_mapping() == []


class TestPullProcessAndPushData:
    BASE_TS = datetime.datetime(2024, 1, 15, 9, 0, 0)

    def _device(self):
        return {
            "device_id": "TEST_DEV",
            "ip": "192.168.1.1",
            "punch_direction": "AUTO",
            "clear_from_device_on_fetch": False,
            "latitude": None,
            "longitude": None,
        }

    def _logs(self):
        return [
            make_log(user_id="1", uid=1, punch=0, ts=self.BASE_TS),
            make_log(
                user_id="2",
                uid=2,
                punch=1,
                ts=self.BASE_TS + datetime.timedelta(hours=1),
            ),
        ]

    @patch("erpnext_sync._find_resume_index", return_value=0)
    @patch("erpnext_sync.send_to_erpnext", return_value=(200, "CHK-OK"))
    def test_all_logs_sent_on_success(self, mock_send, mock_idx):
        fake_config.IMPORT_START_DATE = None
        zka.pull_process_and_push_data(self._device(), self._logs())
        assert mock_send.call_count == 2

    @patch("erpnext_sync._find_resume_index", return_value=1)
    @patch("erpnext_sync.send_to_erpnext", return_value=(200, "CHK-OK"))
    def test_resumes_from_index(self, mock_send, mock_idx):
        fake_config.IMPORT_START_DATE = None
        zka.pull_process_and_push_data(self._device(), self._logs())
        assert mock_send.call_count == 1

    @patch("erpnext_sync._find_resume_index", return_value=0)
    @patch("erpnext_sync.send_to_erpnext", return_value=(500, "Some unexpected error"))
    def test_raises_on_non_allowlisted_error(self, mock_send, mock_idx):
        fake_config.IMPORT_START_DATE = None
        with pytest.raises(RuntimeError, match="ERPNext API call failed"):
            zka.pull_process_and_push_data(self._device(), self._logs())

    @patch("erpnext_sync._find_resume_index", return_value=0)
    @patch(
        "erpnext_sync.send_to_erpnext", return_value=(404, zka.EMPLOYEE_NOT_FOUND_ERROR)
    )
    def test_does_not_raise_on_allowlisted_error(self, mock_send, mock_idx):
        fake_config.IMPORT_START_DATE = None
        zka.pull_process_and_push_data(self._device(), self._logs())


class TestUpdateShiftLastSyncTimestamp:
    TS = datetime.datetime(2024, 1, 15, 9, 0, 0)

    def _mapping(self, device_ids=None):
        return [
            {"shift_type_name": ["Morning"], "related_device_id": device_ids or ["D1"]}
        ]

    def _prime_status(self, device_id="D1", push=True, pull_ts=None):
        pull_ts = pull_ts or self.TS
        if push:
            zka.status.set(f"{device_id}_push_timestamp", str(pull_ts))
        zka.status.set(f"{device_id}_pull_timestamp", str(pull_ts))

    @patch("erpnext_sync.send_shift_sync_to_erpnext", return_value=200)
    def test_syncs_when_all_devices_pushed(self, mock_sync):
        self._prime_status()
        zka.status.set("Morning_sync_timestamp", None)
        zka.update_shift_last_sync_timestamp(self._mapping())
        mock_sync.assert_called_once()

    @patch("erpnext_sync.send_shift_sync_to_erpnext", return_value=200)
    def test_skips_when_device_not_pushed(self, mock_sync):
        zka.status.set("D1_push_timestamp", None)
        zka.update_shift_last_sync_timestamp(self._mapping())
        mock_sync.assert_not_called()

    @patch("erpnext_sync.send_shift_sync_to_erpnext", return_value=200)
    def test_skips_when_already_synced(self, mock_sync):
        self._prime_status(pull_ts=self.TS)
        zka.status.set(
            "Morning_sync_timestamp", str(self.TS + datetime.timedelta(hours=1))
        )
        zka.update_shift_last_sync_timestamp(self._mapping())
        mock_sync.assert_not_called()

    @patch("erpnext_sync.send_shift_sync_to_erpnext", return_value=200)
    def test_uses_min_pull_timestamp_across_devices(self, mock_sync):
        early = self.TS
        late = self.TS + datetime.timedelta(hours=2)
        for device_id, ts in [("D1", early), ("D2", late)]:
            zka.status.set(f"{device_id}_push_timestamp", str(ts))
            zka.status.set(f"{device_id}_pull_timestamp", str(ts))
        zka.status.set("Morning_sync_timestamp", None)
        mapping = [{"shift_type_name": ["Morning"], "related_device_id": ["D1", "D2"]}]
        zka.update_shift_last_sync_timestamp(mapping)
        assert mock_sync.call_args[0][1] == early

    @patch("erpnext_sync.send_shift_sync_to_erpnext", return_value=200)
    def test_handles_string_shift_name_backward_compat(self, mock_sync):
        self._prime_status()
        zka.status.set("Morning_sync_timestamp", None)
        zka.update_shift_last_sync_timestamp(
            [{"shift_type_name": "Morning", "related_device_id": ["D1"]}]
        )
        mock_sync.assert_called_once()


# ---------------------------------------------------------------------------
# Live Integration Tests  (only run when --live is passed)
# ---------------------------------------------------------------------------


class TestLiveErpNextConnection:
    """Basic connectivity checks — run first to fail fast if the server is unreachable."""

    def test_server_is_reachable(self, live_config):
        resp = requests.get(live_config.ERPNEXT_URL, timeout=5)
        assert resp.status_code < 500, f"Server error: {resp.status_code}"

    def test_api_credentials_are_valid(self, live_config):
        headers = {
            "Authorization": f"token {live_config.ERPNEXT_API_KEY}:{live_config.ERPNEXT_API_SECRET}",
            "Accept": "application/json",
        }
        resp = requests.get(
            f"{live_config.ERPNEXT_URL}/api/method/frappe.auth.get_logged_user",
            headers=headers,
            timeout=5,
        )
        assert resp.status_code == 200, f"Auth failed: {resp.text}"

    def test_employee_checkin_doctype_accessible(self, live_config):
        headers = {
            "Authorization": f"token {live_config.ERPNEXT_API_KEY}:{live_config.ERPNEXT_API_SECRET}",
            "Accept": "application/json",
        }
        resp = requests.get(
            f"{live_config.ERPNEXT_URL}/api/resource/Employee Checkin?limit=1",
            headers=headers,
            timeout=5,
        )
        assert resp.status_code == 200, f"Cannot access Employee Checkin: {resp.text}"


class TestLiveSendToErpnext:
    """Sends real mock attendance logs to ERPNext and verifies they land correctly."""

    def test_single_checkin_in(self, live_config, live_employee_id, created_checkins):
        ts = datetime.datetime.now().replace(microsecond=0) - datetime.timedelta(
            hours=3
        )
        code, name = zka.send_to_erpnext(
            live_employee_id, ts, device_id="LIVE_TEST", log_type="IN"
        )
        assert code == 200, f"Expected 200, got {code}: {name}"
        created_checkins.append(name)
        print(f"\n[live] Created IN checkin: {name}")

    def test_single_checkin_out(self, live_config, live_employee_id, created_checkins):
        ts = datetime.datetime.now().replace(microsecond=0) - datetime.timedelta(
            hours=1
        )
        code, name = zka.send_to_erpnext(
            live_employee_id, ts, device_id="LIVE_TEST", log_type="OUT"
        )
        assert code == 200, f"Expected 200, got {code}: {name}"
        created_checkins.append(name)
        print(f"\n[live] Created OUT checkin: {name}")

    def test_duplicate_returns_allowlisted_error(
        self, live_config, live_employee_id, created_checkins
    ):
        """Same timestamp sent twice — should return the duplicate error, not raise."""
        ts = datetime.datetime.now().replace(microsecond=0) - datetime.timedelta(
            hours=6
        )
        code1, name1 = zka.send_to_erpnext(live_employee_id, ts, log_type="IN")
        assert code1 == 200
        created_checkins.append(name1)

        code2, msg2 = zka.send_to_erpnext(live_employee_id, ts, log_type="IN")
        assert code2 != 200
        assert zka.DUPLICATE_CHECKIN_ERROR in msg2

    def test_unknown_employee_returns_expected_error(self, live_config):
        ts = datetime.datetime.now().replace(microsecond=0)
        code, msg = zka.send_to_erpnext(
            "NONEXISTENT_EMP_LIVE_TEST_99999", ts, log_type="IN"
        )
        assert code != 200
        assert zka.EMPLOYEE_NOT_FOUND_ERROR in msg


class TestLiveBatchUpload:
    """Generates a realistic multi-day batch and pushes it through pull_process_and_push_data."""

    def test_batch_structure(self, live_config, live_employee_id):
        logs = make_mock_attendance_batch(live_employee_id, n=2)
        assert len(logs) == 4  # 2 days × 2 punches
        assert [l["punch"] for l in logs] == [0, 1, 0, 1]  # noqa: E741
        for log in logs:
            assert log["user_id"] == live_employee_id
            assert isinstance(log["timestamp"], datetime.datetime)

    def test_full_batch_upload_succeeds(
        self, live_config, live_employee_id, created_checkins
    ):
        """Pushes 3 days of IN/OUT pairs (6 checkins total) and asserts all succeed."""
        logs = make_mock_attendance_batch(live_employee_id, n=3)
        device = {
            "device_id": "LIVE_BATCH_TEST",
            "ip": "0.0.0.0",
            "punch_direction": "AUTO",
            "clear_from_device_on_fetch": False,
            "latitude": None,
            "longitude": None,
        }

        results = []
        original_send = zka.send_to_erpnext

        def tracking_send(*args, **kwargs):
            code, name = original_send(*args, **kwargs)
            if code == 200:
                created_checkins.append(name)
            results.append((code, name))
            return code, name

        with patch("erpnext_sync._find_resume_index", return_value=0), patch(
            "erpnext_sync.send_to_erpnext", side_effect=tracking_send
        ):
            zka.pull_process_and_push_data(device, logs)

        assert len(results) == len(logs)
        failed = [(c, m) for c, m in results if c != 200]
        assert not failed, f"Some checkins failed: {failed}"
        print(
            f"\n[live] Batch: {len(results)} checkins created → {[n for _, n in results]}"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
