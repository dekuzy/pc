import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import requests

AGENT_VERSION = "1.0"
CONFIG_PATH = Path(__file__).with_name("agent_config.json")

SAFE_APPS = {
    "notepad": "notepad.exe",
    "notepad.exe": "notepad.exe",
    "calc": "calc.exe",
    "calc.exe": "calc.exe",
    "calculator": "calc.exe",
    "mspaint": "mspaint.exe",
    "mspaint.exe": "mspaint.exe",
}


def setup():
    print("=== Настройка Remote PC Agent ===")
    server_url = input("URL сайта (например https://remote-pc-panel.onrender.com): ").strip().rstrip("/")
    token = input("AGENT_TOKEN из Render: ").strip()

    if not server_url.startswith(("https://", "http://")):
        print("Ошибка: URL должен начинаться с https:// или http://")
        sys.exit(1)
    if len(token) < 12:
        print("Ошибка: AGENT_TOKEN слишком короткий")
        sys.exit(1)

    cfg = {
        "server_url": server_url,
        "agent_token": token,
        "poll_seconds": 1.5,
        "heartbeat_seconds": 4,
    }
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Сохранено: {CONFIG_PATH}")
    print("Теперь запусти start_agent.bat")


def load_config():
    server_url = os.environ.get("REMOTE_SERVER_URL")
    token = os.environ.get("AGENT_TOKEN")

    if server_url and token:
        return {
            "server_url": server_url.rstrip("/"),
            "agent_token": token,
            "poll_seconds": 1.5,
            "heartbeat_seconds": 4,
        }

    if not CONFIG_PATH.exists():
        setup()

    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def get_system_info():
    cpu = psutil.cpu_percent(interval=None)
    mem = psutil.virtual_memory()
    system_drive = os.getenv("SystemDrive", "C:") + "\\"

    try:
        disk = psutil.disk_usage(system_drive)
    except Exception:
        disk = psutil.disk_usage("/")

    uptime_sec = max(0, time.time() - psutil.boot_time())
    hours, rem = divmod(int(uptime_sec), 3600)
    minutes = rem // 60

    return {
        "cpu": round(cpu, 1),
        "ram_percent": round(mem.percent, 1),
        "ram_used_mb": mem.used // (1024**2),
        "ram_total_mb": mem.total // (1024**2),
        "disk_percent": round(disk.percent, 1),
        "disk_used_gb": disk.used // (1024**3),
        "disk_total_gb": disk.total // (1024**3),
        "uptime": f"{hours}ч {minutes}м",
    }


def get_top_processes(limit=25):
    procs = []
    for proc in psutil.process_iter(["pid", "name", "memory_percent"]):
        try:
            info = proc.info
            procs.append({
                "pid": info.get("pid"),
                "name": info.get("name") or "unknown",
                "memory_percent": round(info.get("memory_percent") or 0, 1),
            })
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    procs.sort(key=lambda x: x["memory_percent"], reverse=True)
    return procs[:limit]


def change_volume(delta_percent):
    if os.name != "nt":
        raise RuntimeError("Громкость поддерживается только на Windows")

    import comtypes
    from pycaw.pycaw import AudioUtilities

    comtypes.CoInitialize()
    try:
        device = AudioUtilities.GetSpeakers()
        volume = device.EndpointVolume
        current = float(volume.GetMasterVolumeLevelScalar())
        new = min(max(current + delta_percent / 100.0, 0.0), 1.0)
        volume.SetMasterVolumeLevelScalar(new, None)
        return round(float(volume.GetMasterVolumeLevelScalar()) * 100)
    finally:
        comtypes.CoUninitialize()


def resolve_app_target(raw):
    value = str(raw or "").strip()
    if not value:
        raise ValueError("Введите имя приложения")

    key = value.lower()
    if key in SAFE_APPS:
        return SAFE_APPS[key]

    raise ValueError(
        "Это приложение не разрешено. "
        "Добавь его в SAFE_APPS внутри agent.py."
    )


def kill_process(target):
    target = str(target or "").strip()
    if not target:
        raise ValueError("Введите PID или точное имя процесса")

    killed = []

    try:
        pid = int(target)
        proc = psutil.Process(pid)
        name = proc.name()
        proc.terminate()
        killed.append(f"{name} (PID {pid})")
    except ValueError:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = proc.info.get("name") or ""
                if name.lower() == target.lower():
                    proc.terminate()
                    killed.append(f"{name} (PID {proc.info['pid']})")
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

    if not killed:
        raise RuntimeError("Процесс не найден")

    return "Завершено: " + ", ".join(killed)



def capture_screen_jpeg(max_width=1280, quality=58):
    """Снимает основной монитор и возвращает JPEG bytes."""
    import io
    import mss
    from PIL import Image

    with mss.mss() as sct:
        monitor = sct.monitors[1]  # основной монитор
        shot = sct.grab(monitor)
        image = Image.frombytes("RGB", shot.size, shot.rgb)

    if image.width > max_width:
        ratio = max_width / image.width
        image = image.resize(
            (max_width, max(1, int(image.height * ratio))),
            Image.Resampling.LANCZOS,
        )

    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def execute(command):
    action = command.get("action")
    args = command.get("args") or {}

    if action == "shutdown":
        subprocess.run(["shutdown", "/s", "/t", "5"], check=False)
        return True, "ПК будет выключен через 5 секунд", {}

    if action == "restart":
        subprocess.run(["shutdown", "/r", "/t", "5"], check=False)
        return True, "ПК будет перезагружен через 5 секунд", {}

    if action == "cancel_shutdown":
        result = subprocess.run(["shutdown", "/a"], capture_output=True, check=False)
        if result.returncode != 0:
            raise RuntimeError("Нет активного таймера выключения")
        return True, "Выключение/перезагрузка отменены", {}

    if action == "vol_up":
        pct = change_volume(10)
        return True, f"Громкость: {pct}%", {"volume": pct}

    if action == "vol_down":
        pct = change_volume(-10)
        return True, f"Громкость: {pct}%", {"volume": pct}

    if action == "open":
        raw = args.get("app", "")
        target = resolve_app_target(raw)
        subprocess.Popen([target], shell=False)
        return True, f"Запущено: {raw}", {}

    if action == "kill":
        message = kill_process(args.get("target", ""))
        return True, message, {}

    raise RuntimeError("Неизвестная команда")


def request(session, method, url, **kwargs):
    kwargs.setdefault("timeout", 12)
    return session.request(method, url, **kwargs)


def main():
    if "--setup" in sys.argv:
        setup()
        return

    cfg = load_config()
    base = cfg["server_url"].rstrip("/")
    token = cfg["agent_token"]
    poll_seconds = float(cfg.get("poll_seconds", 1.5))
    heartbeat_seconds = float(cfg.get("heartbeat_seconds", 4))

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {token}",
        "User-Agent": f"RemotePCAgent/{AGENT_VERSION}",
    })

    print("Remote PC Agent запущен")
    print("Сервер:", base)
    print("Для остановки нажми Ctrl+C")

    last_heartbeat = 0.0
    last_screen_upload = 0.0

    while True:
        try:
            current = time.time()

            if current - last_heartbeat >= heartbeat_seconds:
                payload = {
                    "agent_version": AGENT_VERSION,
                    "system": get_system_info(),
                    "processes": get_top_processes(),
                }
                res = request(session, "POST", base + "/agent/heartbeat", json=payload)
                if res.status_code == 401:
                    raise RuntimeError("Неверный AGENT_TOKEN")
                res.raise_for_status()
                last_heartbeat = current

            res = request(session, "GET", base + "/agent/poll")
            if res.status_code == 401:
                raise RuntimeError("Неверный AGENT_TOKEN")
            res.raise_for_status()

            poll_data = res.json()
            command = poll_data.get("command")
            screen_requested = bool(poll_data.get("screen_requested"))

            if command:
                command_id = command.get("id")
                try:
                    ok, message, data = execute(command)
                except Exception as exc:
                    ok, message, data = False, str(exc), {}

                try:
                    request(
                        session,
                        "POST",
                        base + "/agent/result",
                        json={
                            "command_id": command_id,
                            "success": ok,
                            "message": message,
                            "data": data,
                        },
                    ).raise_for_status()
                except Exception as exc:
                    print("Не удалось отправить результат:", exc)

            # Отправляем максимум примерно 1 кадр/сек и только когда
            # пользователь реально смотрит экран в веб-панели.
            current = time.time()
            if screen_requested and current - last_screen_upload >= 1.0:
                try:
                    frame = capture_screen_jpeg()
                    screen_res = request(
                        session,
                        "POST",
                        base + "/agent/screen",
                        data=frame,
                        headers={"Content-Type": "image/jpeg"},
                        timeout=15,
                    )
                    screen_res.raise_for_status()
                    last_screen_upload = current
                except Exception as exc:
                    print("Не удалось отправить кадр экрана:", exc)

            time.sleep(poll_seconds)

        except KeyboardInterrupt:
            print("\nАгент остановлен.")
            break
        except Exception as exc:
            print("Связь с сервером:", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
