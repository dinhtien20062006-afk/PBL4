import os
import socket
import threading
import time
from collections import Counter
from queue import Queue
from typing import Set

import requests
from scapy.all import IP, TCP, sniff

# Import module tường lửa Zero-Trust (Tiên)
from firewall_manager import block_ip

# ==================== CẤU HÌNH HỆ THỐNG ====================
API_BASE = os.getenv("NIDS_API_BASE", "http://192.168.31.137:8000").rstrip("/")
TRAFFIC_API_URL = f"{API_BASE}/api/logs/traffic"
ALERT_API_URL = f"{API_BASE}/api/alerts/trigger"
CONFIG_API_URL = f"{API_BASE}/api/config/thresholds"

MONITORED_PORTS = {25, 110}
DEFAULT_SYN_THRESHOLD = 50
ALERT_COOLDOWN_SECONDS = 15  # Tránh spam lặp lại cùng 1 IP trong 15s khi Npcap đang xả buffer

# ==================== TRẠNG THÁI & BỘ ĐỆM AN TOÀN ====================
current_config = {"syn_threshold": DEFAULT_SYN_THRESHOLD}

traffic_counter = Counter()
syn_counter = Counter()
counter_lock = threading.Lock()

# Hàng đợi gửi API nền (giúp vòng lặp đếm 1 giây không bao giờ bị trễ bởi HTTP timeout)
api_queue: Queue = Queue(maxsize=1000)

# Bộ nhớ lưu thời điểm chặn gần nhất của từng IP: {ip: timestamp}
recently_blocked_ips: dict[str, float] = {}

def _config_sync_worker():
    """Luồng ngầm đồng bộ ngưỡng SYN Flood động từ Backend FastAPI mỗi 10 giây"""
    while True:
        try:
            response = requests.get(CONFIG_API_URL, timeout=2)
            if response.ok:
                payload = response.json()
                data = payload.get("data", payload) if isinstance(payload, dict) else {}
                syn_val = data.get("syn_threshold") or data.get("SYN_THRESHOLD")
                if syn_val is not None and int(syn_val) > 0:
                    current_config["syn_threshold"] = int(syn_val)
        except Exception:
            pass
        time.sleep(10)


def _api_dispatcher_worker():
    """Luồng ngầm chuyên gửi HTTP POST sang Backend, tách biệt hoàn toàn khỏi luồng đếm gói tin"""
    session = requests.Session()
    while True:
        endpoint, payload, log_label = api_queue.get()
        try:
            res = session.post(endpoint, json=payload, timeout=1.5)
            if not res.ok:
                print(f"[-] Backend từ chối {log_label} ({res.status_code}): {res.text}")
        except requests.RequestException as e:
            print(f"[-] Lỗi kết nối API {log_label}: {e}")
        finally:
            api_queue.task_done()


def _enqueue_api(endpoint: str, payload: dict, log_label: str):
    """Đẩy dữ liệu vào hàng đợi gửi API không gây nghẽn (non-blocking)"""
    if not api_queue.full():
        api_queue.put_nowait((endpoint, payload, log_label))


def packet_callback(packet):
    """Hàm xử lý từng gói tin thô bắt được từ card mạng"""
    if not (packet.haslayer(IP) and packet.haslayer(TCP)):
        return

    ip_src = packet[IP].src
    dport = packet[TCP].dport

    # Lấy giá trị cờ TCP (0x02 = thuần cờ SYN)
    tcp_flags = int(packet[TCP].flags)
    is_pure_syn = (tcp_flags == 0x02)

    with counter_lock:
        traffic_counter[(ip_src, dport)] += 1
        if is_pure_syn:
            syn_counter[(ip_src, dport)] += 1


def _monitor_loop():
    """Vòng lặp chuẩn xác mỗi 1.0 giây: Đẩy lưu lượng và kích hoạt Zero-Trust Firewall"""
    while True:
        loop_start = time.monotonic()
        syn_threshold = current_config["syn_threshold"]

        # Lấy snapshot và reset bộ đếm tức thì
        with counter_lock:
            traffic_snapshot = traffic_counter.copy()
            syn_snapshot = syn_counter.copy()
            traffic_counter.clear()
            syn_counter.clear()

        # 1. Đẩy thống kê lưu lượng (Traffic) sang Backend của Giàu
        for (ip, port), count in traffic_snapshot.items():
            _enqueue_api(
                TRAFFIC_API_URL,
                {
                    "ip_source": ip,
                    "packet_count": count,
                    "port_target": port,
                },
                log_label="traffic",
            )

        # 2. Kiểm tra ngưỡng tấn công SYN Flood theo từng IP nguồn (gộp cả port 25 & 110)
        syn_per_ip = Counter()
        for (ip, _port), count in syn_snapshot.items():
            syn_per_ip[ip] += count

        now = time.time()
        for ip, total_syn in syn_per_ip.items():
            if total_syn <= syn_threshold:
                continue

            # Bỏ qua nếu IP này vừa bị chặn trong vòng 15 giây trước (tránh gọi PowerShell liên tục)
            last_blocked = recently_blocked_ips.get(ip, 0)
            if now - last_blocked < ALERT_COOLDOWN_SECONDS:
                continue

            recently_blocked_ips[ip] = now
            print(
                f"\n[!] CẢNH BÁO SYN FLOOD: IP {ip} gửi {total_syn} gói SYN/s "
                f"(Vượt ngưỡng {syn_threshold})!"
            )

            # BƯỚC 1 (ƯU TIÊN CAO NHẤT): Khóa IP ngay lập tức trên Windows Defender Firewall
            print(f"[🛡️ ZERO-TRUST ENFORCER] Đang cô lập IP {ip} tại Windows Firewall...")
            if block_ip(ip):
                print(f"[✔] Đã khóa thành công IP {ip} vào Rule NIDS_Blacklist_Rule.")
            else:
                print(f"[✘] Lỗi: Không thể khóa IP {ip} (Kiểm tra quyền Administrator).")

            # BƯỚC 2: Đẩy cảnh báo khẩn cấp sang Backend để lưu MySQL & nhấp nháy WebSocket
            _enqueue_api(
                ALERT_API_URL,
                {
                    "ip_source": ip,
                    "attack_type": "SYN Flood",
                    "severity": "high",
                    "threshold_value": total_syn,
                },
                log_label=f"alert SYN Flood ({ip})",
            )

        # Bù trừ thời gian xử lý để chu kỳ luôn chính xác đúng 1.0 giây
        elapsed = time.monotonic() - loop_start
        time.sleep(max(0.0, 1.0 - elapsed))


def start_network_sniff():
    """Khởi chạy toàn bộ Module Network-based NIDS"""
    print("=" * 65)
    print("[*] KHỞI ĐỘNG NETWORK-BASED NIDS ENGINE (TẦNG MẠNG)")
    print(f"[*] Cổng giám sát : SMTP (25) & POP3 (110)")
    print(f"[*] Backend API   : {API_BASE}")
    print(f"[*] Ngưỡng SYN    : {current_config['syn_threshold']} gói SYN/giây")
    print("=" * 65)

    threading.Thread(target=_config_sync_worker, daemon=True).start()
    threading.Thread(target=_api_dispatcher_worker, daemon=True).start()
    threading.Thread(target=_monitor_loop, daemon=True).start()

    # Lọc BPF ngay tại driver Npcap để tối ưu hiệu năng CPU/RAM
    sniff(filter="tcp dst port 25 or tcp dst port 110", prn=packet_callback, store=0)


if __name__ == "__main__":
    start_network_sniff()
