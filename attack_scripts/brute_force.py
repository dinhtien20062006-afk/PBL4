# attack_scripts/brute_force.py
import poplib
import socket
import threading
import time
from typing import Dict

simulation_state: Dict = {
    "is_running": False,
    "target_ip": "",
    "target_email": "",
    "attempts_sent": 0,
    "status_message": "Sẵn sàng",
    "blocked_by_firewall": False,
}

_stop_event = threading.Event()
_state_lock = threading.Lock()

CONNECT_TIMEOUT = 1.5  # giây — timeout cho mỗi kết nối POP3


def _set_state(**kwargs) -> None:
    with _state_lock:
        simulation_state.update(kwargs)


def _brute_force_worker(server_ip: str, port: int, target_email: str, max_attempts: int, delay: float) -> None:
    """Luồng chạy ngầm gửi mật khẩu sai liên tục tới cổng POP3 (110) của hMailServer."""
    _set_state(
        is_running=True,
        target_ip=server_ip,
        target_email=target_email,
        attempts_sent=0,
        status_message=f"Đang tấn công Brute-force vào {server_ip}:{port}...",
        blocked_by_firewall=False,
    )

    interval = max(0.0, float(delay))
    next_tick = time.perf_counter()
    count = 0
    blocked = False
    stopped_by_user = False

    for count in range(1, max_attempts + 1):
        if _stop_event.is_set():
            stopped_by_user = True
            break

        _set_state(attempts_sent=count)

        try:
            # Kết nối tới hMailServer của Tiên; timeout tách riêng để dễ phân biệt
            # "server trả lỗi xác thực" (bắt được) với "kết nối bị treo/reset" (bị Firewall chặn).
            client = poplib.POP3(server_ip, port, timeout=CONNECT_TIMEOUT)
            client.user(target_email)
            client.pass_(f"wrong_pass_{count}")
            client.quit()

        except poplib.error_proto as e:
            # hMailServer còn sống, chỉ từ chối xác thực -> đúng kịch bản, sinh log "Authentication failed".
            msg = f"Lượt {count}/{max_attempts}: Đã bắn kết nối lỗi -> {e}"
            print(f"[+] {msg}")
            _set_state(status_message=msg)

        except (socket.timeout, ConnectionRefusedError, OSError):
            # Không còn bắt tay được nữa -> Windows Firewall của Tiên đã khóa IP.
            blocked = True
            msg = f"THÀNH CÔNG! Kết nối bị chặn tại lượt thứ {count} (Windows Firewall đã khóa IP)."
            print(f"[✔] {msg}")
            _set_state(blocked_by_firewall=True, status_message=msg)
            break

        except Exception as e:
            msg = f"Lỗi không xác định ở lượt {count}: {e}"
            print(f"[-] {msg}")
            _set_state(status_message=msg)
            break

        # Bù trừ thời gian socket đã tốn để giữ đúng nhịp `delay` thay vì sleep cố định
        next_tick += interval
        sleep_for = next_tick - time.perf_counter()
        if sleep_for > 0:
            time.sleep(sleep_for)
        else:
            next_tick = time.perf_counter()
    else:
        count = max_attempts

    if stopped_by_user:
        _set_state(status_message=f"Đã dừng giả lập theo lệnh của Admin (đã gửi {count} lượt).")
    elif not blocked and count >= max_attempts:
        _set_state(status_message=f"Hoàn tất {max_attempts} lượt gửi mà chưa bị chặn — cân nhắc tăng max_attempts hoặc giảm ngưỡng brute_force_attempts.")

    _set_state(is_running=False)


def start_brute_force_simulation(
    server_ip: str = "192.168.31.121",
    port: int = 110,
    target_email: str = "user01@company.local",
    max_attempts: int = 150,
    delay: float = 0.2,
) -> Dict:
    """Backend FastAPI gọi khi Frontend (Attack Lab) bấm nút Bắt đầu."""
    if simulation_state["is_running"]:
        return {"status": "warning", "message": "Kịch bản Brute-force đang chạy, vui lòng đợi!"}

    _stop_event.clear()
    thread = threading.Thread(
        target=_brute_force_worker,
        args=(server_ip, port, target_email, max_attempts, delay),
        daemon=True,
        name="BruteForceWorker",
    )
    thread.start()
    return {"status": "started", "message": f"Đã kích hoạt giả lập Brute-force tới {server_ip}:{port}"}


def stop_brute_force_simulation() -> Dict:
    """Backend FastAPI gọi khi Frontend bấm nút Dừng."""
    if not simulation_state["is_running"]:
        return {"status": "idle", "message": "Không có tiến trình nào đang chạy."}
    _stop_event.set()
    return {"status": "stopping", "message": "Đang gửi tín hiệu dừng tấn công..."}


def get_simulation_status() -> Dict:
    """Trả về snapshot trạng thái cho Frontend (tránh đọc dict đang bị worker ghi dở)."""
    with _state_lock:
        return dict(simulation_state)


# Vẫn hỗ trợ chạy độc lập trực tiếp từ Terminal nếu cần
if __name__ == "__main__":
    print("[!] Chạy độc lập script Brute-force (Nhấn Ctrl+C để dừng)...")
    try:
        _brute_force_worker("192.168.31.121", 110, "user01@company.local", max_attempts=300, delay=0.2)
    except KeyboardInterrupt:
        _stop_event.set()
        print("\n[*] Đã dừng thủ công.")
