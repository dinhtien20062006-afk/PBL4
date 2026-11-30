import time
import os
import re
import queue
import requests
import threading
from collections import defaultdict
from watchdog.observers.polling import PollingObserver as Observer  # Ổn định trên Windows
from watchdog.events import FileSystemEventHandler

# Import module tường lửa Zero-Trust
from firewall_manager import block_ip

# ==================== CẤU HÌNH HỆ THỐNG ====================
BACKEND_BASE_URL = os.getenv("NIDS_API_BASE", "http://192.168.64.137:8000").rstrip("/")
BACKEND_ALERT_URL = f"{BACKEND_BASE_URL}/api/alerts/trigger"
BACKEND_CONFIG_URL = f"{BACKEND_BASE_URL}/api/config/thresholds"
BACKEND_BLOCK_URL = f"{BACKEND_BASE_URL}/api/blacklist"  # Endpoint đồng bộ danh sách IP bị chặn lên Database Backend

# Ngưỡng mặc định dự phòng (chỉ dùng nếu chưa kết nối được Backend)
DEFAULT_AUTH_THRESHOLD = 25
DEFAULT_SPAM_THRESHOLD = 25

# Bộ nhớ lưu ngưỡng hiện tại (được cập nhật động từ Backend)
current_thresholds = {
    "auth_fail_threshold": DEFAULT_AUTH_THRESHOLD,
    "spam_fail_threshold": DEFAULT_SPAM_THRESHOLD
}

# Bộ nhớ tạm theo dõi vi phạm theo cơ chế Sliding Window: { ip: [timestamp1, timestamp2, ...] }
auth_violations = defaultdict(list)
spam_violations = defaultdict(list)         # Dành cho lỗi 550 (Directory Harvest Attack)
mail_from_violations = defaultdict(list)     # Dành cho tần suất lệnh MAIL FROM (Spam Mail tổng thể)

# Hàng đợi bất đồng bộ (Async Queue) để gửi HTTP Request ngầm báo động và đồng bộ IP sang Backend
request_queue = queue.Queue()

def fetch_thresholds_periodically():
    """Luồng ngầm định kỳ gọi API lấy cấu hình ngưỡng từ Backend FastAPI của Giàu"""
    global current_thresholds
    while True:
        try:
            response = requests.get(BACKEND_CONFIG_URL, timeout=3)
            if response.ok:
                data = response.json().get("data", {})
                auth_val = data.get("auth_fail_threshold") or data.get("AUTH_FAIL_THRESHOLD")
                spam_val = data.get("spam_fail_threshold") or data.get("SPAM_FAIL_THRESHOLD")
                
                if auth_val is not None:
                    current_thresholds["auth_fail_threshold"] = int(auth_val)
                if spam_val is not None:
                    current_thresholds["spam_fail_threshold"] = int(spam_val)
        except Exception:
            # Nếu chưa kết nối được Backend, tiếp tục dùng ngưỡng hiện tại
            pass
        time.sleep(10)  # Đồng bộ mỗi 10 giây

# Khởi chạy luồng đồng bộ ngưỡng động
t_config = threading.Thread(target=fetch_thresholds_periodically, daemon=True)
t_config.start()

def background_request_worker():
    """Luồng ngầm liên tục xử lý các request gửi cảnh báo và đồng bộ IP sang Backend"""
    while True:
        url, payload = request_queue.get()
        try:
            response = requests.post(url, json=payload, timeout=3)
            if response.ok:
                print(f"[🔥 API SYNC] Đã đẩy dữ liệu thành công tới {url} | Payload: {payload}")
            else:
                print(f"[-] Backend từ chối request tới {url} ({response.status_code}): {response.text}")
        except requests.RequestException as e:
            print(f"[-] Không thể kết nối tới Backend ({url}): {e}")
        finally:
            request_queue.task_done()

# Khởi chạy luồng worker gửi request ngầm
t_worker = threading.Thread(target=background_request_worker, daemon=True)
t_worker.start()

def clean_old_timestamps(violation_list):
    """Xóa các mốc thời gian quá 1 phút (60 giây) để tính tần suất theo cơ chế Sliding Window[cite: 1]"""
    now = time.time()
    return [t for t in violation_list if now - t <= 60]

def trigger_alert_and_block(ip_source, attack_type, total_faults):
    """Thực thi Zero-Trust: Khóa IP trên Windows Firewall trước, sau đó đẩy cảnh báo và đồng bộ danh sách IP bị chặn sang Backend"""
    print(f"\n[🛡️ ZERO-TRUST ENFORCER] Phát hiện tấn công từ IP: {ip_source} ({attack_type})!")
    print(f"[🛡️ ENFORCER] Đang tự động kích hoạt tường lửa cô lập IP tại Windows Defender Firewall...")
    
    # 1. Gọi module Firewall để khóa cứng IP tức thời tại tầng hệ điều hành
    firewall_success = block_ip(ip_source)
    if firewall_success:
        print(f"[+ SUCCESS] IP {ip_source} đã bị chặn vĩnh viễn/tạm thời tại Windows Firewall (Rule Blacklist)[cite: 2].")
    else:
        print(f"[-] Cảnh báo: Không thể khóa IP {ip_source} trên Windows Firewall (Hãy kiểm tra quyền Administrator).")

    # 2. Chuẩn bị payload báo động gửi sang Backend (/api/alerts/trigger)
    alert_payload = {
        "ip_source": ip_source,
        "attack_type": attack_type,
        "severity": "high",
        "threshold_value": total_faults
    }
    request_queue.put((BACKEND_ALERT_URL, alert_payload))

    # 3. Chuẩn bị payload đồng bộ danh sách IP bị chặn vào cơ sở dữ liệu Backend (/api/blacklist)
    blacklist_payload = {
        "ip_address": ip_source,
        "reason_blocked": f"{attack_type} (Vượt ngưỡng: {total_faults})",
        "status_active": 1
    }
    request_queue.put((BACKEND_BLOCK_URL, blacklist_payload))

def parse_hmail_log_line(line_clean):
    """Phân tích cú pháp dòng log hMailServer, kiểm tra ngưỡng động và kích hoạt Zero-Trust[cite: 1]"""
    now = time.time()
    
    # Biểu thức Regex bóc tách cấu trúc log chuẩn Extended của hMailServer[cite: 1]
    log_pattern = r'^"([^"]+)"\s+\d+\s+\d+\s+"([^"]+)"\s+"([^"]+)"\s+"([^"]+)"'
    match = re.match(log_pattern, line_clean)
    
    if match:
        protocol, log_time, ip_source, log_message = match.groups()
        
        # Bỏ qua các kết nối từ vòng lặp nội bộ
        if ip_source in ["127.0.0.1", "::1"]:
            return

        # Lấy ngưỡng hiện tại từ bộ nhớ (được cập nhật động từ API Backend)
        auth_threshold = current_thresholds["auth_fail_threshold"]
        spam_threshold = current_thresholds["spam_fail_threshold"]

        # KỊCH BẢN 1: Phát hiện Brute-force mật khẩu (POP3D hoặc SMTPI)[cite: 1, 2]
        if "Invalid user name or password" in log_message or "Authentication failed" in log_message:
            auth_violations[ip_source] = clean_old_timestamps(auth_violations[ip_source])
            auth_violations[ip_source].append(now)
            
            total_faults = len(auth_violations[ip_source])
            print(f"[⚠️ WARNING] IP {ip_source} đăng nhập lỗi lần {total_faults}/60s (Ngưỡng hiện tại: {auth_threshold})")
            
            if total_faults > auth_threshold:
                print(f"[🚨 CRITICAL] IP {ip_source} VƯỢT NGƯỠNG BRUTE-FORCE MẬT KHẨU!")
                trigger_alert_and_block(ip_source, "Brute-force Mật khẩu", total_faults)
                auth_violations[ip_source].clear()

        # KỊCH BẢN 2A: Phát hiện Spam Mail thông qua tần suất lệnh MAIL FROM (SMTP Abuse / Flood)[cite: 1, 2]
        elif "MAIL FROM" in log_message.upper():
            mail_from_violations[ip_source] = clean_old_timestamps(mail_from_violations[ip_source])
            mail_from_violations[ip_source].append(now)
            
            total_mail_from = len(mail_from_violations[ip_source])
            print(f"[⚠️ WARNING] IP {ip_source} gửi yêu cầu MAIL FROM lần {total_mail_from}/60s (Ngưỡng hiện tại: {spam_threshold})")
            
            if total_mail_from > spam_threshold:
                print(f"[🚨 CRITICAL] IP {ip_source} VƯỢT NGƯỠNG SPAM MAIL (Tần suất MAIL FROM quá cao)!")
                trigger_alert_and_block(ip_source, "Spam Mail (SMTP Abuse - MAIL FROM)", total_mail_from)
                mail_from_violations[ip_source].clear()

        # KỊCH BẢN 2B: Phát hiện Directory Harvest Attack thông qua mã lỗi 550[cite: 1, 2]
        elif "550 Unknown user" in log_message or "550 User unknown" in log_message:
            spam_violations[ip_source] = clean_old_timestamps(spam_violations[ip_source])
            spam_violations[ip_source].append(now)
            
            total_spam_faults = len(spam_violations[ip_source])
            print(f"[⚠️ WARNING] IP {ip_source} kích hoạt mã lỗi 550 lần {total_spam_faults}/60s (Ngưỡng hiện tại: {spam_threshold})")
            
            if total_spam_faults > spam_threshold:
                print(f"[🚨 CRITICAL] IP {ip_source} VƯỢT NGƯỠNG DIRECTORY HARVEST ATTACK (Mã lỗi 550)!")
                trigger_alert_and_block(ip_source, "Spam Mail (Directory Harvest Attack)", total_spam_faults)
                spam_violations[ip_source].clear()


class MailLogHandler(FileSystemEventHandler):
    def __init__(self, log_dir):
        self.log_dir = log_dir
        self.file_positions = {}  # Lưu vị trí con trỏ file cuối cùng đã đọc

    def on_modified(self, event):
        # Chỉ xử lý file có phần mở rộng .log
        if not event.is_directory and event.src_path.endswith('.log'):
            self.read_new_lines(event.src_path)

    def read_new_lines(self, file_path):
        """Đọc các dòng văn bản mới xuất hiện theo thời gian thực (Real-time Tail)[cite: 1]"""
        try:
            if file_path not in self.file_positions:
                self.file_positions[file_path] = os.path.getsize(file_path)
                return

            current_size = os.path.getsize(file_path)
            
            # Nếu file bị reset hoặc xóa nội dung
            if current_size < self.file_positions[file_path]:
                self.file_positions[file_path] = 0

            if current_size == self.file_positions[file_path]:
                return

            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                f.seek(self.file_positions[file_path])
                lines = f.readlines()
                self.file_positions[file_path] = f.tell()

            for line in lines:
                line_clean = line.strip()
                if line_clean:
                    parse_hmail_log_line(line_clean)
                    
        except Exception as e:
            print(f"[-] Lỗi đọc file log: {e}")


def start_host_nids():
    path_to_watch = r"C:\Program Files (x86)\hMailServer\Logs"
    if not os.path.exists(path_to_watch):
        print(f"[-] Thư mục log không tồn tại: {path_to_watch}. Hãy kiểm tra lại đường dẫn hMailServer!")
        return

    print(f"[*] Module Host-based NIDS đang giám sát thư mục: {path_to_watch}")
    print(f"[*] Đã thiết lập kết nối đồng bộ ngưỡng động từ Backend FastAPI.")
    print(f"[*] Cơ chế Zero-Trust Enforcer đã sẵn sàng.")
    
    event_handler = MailLogHandler(path_to_watch)
    
    # Sử dụng PollingObserver để đảm bảo bắt sự kiện ổn định trên Windows[cite: 1]
    observer = Observer()
    observer.schedule(event_handler, path=path_to_watch, recursive=False)
    observer.start()
    
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
        observer.join()

if __name__ == "__main__":
    start_host_nids()
