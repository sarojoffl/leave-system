import json
from datetime import datetime
from pathlib import Path

from django.conf import settings

DEFAULT_MAINTENANCE_MESSAGE = (
    "We are currently performing scheduled maintenance and system updates. "
    "Please check back in a few minutes."
)


def get_flag_path() -> Path:
    flag = getattr(settings, "MAINTENANCE_FLAG_FILE", None)
    if flag:
        return Path(flag)
    return Path(settings.BASE_DIR) / "maintenance.flag"


def is_maintenance_active() -> bool:
    return get_flag_path().exists()


def get_maintenance_info():
    flag_path = get_flag_path()
    if not flag_path.exists():
        return None

    info = {
        "active": True,
        "message": DEFAULT_MAINTENANCE_MESSAGE,
        "eta": "",
        "enabled_by": "",
        "enabled_at": "",
    }
    try:
        raw = flag_path.read_text(encoding="utf-8").strip()
    except OSError:
        return info

    if not raw:
        return info

    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            msg = str(data.get("message") or "").strip()
            if msg:
                info["message"] = msg
            info["eta"] = str(data.get("eta") or "").strip()
            info["enabled_by"] = str(data.get("enabled_by") or "").strip()
            info["enabled_at"] = str(data.get("enabled_at") or "").strip()
            return info
    except (ValueError, TypeError):
        pass

    info["message"] = raw
    return info


def enable_maintenance(message: str = "", eta: str = "", enabled_by: str = "") -> None:
    flag_path = get_flag_path()
    payload = {
        "message": (message or "").strip() or DEFAULT_MAINTENANCE_MESSAGE,
        "eta": (eta or "").strip(),
        "enabled_by": (enabled_by or "").strip(),
        "enabled_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    flag_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def disable_maintenance() -> None:
    get_flag_path().unlink(missing_ok=True)
