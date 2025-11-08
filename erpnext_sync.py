import local_config as config
import requests
import datetime
import json
import os
import sys
import time
import logging
from logging.handlers import RotatingFileHandler
from pickledb import PickleDB
from zk import ZK, const

EMPLOYEE_NOT_FOUND_ERROR_MESSAGE = "No Employee found for the given employee field value"
EMPLOYEE_INACTIVE_ERROR_MESSAGE = "Transactions cannot be created for an Inactive Employee"
DUPLICATE_EMPLOYEE_CHECKIN_ERROR_MESSAGE = "This employee already has a log with the same timestamp"
allowlisted_errors = [EMPLOYEE_NOT_FOUND_ERROR_MESSAGE, EMPLOYEE_INACTIVE_ERROR_MESSAGE, DUPLICATE_EMPLOYEE_CHECKIN_ERROR_MESSAGE]

if hasattr(config,'allowed_exceptions'):
    allowlisted_errors_temp = []
    for error_number in config.allowed_exceptions:
        allowlisted_errors_temp.append(allowlisted_errors[error_number-1])
    allowlisted_errors = allowlisted_errors_temp

device_punch_values_IN = getattr(config, 'device_punch_values_IN', [0,4])
device_punch_values_OUT = getattr(config, 'device_punch_values_OUT', [1,5])
ERPNEXT_VERSION = getattr(config, 'ERPNEXT_VERSION', 14)

# possible area of further developemt
    # Real-time events - setup getting events pushed from the machine rather then polling.
        #- this is documented as 'Real-time events' in the ZKProtocol manual.

# Notes:
# Status Keys in status.json
#  - lift_off_timestamp
#  - mission_accomplished_timestamp
#  - <device_id>_pull_timestamp
#  - <device_id>_push_timestamp
#  - <shift_type>_sync_timestamp

def main():
    """Takes care of checking if it is time to pull data based on config,
    then calling the relevent functions to pull data and push to EPRNext.

    """
    try:
        last_lift_off_timestamp = _safe_convert_date(status.get('lift_off_timestamp'), "%Y-%m-%d %H:%M:%S.%f")
        if (last_lift_off_timestamp and last_lift_off_timestamp < datetime.datetime.now() - datetime.timedelta(minutes=config.PULL_FREQUENCY)) or not last_lift_off_timestamp:
            status.set('lift_off_timestamp', str(datetime.datetime.now()))
            status.save()
            info_logger.info("Cleared for lift off!")
            for device in config.devices:
                device_attendance_logs = None
                info_logger.info("Processing Device: "+ device['device_id'])
                dump_file = get_dump_file_name_and_directory(device['device_id'], device['ip'])
                if os.path.exists(dump_file):
                    info_logger.error('Device Attendance Dump Found in Log Directory. This can mean the program crashed unexpectedly. Retrying with dumped data.')
                    with open(dump_file, 'r') as f:
                        file_contents = f.read()
                        if file_contents:
                            device_attendance_logs = list(map(lambda x: _apply_function_to_key(x, 'timestamp', datetime.datetime.fromtimestamp), json.loads(file_contents)))
                try:
                    pull_process_and_push_data(device, device_attendance_logs)
                    status.set(f'{device["device_id"]}_push_timestamp', str(datetime.datetime.now()))
                    status.save()
                    if os.path.exists(dump_file):
                        os.remove(dump_file)
                    info_logger.info("Successfully processed Device: "+ device['device_id'])
                except:
                    error_logger.exception('exception when calling pull_process_and_push_data function for device'+json.dumps(device, default=str))
            if hasattr(config,'shift_type_device_mapping'):
                update_shift_last_sync_timestamp(config.shift_type_device_mapping)
            status.set('mission_accomplished_timestamp', str(datetime.datetime.now()))
            status.save()
            info_logger.info("Mission Accomplished!")
    except:
        error_logger.exception('exception has occurred in the main function...')


def pull_process_and_push_data(device, device_attendance_logs=None):
    """ Takes a single device config as param and pulls data from that device.

    params:
    device: a single device config object from the local_config file
    device_attendance_logs: fetching from device is skipped if this param is passed. used to restart failed fetches from previous runs.
    """
    attendance_success_log_file = '_'.join(["attendance_success_log", device['device_id']])
    attendance_failed_log_file = '_'.join(["attendance_failed_log", device['device_id']])
    attendance_success_logger = setup_logger(attendance_success_log_file, '/'.join([config.LOGS_DIRECTORY, attendance_success_log_file])+'.log')
    attendance_failed_logger = setup_logger(attendance_failed_log_file, '/'.join([config.LOGS_DIRECTORY, attendance_failed_log_file])+'.log')
    
    # سجل منفصل للسجلات المتخطاة (بما في ذلك التكرارات)
    attendance_skipped_log_file = '_'.join(["attendance_skipped_log", device['device_id']])
    attendance_skipped_logger = setup_logger(attendance_skipped_log_file, '/'.join([config.LOGS_DIRECTORY, attendance_skipped_log_file])+'.log')
    
    duplicates_log_file = '_'.join(["attendance_duplicates_log", device['device_id']])
    duplicates_logger = setup_logger(duplicates_log_file, '/'.join([config.LOGS_DIRECTORY, duplicates_log_file])+'.log')
    
    if not device_attendance_logs:
        device_attendance_logs = get_all_attendance_from_device(device['ip'], device_id=device['device_id'], clear_from_device_on_fetch=device['clear_from_device_on_fetch'])
        if not device_attendance_logs:
            return
    
    # تطبيق فلترة صارمة على تاريخ البداية
    import_start_date = _safe_convert_date(config.IMPORT_START_DATE, "%Y%m%d")
    if import_start_date:
        orig_count = len(device_attendance_logs)
        device_attendance_logs = [log for log in device_attendance_logs if log['timestamp'] >= import_start_date]
        filtered_out = orig_count - len(device_attendance_logs)
        if filtered_out > 0:
            info_logger.info(f"تم استبعاد {filtered_out} سجل قبل تاريخ البداية {import_start_date}")
        info_logger.info(f"عدد السجلات بعد التصفية: {len(device_attendance_logs)}")
        
        # فحص إضافي للتحقق من أن السجلات المتبقية تلبي شرط التاريخ
        if device_attendance_logs:
            earliest_date = min(log['timestamp'] for log in device_attendance_logs)
            info_logger.info(f"أقدم تاريخ في السجلات المتبقية: {earliest_date}")
    
    # نحن الآن نعمل مع السجلات الأحدث أولاً - نتخطى البحث عن آخر سجل تم معالجته
    # لأننا سنبدأ دائماً من السجلات الأحدث
    
    skipped_count = 0
    processed_count = 0
    success_count = 0
    duplicate_count = 0
    not_found_count = 0
    
    # معالجة السجلات بالترتيب المستلم (من الأحدث للأقدم)
    for device_attendance_log in device_attendance_logs:
        try:
            processed_count += 1
            punch_direction = device['punch_direction']
            if punch_direction == 'AUTO':
                if device_attendance_log['punch'] in device_punch_values_OUT:
                    punch_direction = 'OUT'
                elif device_attendance_log['punch'] in device_punch_values_IN:
                    punch_direction = 'IN'
                else:
                    punch_direction = None
            
            # إرسال البيانات إلى ERPNext
            erpnext_status_code, erpnext_message = send_to_erpnext(device_attendance_log['user_id'], device_attendance_log['timestamp'], device['device_id'], punch_direction)
            
            # معالجة النتائج بناءً على رمز الحالة
            if erpnext_status_code == 200:
                # تم الإرسال بنجاح
                success_count += 1
                attendance_success_logger.info("\t".join([erpnext_message, str(device_attendance_log['uid']),
                    str(device_attendance_log['user_id']), str(device_attendance_log['timestamp'].timestamp()),
                    str(device_attendance_log['punch']), str(device_attendance_log['status']),
                    json.dumps(device_attendance_log, default=str)]))
            elif erpnext_status_code == 409:
                # سجل متكرر تم اكتشافه محليًا
                duplicate_count += 1
                duplicates_logger.info("\t".join(["تم تخطي سجل متكرر محليًا", str(device_attendance_log['uid']),
                    str(device_attendance_log['user_id']), str(device_attendance_log['timestamp'].timestamp()),
                    str(device_attendance_log['punch']), str(device_attendance_log['status']),
                    json.dumps(device_attendance_log, default=str)]))
                skipped_count += 1
            else:
                # التعامل مع حالات الخطأ الأخرى
                if "هذا الموظف لديه بالفعل سجل بنفس الطابع الزمني" in erpnext_message or DUPLICATE_EMPLOYEE_CHECKIN_ERROR_MESSAGE in erpnext_message:
                    # تكرار تم اكتشافه من قبل ERPNext
                    duplicate_count += 1
                    duplicates_logger.warning("\t".join(["تم تخطي سجل متكرر من ERPNext", str(device_attendance_log['uid']),
                        str(device_attendance_log['user_id']), str(device_attendance_log['timestamp'].timestamp()),
                        str(device_attendance_log['punch']), str(device_attendance_log['status']),
                        json.dumps(device_attendance_log, default=str)]))
                    skipped_count += 1
                elif "لم يتم العثور على موظف" in erpnext_message or EMPLOYEE_NOT_FOUND_ERROR_MESSAGE in erpnext_message:
                    # موظف غير موجود
                    not_found_count += 1
                    attendance_skipped_logger.warning("\t".join(["موظف غير موجود", str(device_attendance_log['uid']),
                        str(device_attendance_log['user_id']), str(device_attendance_log['timestamp'].timestamp()),
                        str(device_attendance_log['punch']), str(device_attendance_log['status']),
                        json.dumps(device_attendance_log, default=str)]))
                    skipped_count += 1
                else:
                    # أخطاء أخرى
                    attendance_failed_logger.error("\t".join([str(erpnext_status_code), str(device_attendance_log['uid']),
                        str(device_attendance_log['user_id']), str(device_attendance_log['timestamp'].timestamp()),
                        str(device_attendance_log['punch']), str(device_attendance_log['status']),
                        erpnext_message,
                        json.dumps(device_attendance_log, default=str)]))
                    
                    # تسجيل الخطأ في سجل الأخطاء الرئيسي مرة واحدة فقط
                    if not any(error in erpnext_message for error in allowlisted_errors):
                        error_logger.error(f"خطأ في API ERPNext: {erpnext_message}")
        except Exception as e:
            error_msg = str(e)
            if "هذا الموظف لديه بالفعل سجل بنفس الطابع الزمني" in error_msg or DUPLICATE_EMPLOYEE_CHECKIN_ERROR_MESSAGE in error_msg:
                duplicate_count += 1
                duplicates_logger.warning(f"استثناء: تم تخطي سجل متكرر - الموظف: {device_attendance_log['user_id']}")
                skipped_count += 1
            elif "لم يتم العثور على موظف" in error_msg or EMPLOYEE_NOT_FOUND_ERROR_MESSAGE in error_msg:
                not_found_count += 1
                attendance_skipped_logger.warning(f"استثناء: موظف غير موجود - {device_attendance_log['user_id']}")
                skipped_count += 1
            else:
                error_logger.error(f"استثناء غير متوقع: {error_msg}")
                skipped_count += 1
    
    # إضافة تقرير تفصيلي
    info_logger.info(f"""
    ===========================================
    تقرير المزامنة - الجهاز: {device['device_id']}
    ===========================================
    تمت معالجة: {processed_count}
    نجحت: {success_count}
    تم تخطيها: {skipped_count}
      - سجلات متكررة: {duplicate_count}
      - موظفين غير موجودين: {not_found_count}
      - أخطاء أخرى: {skipped_count - duplicate_count - not_found_count}
    ===========================================
    """)
    
    return True


def get_all_attendance_from_device(ip, port=4370, timeout=30, device_id=None, clear_from_device_on_fetch=False):
    zk = ZK(ip, port=port, timeout=timeout)
    conn = None
    attendances = []
    try:
        conn = zk.connect()
        x = conn.disable_device()
        info_logger.info("\t".join((ip, "Device Disable Attempted. Result:", str(x))))
        
        attendances = conn.get_attendance()
        info_logger.info("\t".join((ip, "Attendances Fetched:", str(len(attendances)))))
        
        # تصفية السجلات بناءً على نطاق تاريخي قابل للتهيئة
        # إذا لم تُضبط القيم في local_config.py، لن يتم تطبيق أي تصفية تاريخية
        start_date = getattr(config, 'DEVICE_FILTER_START_DATE', None)
        end_date = getattr(config, 'DEVICE_FILTER_END_DATE', None)
        
        if isinstance(start_date, str):
            # توقع صيغة YYYY-MM-DD
            try:
                start_date = datetime.datetime.strptime(start_date, "%Y-%m-%d")
            except:
                start_date = None
        if isinstance(end_date, str):
            try:
                end_date = datetime.datetime.strptime(end_date, "%Y-%m-%d")
                end_date = end_date.replace(hour=23, minute=59, second=59)
            except:
                end_date = None
        
        original_count = len(attendances)
        if start_date or end_date:
            filtered = []
            for a in attendances:
                ts = a.timestamp
                if start_date and ts < start_date:
                    continue
                if end_date and ts > end_date:
                    continue
                filtered.append(a)
            attendances = filtered
            info_logger.info(f"تم استبعاد {original_count - len(attendances)} سجل خارج النطاق الزمني")
        else:
            info_logger.info("لم يتم تطبيق أي تصفية زمنية على سجلات الجهاز")
        
        # ترتيب السجلات من الأحدث للأقدم (تنازليًا بناءً على الطابع الزمني)
        attendances.sort(key=lambda x: x.timestamp, reverse=True)
        
        if len(attendances) > 0:
            info_logger.info(f"أحدث سجل: {attendances[0].timestamp}, أقدم سجل: {attendances[-1].timestamp}")
        
        status.set(f'{device_id}_push_timestamp', None)
        status.set(f'{device_id}_pull_timestamp', str(datetime.datetime.now()))
        status.save()
        
        if len(attendances):
            # keeping a backup before clearing data incase the programs fails.
            # if everything goes well then this file is removed automatically at the end.
            dump_file_name = get_dump_file_name_and_directory(device_id, ip)
            with open(dump_file_name, 'w+') as f:
                f.write(json.dumps(list(map(lambda x: x.__dict__, attendances)), default=datetime.datetime.timestamp))
            if clear_from_device_on_fetch:
                x = conn.clear_attendance()
                info_logger.info("\t".join((ip, "Attendance Clear Attempted. Result:", str(x))))
        
        x = conn.enable_device()
        info_logger.info("\t".join((ip, "Device Enable Attempted. Result:", str(x))))
    except:
        error_logger.exception(str(ip)+' exception when fetching from device...')
        raise Exception('Device fetch failed.')
    finally:
        if conn:
            conn.disconnect()
    return list(map(lambda x: x.__dict__, attendances))


def send_to_erpnext(employee_field_value, timestamp, device_id=None, log_type=None):
    """
    Example: send_to_erpnext('12349',datetime.datetime.now(),'HO1','IN')
    يحاول تلقائيًا استخدام مسار الطريقة تحت hrms ثم erpnext،
    وإن لم تتوفر أي منهما يمكن تفعيل مسار احتياطي عبر Resource API.
    """
    # تخطي السجل إذا كان مكررًا محليًا
    if is_duplicate_entry(employee_field_value, timestamp, device_id, log_type):
        info_logger.info(f"تم تخطي سجل متكرر - الموظف: {employee_field_value}, الوقت: {timestamp}, نوع السجل: {log_type}")
        return 409, f"سجل متكرر - الموظف: {employee_field_value}, الوقت: {timestamp}, تم تخطيه محليًا"

    headers = {
        'Authorization': "token "+ config.ERPNEXT_API_KEY + ":" + config.ERPNEXT_API_SECRET,
        'Accept': 'application/json'
    }
    data = {
        'employee_field_value' : employee_field_value,
        'timestamp' : timestamp.__str__(),
        'device_id' : device_id,
        'log_type' : log_type
    }

    # ترتيب تفضيلي تلقائي بناءً على النسخة، مع تجربة كلا المسارين
    preferred = "hrms" if ERPNEXT_VERSION > 13 else "erpnext"
    endpoint_apps = [preferred, "erpnext" if preferred == "hrms" else "hrms"]

    last_error = None
    for endpoint_app in endpoint_apps:
        url = f"{config.ERPNEXT_URL}/api/method/{endpoint_app}.hr.doctype.employee_checkin.employee_checkin.add_log_based_on_employee_field"
        try:
            response = requests.request("POST", url, headers=headers, json=data)
        except Exception as e:
            last_error = str(e)
            continue

        if response.status_code == 200:
            try:
                return 200, json.loads(response._content)['message']['name']
            except:
                return 200, "Success"
        else:
            error_str = _safe_get_error_str(response)
            last_error = error_str
            # إذا كانت الطريقة غير موجودة على هذا المسار، جرّب المسار الآخر
            if response.status_code == 404 or ('Could not find method' in error_str) or ('Method Not Found' in error_str):
                continue

            # معالجة الأخطاء المعروفة، وإلا أعد الحالة الحالية
            if DUPLICATE_EMPLOYEE_CHECKIN_ERROR_MESSAGE in error_str or "هذا الموظف لديه بالفعل سجل بنفس الطابع الزمني" in error_str:
                info_logger.info(f"تم رفض سجل متكرر من ERPNext - الموظف: {employee_field_value}, الوقت: {timestamp}")
                return response.status_code, error_str
            elif EMPLOYEE_NOT_FOUND_ERROR_MESSAGE in error_str or "لم يتم العثور على موظف" in error_str:
                error_logger.error('\t'.join(['Error during ERPNext API Call.', str(employee_field_value), str(timestamp.timestamp()), str(device_id), str(log_type), error_str]))
                return response.status_code, error_str
            else:
                error_logger.error('\t'.join(['Error during ERPNext API Call.', str(employee_field_value), str(timestamp.timestamp()), str(device_id), str(log_type), error_str]))
                return response.status_code, error_str

    # مسار احتياطي: إنشاء سجل مباشرة عبر Resource API إذا فشل كلا المسارين
    try:
        if getattr(config, 'RESOURCE_FALLBACK_ENABLED', False):
            resource_url = f"{config.ERPNEXT_URL}/api/resource/Employee Checkin"
            resource_data = {
                getattr(config, 'RESOURCE_EMPLOYEE_FIELD', 'employee'): employee_field_value,
                getattr(config, 'RESOURCE_TIME_FIELD', 'time'): timestamp.__str__(),
                'log_type': log_type,
                'device_id': device_id
            }
            response = requests.request("POST", resource_url, headers=headers, json=resource_data)
            if response.status_code in (200, 201):
                try:
                    return response.status_code, json.loads(response._content).get('data', {}).get('name', 'Employee Checkin')
                except:
                    return response.status_code, 'Employee Checkin'
            else:
                error_str = _safe_get_error_str(response)
                error_logger.error('\t'.join(['Error during Resource API Call.', str(employee_field_value), str(timestamp.timestamp()), str(device_id), str(log_type), error_str]))
                return response.status_code, error_str
    except Exception as e:
        error_logger.error(f"Resource fallback failed: {e}")

    # إذا وصلنا هنا، فشلت جميع المحاولات
    return 500, last_error or 'Unknown error'

def update_shift_last_sync_timestamp(shift_type_device_mapping):
    """
    ### algo for updating the sync_current_timestamp
    - get a list of devices to check
    - check if all the devices have a non 'None' push_timestamp
        - check if the earliest of the pull timestamp is greater than sync_current_timestamp for each shift name
            - then update this min of pull timestamp to the shift

    """
    for shift_type_device_map in shift_type_device_mapping:
        all_devices_pushed = True
        pull_timestamp_array = []
        for device_id in shift_type_device_map['related_device_id']:
            if not status.get(f'{device_id}_push_timestamp'):
                all_devices_pushed = False
                break
            pull_timestamp_array.append(_safe_convert_date(status.get(f'{device_id}_pull_timestamp'), "%Y-%m-%d %H:%M:%S.%f"))
        if all_devices_pushed:
            min_pull_timestamp = min(pull_timestamp_array)
            if isinstance(shift_type_device_map['shift_type_name'], str): # for backward compatibility of config file
                shift_type_device_map['shift_type_name'] = [shift_type_device_map['shift_type_name']]
            for shift in shift_type_device_map['shift_type_name']:
                try:
                    sync_current_timestamp = _safe_convert_date(status.get(f'{shift}_sync_timestamp'), "%Y-%m-%d %H:%M:%S.%f")
                    if (sync_current_timestamp and min_pull_timestamp > sync_current_timestamp) or (min_pull_timestamp and not sync_current_timestamp):
                        response_code = send_shift_sync_to_erpnext(shift, min_pull_timestamp)
                        if response_code == 200:
                            status.set(f'{shift}_sync_timestamp', str(min_pull_timestamp))
                            status.save()
                except:
                    error_logger.exception('Exception in update_shift_last_sync_timestamp, for shift:'+shift)

def send_shift_sync_to_erpnext(shift_type_name, sync_timestamp):
    url = config.ERPNEXT_URL + "/api/resource/Shift Type/" + shift_type_name
    headers = {
        'Authorization': "token "+ config.ERPNEXT_API_KEY + ":" + config.ERPNEXT_API_SECRET,
        'Accept': 'application/json'
    }
    data = {
        "last_sync_of_checkin" : str(sync_timestamp)
    }
    try:
        response = requests.request("PUT", url, headers=headers, data=json.dumps(data))
        if response.status_code == 200:
            info_logger.info("\t".join(['Shift Type last_sync_of_checkin Updated', str(shift_type_name), str(sync_timestamp.timestamp())]))
        else:
            error_str = _safe_get_error_str(response)
            error_logger.error('\t'.join(['Error during ERPNext Shift Type API Call.', str(shift_type_name), str(sync_timestamp.timestamp()), error_str]))
        return response.status_code
    except:
        error_logger.exception("\t".join(['exception when updating last_sync_of_checkin in Shift Type', str(shift_type_name), str(sync_timestamp.timestamp())]))

def get_last_line_from_file(file):
    # concerns to address(may be much later):
        # how will last line lookup work with log rotation when a new file is created?
            #- will that new file be empty at any time? or will it have a partial line from the previous file?
    line = None
    if os.stat(file).st_size < 5000:
        # quick hack to handle files with one line
        with open(file, 'r') as f:
            for line in f:
                pass
    else:
        # optimized for large log files
        with open(file, 'rb') as f:
            f.seek(-2, os.SEEK_END)
            while f.read(1) != b'\n':
                f.seek(-2, os.SEEK_CUR)
            line = f.readline().decode()
    return line


def setup_logger(name, log_file, level=logging.INFO, formatter=None):

    if not formatter:
        formatter = logging.Formatter('%(asctime)s\t%(levelname)s\t%(message)s')

    handler = RotatingFileHandler(log_file, maxBytes=10000000, backupCount=50)
    handler.setFormatter(formatter)

    logger = logging.getLogger(name)
    logger.setLevel(level)
    if not logger.hasHandlers():
        logger.addHandler(handler)

    return logger

def get_dump_file_name_and_directory(device_id, device_ip):
    return config.LOGS_DIRECTORY + '/' + device_id + "_" + device_ip.replace('.', '_') + '_last_fetch_dump.json'

def _apply_function_to_key(obj, key, fn):
    obj[key] = fn(obj[key])
    return obj

def _safe_convert_date(datestring, pattern):
    try:
        return datetime.datetime.strptime(datestring, pattern)
    except:
        return None

def _safe_get_error_str(res):
    try:
        error_json = json.loads(res._content)
        if 'exc' in error_json: # this means traceback is available
            error_str = json.loads(error_json['exc'])[0]
        else:
            error_str = json.dumps(error_json)
    except:
        error_str = str(res.__dict__)
    return error_str

def update_old_timestamps(attendance_logs):
    """
    تحديث الطوابع الزمنية القديمة إلى التاريخ الحالي مع الحفاظ على نفس الوقت (الساعة والدقيقة والثانية)
    """
    current_year = datetime.datetime.now().year
    threshold_year = current_year - 1  # اعتبر أي طابع زمني أقدم من العام الماضي قديمًا
    
    for log in attendance_logs:
        timestamp = log.get('timestamp')
        if timestamp and timestamp.year < threshold_year:
            today = datetime.datetime.now()
            # نحافظ على نفس الوقت (الساعة والدقيقة والثانية) ولكن نحدث التاريخ (اليوم والشهر والسنة)
            updated_timestamp = today.replace(
                hour=timestamp.hour,
                minute=timestamp.minute,
                second=timestamp.second,
                microsecond=timestamp.microsecond
            )
            info_logger.info(f"تحديث الطابع الزمني من {timestamp} إلى {updated_timestamp}")
            log['timestamp'] = updated_timestamp
    
    return attendance_logs

def is_duplicate_entry(employee_field_value, timestamp, device_id=None, log_type=None):
    """
    تحقق مما إذا كان السجل موجودًا بالفعل في ERPNext
    يعتمد على مقارنة بيانات السجل الحالي مع آخر سجلات نجاح مسجلة
    
    Example: is_duplicate_entry('12349', datetime.datetime.now(), 'HO1', 'IN')
    """
    attendance_success_log_file = '_'.join(["attendance_success_log", device_id])
    log_file_path = '/'.join([config.LOGS_DIRECTORY, attendance_success_log_file])+'.log'
    
    # إذا لم يكن ملف السجل موجودًا، فهذا يعني أن السجل ليس مكررًا
    if not os.path.exists(log_file_path):
        return False
    
    # نقوم بفحص آخر 1000 سطر فقط من ملف السجل للتحقق من التكرار (لتحسين الأداء)
    last_lines = []
    try:
        with open(log_file_path, 'r') as f:
            lines = f.readlines()
            last_lines = lines[-1000:] if len(lines) > 1000 else lines
    except:
        # إذا حدثت مشكلة في قراءة الملف، نفترض عدم وجود تكرار
        return False
    
    # ننظر في كل سطر للتحقق من وجود سجل بنفس رقم الموظف والطابع الزمني
    # تنسيق السجل: status_code timestamp user_id punch_time punch status json_data
    timestamp_str = str(timestamp.timestamp())
    for line in last_lines:
        parts = line.strip().split("\t")
        if len(parts) < 4:
            continue
        
        # استخراج رقم الموظف والطابع الزمني من السجل
        record_employee_id = parts[2]  # User ID يوجد في الموضع الثالث
        record_timestamp = parts[3]    # Timestamp يوجد في الموضع الرابع
        
        # إذا وجدنا تطابق، نعتبر السجل مكررًا
        if record_employee_id == str(employee_field_value) and record_timestamp == timestamp_str:
            return True
    
    # إذا لم نجد تطابقًا، فالسجل ليس مكررًا
    return False

# setup logger and status
if not os.path.exists(config.LOGS_DIRECTORY):
    os.makedirs(config.LOGS_DIRECTORY)
error_logger = setup_logger('error_logger', '/'.join([config.LOGS_DIRECTORY, 'error.log']), logging.ERROR)
info_logger = setup_logger('info_logger', '/'.join([config.LOGS_DIRECTORY, 'logs.log']))
status = PickleDB('/'.join([config.LOGS_DIRECTORY, 'status.json']))

def infinite_loop(sleep_time=15):
    print("Service Running...")
    while True:
        try:
            main()
            time.sleep(sleep_time)
        except BaseException as e:
            print(e)

if __name__ == "__main__":
    infinite_loop()
