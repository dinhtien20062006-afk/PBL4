import logging
import os
import queue
import re
import threading
import time
from collections import defaultdict
from typing import Dict, List, Tuple

import requests
from watchdog.events import FileSystemEventHandler
from watchdog.observers.polling import PollingObserver

from firewall_manager import block_ip

# ==================== CẤU HÌNH HỆ THỐNG ====================
BACKEND_BASE_URL = os.getenv("NIDS_API_BASE", "http://127.0.0.1:8000").rstrip("/")
BACKEND_ALERT_URL = f"{BACKEND_BASE_URL}/api/alerts/trigger"
BACKEND_CONFIG_URL = f"{BACKEND_BASE_URL}/api/config/thresholds"
BACKEND_BLOCK_URL = f"{BACKEND_BASE_URL}/api/blocked-ips"
BACKEND_TRAFFIC_URL = f"{BACKEND_BASE_URL}/api/logs/traffic"

HMAIL_LOG_DIR = os.getenv("HMAIL_LOG_DIR", r"C:\Program Files (x86)\hMailServer\Logs")

DEFAULT_AUTH_THRESHOLD = int(os.getenv("DEFAULT_AUTH_THRESHOLD", "25"))
DEFAULT_SPAM_THRESHOLD = int(os.getenv("DEFAULT_SPAM_THRESHOLD", "25"))

# Network-NIDS đã đếm lưu lượng cổng 25/110 -> mặc định tắt ở đây để biểu đồ không bị đếm đôi.
HOST_TRAFFIC_ENABLED = os.getenv("HOST_TRAFFIC_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}

WINDOW_SECONDS = 60
CONFIG_SYNC_INTERVAL = 10
TRAFFIC_FLUSH_INTERVAL = 2
BLOCK_COOLDOWN_SECONDS = 30
REQUEST_TIMEOUT = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("host_nids")

# ==================== TRẠNG THÁI DÙNG CHUNG ====================
state_lock = threading.Lock()
current_thresholds = {
    "auth_fail_threshold": DEFAULT_AUTH_THRESHOLD,
    "spam_fail_threshold": DEFAULT_SPAM_THRESHOLD,
    "auto_block": True,
}

auth_violations: Dict[str, List[float]] = defaultdict(list)
spam_violations: Dict[str, List[float]] = defaultdict(list)
mail_from_violations: Dict[str, List[float]] = defaultdict(list)
recent_blocked_at: Dict[str, float] = {}

# Đếm sự kiện/lưu lượng ở tầng ứng dụng theo (ip_source, port_target) để đẩy lên /api/logs/traffic
traffic_counters: Dict[Tuple[str, int], int] = defaultdict(int)

request_queue: queue.Queue = queue.Queue()
stop_event = threading.Event()


def infer_port_from_protocol(protocol: str, log_message: str) -> int:
    """Suy ra port dịch vụ Mail phổ biến từ protocol hoặc nội dung log."""
    proto = protocol.upper()
    msg_upper = log_message.upper()
    if "POP3" in proto:
        return 995 if "SSL" in proto or "TLS" in proto else 110
    if "IMAP" in proto:
        return 993 if "SSL" in proto or "TLS" in proto else 143
    if "SMTP" in proto:
        if "587" in msg_upper:
            return 587
        if "465" in msg_upper or "SSL" in proto or "TLS" in proto:
            return 465
        return 25
    return 25


def clean_old_timestamps(timestamps: List[float], now: float) -> List[float]:
    """Giữ các mốc thời gian trong cửa sổ trượt WINDOW_SECONDS (60s)."""
    return [t for t in timestamps if now - t <= WINDOW_SECONDS]


def get_thresholds_snapshot() -> Tuple[int, int]:
    with state_lock:
        return (
            current_thresholds["auth_fail_threshold"],
            current_thresholds["spam_fail_threshold"],
        )


def enqueue_request(url: str, payload: dict) -> None:
    request_queue.put((url, payload))


# ==================== ĐỒNG BỘ BACKEND ====================
def fetch_thresholds_loop() -> None:
    """Luồng nền định kỳ lấy cấu hình ngưỡng từ FastAPI."""
    session = requests.Session()
    while not stop_event.is_set():
        try:
            resp = session.get(BACKEND_CONFIG_URL, timeout=REQUEST_TIMEOUT)
            if resp.ok:
                body = resp.json()
                data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
                if isinstance(data, dict):
                    # Khoá do trang "Cấu hình" của giao diện lưu (bảng system_config)
                    auth_raw = data.get("brute_force_attempts")
                    spam_raw = data.get("spam_per_minute")
                    auto_raw = data.get("auto_block_enabled")

                    with state_lock:
                        if auth_raw is not None:
                            current_thresholds["auth_fail_threshold"] = max(1, int(auth_raw))
                        if spam_raw is not None:
                            current_thresholds["spam_fail_threshold"] = max(1, int(spam_raw))
                        if auto_raw is not None:
                            current_thresholds["auto_block"] = bool(int(auto_raw))
        except Exception as exc:
            logger.debug("Chưa đồng bộ được thresholds từ Backend: %s", exc)

        stop_event.wait(CONFIG_SYNC_INTERVAL)
    session.close()


def flush_traffic_loop() -> None:
    """Luồng nền gom lưu lượng theo chu kỳ và đẩy tới POST /api/logs/traffic."""
    while not stop_event.is_set():
        stop_event.wait(TRAFFIC_FLUSH_INTERVAL)
        with state_lock:
            if not traffic_counters:
                continue
            batch = dict(traffic_counters)
            traffic_counters.clear()

        for (ip_source, port_target), packet_count in batch.items():
            payload = {
                "ip_source": ip_source,
                "port_target": port_target,
                "packet_count": packet_count,
            }
            enqueue_request(BACKEND_TRAFFIC_URL, payload)


def background_request_worker() -> None:
    """Luồng nền gửi bất đồng bộ alert, blacklist và traffic log tới Backend."""
    session = requests.Session()
    while not stop_event.is_set():
        try:
            url, payload = request_queue.get(timeout=0.5)
        except queue.Empty:
            continue

        try:
            resp = session.post(url, json=payload, timeout=REQUEST_TIMEOUT)
            if resp.ok:
                logger.info("[API SYNC] %s -> %s", url, payload)
            else:
                logger.warning(
                    "[API REJECT] %s (HTTP %s): %s",
                    url,
                    resp.status_code,
                    resp.text.strip(),
                )
        except requests.RequestException as exc:
            logger.warning("[API ERROR] Không thể gửi tới %s: %s", url, exc)
        finally:
            request_queue.task_done()
    session.close()


# ==================== ZERO-TRUST ENFORCER ====================
def trigger_alert_and_block(ip_source: str, attack_type: str, total_faults: int) -> None:
    """Chặn IP ngay trên Windows Firewall rồi đẩy cảnh báo & blacklist sang Backend."""
    now = time.time()
    with state_lock:
        last_block = recent_blocked_at.get(ip_source, 0.0)
        if now - last_block < BLOCK_COOLDOWN_SECONDS:
            logger.info("[COOLDOWN] IP %s vừa được xử lý gần đây, bỏ qua chặn trùng.", ip_source)
            return
        recent_blocked_at[ip_source] = now

    logger.critical("[ZERO-TRUST] Phát hiện %s từ IP %s (số lần: %d)", attack_type, ip_source, total_faults)

    with state_lock:
        auto_block = current_thresholds["auto_block"]

    if auto_block:
        firewall_ok = False
        try:
            firewall_ok = bool(block_ip(ip_source))
        except Exception as exc:
            logger.error("[FIREWALL ERROR] Lỗi khi gọi block_ip(%s): %s", ip_source, exc)

        if firewall_ok:
            logger.info("[FIREWALL] Đã chặn IP %s trên Windows Defender Firewall.", ip_source)
        else:
            logger.warning("[FIREWALL] Không thể chặn IP %s (kiểm tra quyền Administrator hoặc Rule).", ip_source)
    else:
        logger.info("[MONITOR ONLY] Tự động chặn đang TẮT trên giao diện, chỉ ghi cảnh báo cho %s.", ip_source)

    alert_payload = {
        "ip_source": ip_source,
        "attack_type": attack_type,
        "severity": "high",
        "threshold_value": total_faults,
    }
    enqueue_request(BACKEND_ALERT_URL, alert_payload)

    if auto_block:
        blacklist_payload = {
            "ip_address": ip_source,
            "reason": f"[AUTO] {attack_type} (Vượt ngưỡng: {total_faults})",
        }
        enqueue_request(BACKEND_BLOCK_URL, blacklist_payload)


# ==================== LOG PARSER ====================
LOG_LINE_REGEX = re.compile(r'^"([^"]+)"\s+\d+\s+\d+\s+"([^"]+)"\s+"([^"]+)"\s+"([^"]+)"')
AUTH_ERROR_PATTERNS = ("invalid user name or password", "invalid username or password", "authentication failed")
SPAM_550_PATTERNS = ("550 unknown user", "550 user unknown")


def record_violation(
    store: Dict[str, List[float]],
    ip_source: str,
    threshold: int,
    label: str,
    attack_type: str,
    now: float,
) -> None:
    with state_lock:
        cleaned = clean_old_timestamps(store[ip_source], now)
        cleaned.append(now)
        store[ip_source] = cleaned
        count = len(cleaned)

        logger.warning(
            "[%s] IP %s: %d/%ds (Ngưỡng: %d)",
            label,
            ip_source,
            count,
            WINDOW_SECONDS,
            threshold,
        )

        if count > threshold:
            store[ip_source].clear()
            should_trigger = True
        else:
            should_trigger = False

    if should_trigger:
        trigger_alert_and_block(ip_source, attack_type, count)


def parse_hmail_log_line(line_clean: str) -> None:
    """Phân tích dòng log hMailServer, ghi nhận lưu lượng và kiểm tra ngưỡng tấn công."""
    match = LOG_LINE_REGEX.match(line_clean)
    if not match:
        return

    protocol, _log_time, ip_source, log_message = match.groups()
    ip_source = ip_source.strip()
    if ip_source in ("127.0.0.1", "::1", ""):
        return

    now = time.time()
    port_target = infer_port_from_protocol(protocol, log_message)

    if HOST_TRAFFIC_ENABLED:
        with state_lock:
            traffic_counters[(ip_source, port_target)] += 1

    auth_threshold, spam_threshold = get_thresholds_snapshot()
    msg_lower = log_message.lower()

    if any(pat in msg_lower for pat in AUTH_ERROR_PATTERNS):
        record_violation(
            store=auth_violations,
            ip_source=ip_source,
            threshold=auth_threshold,
            label="AUTH FAIL",
            attack_type="Brute-force Mật khẩu",
            now=now,
        )
    elif "mail from" in msg_lower:
        record_violation(
            store=mail_from_violations,
            ip_source=ip_source,
            threshold=spam_threshold,
            label="MAIL FROM",
            attack_type="Spam Mail (SMTP Abuse - MAIL FROM)",
            now=now,
        )
    elif any(pat in msg_lower for pat in SPAM_550_PATTERNS):
        record_violation(
            store=spam_violations,
            ip_source=ip_source,
            threshold=spam_threshold,
            label="550 HARVEST",
            attack_type="Spam Mail (Directory Harvest Attack)",
            now=now,
        )


# ==================== FILE WATCHER ====================
class MailLogHandler(FileSystemEventHandler):
    def __init__(self) -> None:
        self.file_positions: Dict[str, int] = {}
        self.io_lock = threading.Lock()

    def on_modified(self, event) -> None:
        if not event.is_directory and event.src_path.lower().endswith(".log"):
            self.read_new_lines(event.src_path)

    def on_created(self, event) -> None:
        if not event.is_directory and event.src_path.lower().endswith(".log"):
            with self.io_lock:
                self.file_positions[event.src_path] = 0
            self.read_new_lines(event.src_path)

    def read_new_lines(self, file_path: str) -> None:
        try:
            with self.io_lock:
                if not os.path.exists(file_path):
                    return

                current_size = os.path.getsize(file_path)
                if file_path not in self.file_positions:
                    # Bắt đầu đọc từ cuối file hiện tại để tránh quét lại log cũ quá dài
                    self.file_positions[file_path] = current_size
                    return

                last_pos = self.file_positions[file_path]
                if current_size < last_pos:
                    # File log bị xoay vòng (rotate) hoặc reset
                    last_pos = 0

                if current_size == last_pos:
                    return

                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    f.seek(last_pos)
                    lines = f.readlines()
                    self.file_positions[file_path] = f.tell()

            for line in lines:
                cleaned = line.strip()
                if cleaned:
                    parse_hmail_log_line(cleaned)
        except Exception as exc:
            logger.error("Lỗi khi đọc file log '%s': %s", file_path, exc)


def start_host_nids() -> None:
    if not os.path.isdir(HMAIL_LOG_DIR):
        logger.error("Thư mục log hMailServer không tồn tại: %s", HMAIL_LOG_DIR)
        return

    threads = [
        threading.Thread(target=fetch_thresholds_loop, name="ThresholdSync", daemon=True),
        threading.Thread(target=flush_traffic_loop, name="TrafficFlush", daemon=True),
        threading.Thread(target=background_request_worker, name="BackendSender", daemon=True),
    ]
    for t in threads:
        t.start()

    logger.info("Host-based NIDS đang giám sát: %s", HMAIL_LOG_DIR)
    logger.info("Backend API Base: %s", BACKEND_BASE_URL)

    event_handler = MailLogHandler()
    observer = PollingObserver(timeout=1.0)
    observer.schedule(event_handler, path=HMAIL_LOG_DIR, recursive=False)
    observer.start()

    try:
        while not stop_event.is_set():
            time.sleep(1)
    except KeyboardInterrupt:
        logger.info("Đang dừng Host-based NIDS...")
    finally:
        stop_event.set()
        observer.stop()
        observer.join(timeout=3)


if __name__ == "__main__":
    start_host_nids()
