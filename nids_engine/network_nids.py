import logging
import os
import queue
import threading
import time
from collections import Counter
from typing import Dict, List, Set, Tuple

import requests
from scapy.all import IP, TCP, sniff

from firewall_manager import block_ip

# ==================== CẤU HÌNH HỆ THỐNG ====================
API_BASE = os.getenv("NIDS_API", "http://127.0.0.1:8000").rstrip("/")
TRAFFIC_API_URL = f"{API_BASE}/api/logs/traffic"
ALERT_API_URL = f"{API_BASE}/api/alerts/trigger"
CONFIG_API_URL = f"{API_BASE}/api/config/thresholds"
BLACKLIST_API_URL = f"{API_BASE}/api/blocked-ips"

DEFAULT_SYN_THRESHOLD = int(os.getenv("DEFAULT_SYN_THRESHOLD", "50"))
MONITOR_PORTS: Tuple[int, ...] = tuple(
    int(p.strip())
    for p in os.getenv("NIDS_MONITOR_PORTS", "25,110").split(",")
    if p.strip().isdigit()
) or (25, 110)

IGNORED_IPS: Set[str] = {"127.0.0.1", "::1"}
CONFIG_SYNC_INTERVAL = 10
COUNTER_TICK_SECONDS = 1
BLOCK_COOLDOWN_SECONDS = int(os.getenv("BLOCK_COOLDOWN_SECONDS", "30"))
REQUEST_TIMEOUT = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("network_nids")

# ==================== TRẠNG THÁI DÙNG CHUNG ====================
state_lock = threading.Lock()
current_config = {
    "syn_threshold": DEFAULT_SYN_THRESHOLD,
    "auto_block": True,  # đồng bộ từ giao diện (auto_block_enabled)
}

traffic_counter: Counter = Counter()
syn_counter: Counter = Counter()
recent_blocked_at: Dict[str, float] = {}

request_queue: queue.Queue = queue.Queue()
stop_event = threading.Event()


def enqueue_request(url: str, payload: dict) -> None:
    request_queue.put((url, payload))


def get_syn_threshold() -> int:
    with state_lock:
        return current_config["syn_threshold"]


def is_auto_block() -> bool:
    with state_lock:
        return current_config["auto_block"]


# ==================== ĐỒNG BỘ BACKEND ====================
def fetch_thresholds_loop() -> None:
    """Luồng nền định kỳ lấy cấu hình ngưỡng từ FastAPI (trang Cấu hình -> system_config)."""
    session = requests.Session()
    while not stop_event.is_set():
        try:
            resp = session.get(CONFIG_API_URL, timeout=REQUEST_TIMEOUT)
            if resp.ok:
                body = resp.json()
                data = (
                    body.get("data")
                    if isinstance(body, dict) and isinstance(body.get("data"), dict)
                    else body
                )
                if isinstance(data, dict):
                    syn_raw = data.get("syn_packets_per_second")
                    auto_raw = data.get("auto_block_enabled")
                    with state_lock:
                        if syn_raw is not None:
                            current_config["syn_threshold"] = max(1, int(syn_raw))
                        if auto_raw is not None:
                            current_config["auto_block"] = bool(int(auto_raw))
        except Exception as exc:
            logger.debug("Chưa đồng bộ được cấu hình ngưỡng từ Backend: %s", exc)

        stop_event.wait(CONFIG_SYNC_INTERVAL)
    session.close()


def background_request_worker() -> None:
    """Luồng nền gửi bất đồng bộ traffic, alert và blacklist tới Backend — vòng đếm
    gói tin KHÔNG bao giờ phải chờ mạng/Backend."""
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
def enforce_syn_flood_block(ip_src: str, dport: int, syn_count: int) -> None:
    """Chặn IP ngay trên Windows Firewall và đồng bộ alert + blacklist sang Backend."""
    now = time.time()
    with state_lock:
        last_block = recent_blocked_at.get(ip_src, 0.0)
        if now - last_block < BLOCK_COOLDOWN_SECONDS:
            logger.info(
                "[COOLDOWN] IP %s vừa bị xử lý gần đây (%d SYN/s tới port %d), bỏ qua chặn trùng.",
                ip_src, syn_count, dport,
            )
            return
        recent_blocked_at[ip_src] = now

    logger.critical("[SYN FLOOD] IP %s gửi %d gói SYN/s tới cổng %d", ip_src, syn_count, dport)

    auto_block = is_auto_block()
    if auto_block:
        firewall_ok = False
        try:
            firewall_ok = bool(block_ip(ip_src))
        except Exception as exc:
            logger.error("[FIREWALL ERROR] Lỗi khi gọi block_ip(%s): %s", ip_src, exc)

        if firewall_ok:
            logger.info("[FIREWALL] Đã chặn IP %s trên Windows Defender Firewall.", ip_src)
        else:
            logger.warning("[FIREWALL] Không thể chặn IP %s (kiểm tra quyền Administrator).", ip_src)
    else:
        logger.info("[MONITOR ONLY] Tự động chặn đang TẮT trên giao diện, chỉ ghi cảnh báo cho %s.", ip_src)

    alert_payload = {
        "ip_source": ip_src,
        "attack_type": "SYN Flood",
        "severity": "high",
        "threshold_value": syn_count,
    }
    enqueue_request(ALERT_API_URL, alert_payload)

    if auto_block:
        # Tiền tố [AUTO] -> backend tự gỡ chặn sau block_duration_seconds (xem blocked_ips.expire_auto_blocks)
        blacklist_payload = {
            "ip_address": ip_src,
            "reason": f"[AUTO] SYN Flood tới cổng {dport} ({syn_count} SYN/s)",
        }
        enqueue_request(BLACKLIST_API_URL, blacklist_payload)


# ==================== XỬ LÝ GÓI TIN & ĐỊNH KỲ ====================
def packet_callback(packet) -> None:
    """Đếm lưu lượng TCP và cờ SYN (0x02) hướng tới các cổng Mail được giám sát.
    Chỉ lock + tăng Counter — không có bất kỳ I/O mạng nào ở đây."""
    if not (packet.haslayer(IP) and packet.haslayer(TCP)):
        return

    ip_src = packet[IP].src
    if ip_src in IGNORED_IPS:
        return

    dport = int(packet[TCP].dport)
    if dport not in MONITOR_PORTS:
        return

    tcp_flags = int(packet[TCP].flags)
    is_syn = bool(tcp_flags & 0x02)

    with state_lock:
        traffic_counter[(ip_src, dport)] += 1
        if is_syn:
            syn_counter[(ip_src, dport)] += 1


def reset_counter_periodic() -> None:
    """Định kỳ mỗi giây: lấy snapshot + reset Counter, enqueue traffic lên Backend,
    và kiểm tra ngưỡng SYN Flood (đọc ngưỡng mới nhất từ cấu hình giao diện)."""
    while not stop_event.is_set():
        stop_event.wait(COUNTER_TICK_SECONDS)
        if stop_event.is_set():
            break

        syn_threshold = get_syn_threshold()

        with state_lock:
            current_traffic: List[Tuple[Tuple[str, int], int]] = list(traffic_counter.items())
            current_syn: List[Tuple[Tuple[str, int], int]] = list(syn_counter.items())
            traffic_counter.clear()
            syn_counter.clear()

        for (ip, port), count in current_traffic:
            traffic_payload = {
                "ip_source": ip,
                "protocol": "TCP",
                "packet_count": count,
                "port_target": port,  # port thực tế, không hardcode
            }
            enqueue_request(TRAFFIC_API_URL, traffic_payload)

        for (ip, port), syn_count in current_syn:
            if syn_count > syn_threshold:
                enforce_syn_flood_block(ip, port, syn_count)


def build_bpf_filter(ports: Tuple[int, ...]) -> str:
    return " or ".join(f"tcp dst port {port}" for port in ports)


def start_network_sniff() -> None:
    """Khởi chạy các luồng nền và bắt gói tin mạng thời gian thực bằng Scapy."""
    bpf_filter = build_bpf_filter(MONITOR_PORTS)
    logger.info("Network-based NIDS đang lắng nghe cổng %s (BPF: %s)", MONITOR_PORTS, bpf_filter)
    logger.info("Backend API Base: %s", API_BASE)

    threads = [
        threading.Thread(target=fetch_thresholds_loop, name="ThresholdSync", daemon=True),
        threading.Thread(target=background_request_worker, name="BackendSender", daemon=True),
        threading.Thread(target=reset_counter_periodic, name="CounterTicker", daemon=True),
    ]
    for t in threads:
        t.start()

    try:
        sniff(
            filter=bpf_filter,
            prn=packet_callback,
            store=0,
            stop_filter=lambda _pkt: stop_event.is_set(),
        )
    except KeyboardInterrupt:
        logger.info("Đang dừng Network-based NIDS...")
    finally:
        stop_event.set()


if __name__ == "__main__":
    start_network_sniff()
