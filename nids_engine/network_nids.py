from scapy.all import sniff, TCP, IP
from collections import Counter
import threading
import time
import requests
import os

# Import module tường lửa Zero-Trust đã viết ở Tuần 2 (Tiên)[cite: 1]
from firewall_manager import block_ip

# ==================== CẤU HÌNH HỆ THỐNG ====================
API_BASE = os.getenv("NIDS_API_BASE", "http://192.168.64.137:8000").rstrip("/")
TRAFFIC_API_URL = f"{API_BASE}/api/logs/traffic"
ALERT_API_URL = f"{API_BASE}/api/alerts/trigger"
CONFIG_API_URL = f"{API_BASE}/api/config/thresholds"

# Ngưỡng mặc định dự phòng (nếu chưa kết nối được Backend)[cite: 1]
DEFAULT_SYN_THRESHOLD = 50

# Bộ nhớ lưu ngưỡng hiện tại (được cập nhật động từ Backend)[cite: 1]
current_config = {
    "syn_threshold": DEFAULT_SYN_THRESHOLD
}

# Bộ đếm lưu lượng và bộ đếm SYN riêng biệt[cite: 1]
traffic_counter = Counter()
syn_counter = Counter()

# Khóa luồng (Thread Lock) đảm bảo an toàn dữ liệu khi cập nhật/xóa Counter song song[cite: 1]
counter_lock = threading.Lock()

def fetch_thresholds_periodically():
    """Luồng ngầm định kỳ gọi API lấy cấu hình ngưỡng từ Backend FastAPI của Giàu"""
    global current_config
    while True:
        try:
            response = requests.get(CONFIG_API_URL, timeout=3)
            if response.ok:
                data = response.json().get("data", {})
                # Hỗ trợ cả định dạng chữ thường hoặc chữ hoa từ API cấu hình
                syn_val = (
                    data.get("syn_threshold") 
                    or data.get("SYN_THRESHOLD") 
                    or data.get("spam_fail_threshold") # Fallback tùy biến theo schema nếu cần
                )
                if syn_val is not None:
                    current_config["syn_threshold"] = int(syn_val)
        except Exception:
            # Nếu chưa kết nối được Backend, tiếp tục sử dụng giá trị hiện tại
            pass
        time.sleep(10)  # Đồng bộ mỗi 10 giây

# Khởi chạy luồng đồng bộ ngưỡng động từ Backend
t_config = threading.Thread(target=fetch_thresholds_periodically, daemon=True)
t_config.start()

def packet_callback(packet):
    """Hàm callback xử lý cho mỗi gói tin bắt được"""
    if packet.haslayer(TCP) and packet.haslayer(IP):
        ip_src = packet[IP].src
        dport = packet[TCP].dport
        tcp_flags = int(packet[TCP].flags)
        
        # Chỉ xử lý các gói tin hướng tới cổng dịch vụ Mail (ví dụ: 25 hoặc 110)[cite: 1]
        if dport in [25, 110]:
            with counter_lock:
                # --- PHẦN 1: Thống kê lưu lượng chung (Tổng gói tin qua cổng) ---
                # Lưu trữ theo cặp (ip_src, dport) để trích xuất cổng linh hoạt
                traffic_counter[(ip_src, dport)] += 1
                
                # --- PHẦN 2: Tần suất gói tin chứa cờ SYN (Thuật toán SYN Flood) ---
                # Cờ SYN có giá trị bitwise là 2 (0x02)[cite: 1]
                if tcp_flags & 0x02:
                    syn_counter[(ip_src, dport)] += 1

def reset_counter_periodic():
    """Hàm chạy ngầm định kỳ mỗi 1 giây: Gửi lưu lượng, kiểm tra ngưỡng SYN Flood và tự động khóa Firewall"""
    while True:
        time.sleep(1)
        
        # Lấy ngưỡng SYN hiện tại từ bộ nhớ động
        syn_threshold = current_config["syn_threshold"]
        
        # Lấy snapshot dữ liệu an toàn bằng Lock sau đó reset bộ đếm ngay lập tức[cite: 1]
        with counter_lock:
            current_traffic = traffic_counter.copy()
            current_syn = syn_counter.copy()
            traffic_counter.clear()
            syn_counter.clear()
        
        # 1. Đẩy lưu lượng tổng quát (Traffic) sang Backend của Giàu[cite: 1]
        if current_traffic:
            for (ip, port), count in current_traffic.items():
                payload = {
                    "ip_source": ip,
                    "protocol": "TCP",
                    "packet_count": count,
                    "port_target": port  # Trích xuất linh hoạt port từ gói tin thực tế
                }
                try:
                    response = requests.post(TRAFFIC_API_URL, json=payload, timeout=0.5)
                    if not response.ok:
                        print(
                            f"[-] Backend từ chối traffic log "
                            f"({response.status_code}): {response.text}"
                        )
                except requests.RequestException as e:
                    print(f"[-] Lỗi gửi traffic log lên Backend: {e}")
        
        # 2. Xử lý thuật toán phát hiện SYN Flood (Threshold Check & Zero-Trust Enforcement)[cite: 1]
        if current_syn:
            for (ip, port), syn_count in current_syn.items():
                if syn_count > syn_threshold:
                    print(f"\n[!] CẢNH BÁO SYN FLOOD: Phát hiện IP {ip} gửi {syn_count} gói SYN/s tới cổng {port} (Vượt ngưỡng {syn_threshold})!")
                    
                    # --- BƯỚC TỰ ĐỘNG HÓA TƯỜNG LỬA (ZERO-TRUST) ---[cite: 1]
                    print(f"[🛡️ ZERO-TRUST ENFORCER] Đang tự động kích hoạt tường lửa cô lập IP {ip} tại Windows Firewall...")
                    firewall_success = block_ip(ip)
                    if firewall_success:
                        print(f"[+ SUCCESS] IP {ip} đã bị chặn vĩnh viễn/tạm thời tại Windows Defender Firewall (NIDS_Blacklist_Rule)[cite: 1].")
                    else:
                        print(f"[-] Cảnh báo: Không thể khóa IP {ip} trên Windows Firewall (Hãy kiểm tra quyền Administrator).")
                    
                    # --- ĐẨY CẢNH BÁO SANG BACKEND ---[cite: 1]
                    alert_payload = {
                        "ip_source": ip,
                        "attack_type": "SYN Flood",
                        "severity": "high",
                        "threshold_value": syn_count
                    }
                    try:
                        response = requests.post(ALERT_API_URL, json=alert_payload, timeout=0.5)
                        if response.ok:
                            print(f"[+] Đã gửi cảnh báo SYN Flood của IP {ip} lên Backend thành công.")
                        else:
                            print(
                                f"[-] Backend từ chối cảnh báo "
                                f"({response.status_code}): {response.text}"
                            )
                    except requests.RequestException as e:
                        print(f"[-] Lỗi kết nối API cảnh báo: {e}")

def start_network_sniff():
    """Khởi chạy luồng bắt gói tin mạng NIDS[cite: 1]"""
    print("[*] Module Network-based NIDS đang lắng nghe trên cổng 25 & 110 (hMailServer)[cite: 1]...")
    print("[*] Đã thiết lập kết nối đồng bộ ngưỡng động từ Backend FastAPI.")
    print("[*] Cơ chế tự động hóa Firewall Enforcer đã được kích hoạt cho SYN Flood[cite: 1].")
    
    # Khởi chạy luồng định kỳ giải phóng và gửi dữ liệu độc lập (daemon thread)[cite: 1]
    t = threading.Thread(target=reset_counter_periodic, daemon=True)
    t.start()
    
    # Hàm sniff của Scapy (store=0 giúp giải phóng RAM khi bắt lượng packet lớn)[cite: 1]
    # Lọc BPF tối ưu ngay từ tầng driver[cite: 1]
    sniff(filter="tcp dst port 25 or tcp dst port 110", prn=packet_callback, store=0)

if __name__ == "__main__":
    start_network_sniff() 
