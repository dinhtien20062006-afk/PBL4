"""Chặn/bỏ chặn IP bằng Windows Firewall qua `netsh advfirewall` (nhanh, không phụ thuộc ngôn ngữ).

Trước đây dùng PowerShell (Get-NetFirewallRule...) rất chậm và hay treo -> bỏ chặn bị timeout rồi
CSDL bị hoàn tác về "Đã chặn". Giờ mỗi thao tác chỉ gọi netsh vài trăm ms và lấy danh sách IP cần chặn
trực tiếp từ CSDL (nguồn sự thật) nên không phải đọc rule hiện tại.
"""
import ipaddress
import logging
import os
import subprocess
import threading

RULE_NAME = "NIDS_Blacklist_Rule"
NETSH_TIMEOUT = int(os.getenv("FIREWALL_TIMEOUT", "30"))
logger = logging.getLogger(__name__)

_lock = threading.Lock()  # các lệnh sửa rule chạy lần lượt


class FirewallError(RuntimeError):
    pass


def _netsh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["netsh", "advfirewall", "firewall", *args]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=NETSH_TIMEOUT,
            stdin=subprocess.DEVNULL,  # tránh tiến trình con chờ stdin của uvicorn
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise FirewallError(f"netsh quá {NETSH_TIMEOUT}s chưa xong (timeout).") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise FirewallError(f"Không chạy được netsh: {exc}") from exc
    if check and result.returncode != 0:
        detail = (result.stdout or result.stderr or "").strip()
        raise FirewallError(f"netsh lỗi (mã {result.returncode}): {detail}")
    return result


def _rule_exists() -> bool:
    return _netsh("show", "rule", f"name={RULE_NAME}", check=False).returncode == 0


def _blocked_in_db() -> set[str]:
    from app.database import SessionLocal
    from app.models import BlacklistIP

    with SessionLocal() as db:
        rows = db.query(BlacklistIP.ip_address).filter(BlacklistIP.status_active.is_(True)).all()
    ips = set()
    for (ip,) in rows:
        try:
            ips.add(str(ipaddress.ip_address(ip)))
        except ValueError:
            logger.warning("Bỏ qua IP không hợp lệ trong blacklist: %s", ip)
    return ips


def _apply(desired: set[str]) -> None:
    """Đặt rule chặn đúng bằng tập `desired` (rỗng -> tắt rule)."""
    with _lock:
        exists = _rule_exists()
        if desired:
            remote = ",".join(sorted(desired))
            if exists:
                _netsh("set", "rule", f"name={RULE_NAME}", "new", f"remoteip={remote}", "enable=yes")
            else:
                _netsh(
                    "add", "rule", f"name={RULE_NAME}", "dir=in", "action=block",
                    f"remoteip={remote}", "protocol=any", "profile=any", "enable=yes",
                )
        elif exists:
            _netsh("set", "rule", f"name={RULE_NAME}", "new", "remoteip=any", "enable=no")


def block_ip(ip_address: str) -> bool:
    try:
        ip = str(ipaddress.ip_address(ip_address))
        _apply(_blocked_in_db() | {ip})
        return True
    except (ValueError, FirewallError) as exc:
        logger.error("Could not block IP %s in Windows Firewall: %s", ip_address, exc)
        return False


def unblock_ip(ip_address: str) -> bool:
    try:
        ip = str(ipaddress.ip_address(ip_address))
        _apply(_blocked_in_db() - {ip})
        return True
    except (ValueError, FirewallError) as exc:
        logger.error("Could not unblock IP %s in Windows Firewall: %s", ip_address, exc)
        return False
