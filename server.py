import hmac
import os
import secrets
import threading
import time
import uuid
from collections import deque
from functools import wraps

from flask import Flask, jsonify, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("REMOTE_PANEL_SECRET") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "1") == "1",
)

PANEL_PASSWORD = os.environ.get("REMOTE_PANEL_PASSWORD", "")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
ONLINE_TIMEOUT = int(os.environ.get("ONLINE_TIMEOUT", "12"))

lock = threading.RLock()
pending = deque()
commands = {}
agent_state = {
    "last_seen": 0.0,
    "system": {},
    "processes": [],
    "agent_version": None,
    "screen_bytes": None,
    "screen_updated_at": 0.0,
    "screen_watch_until": 0.0,
}

ALLOWED_ACTIONS = {
    "shutdown",
    "restart",
    "cancel_shutdown",
    "vol_up",
    "vol_down",
    "open",
    "kill",
}


def now():
    return time.time()


def is_agent_online():
    with lock:
        last_seen = float(agent_state.get("last_seen") or 0)
    return (now() - last_seen) <= ONLINE_TIMEOUT


def cleanup_commands():
    cutoff = now() - 600
    with lock:
        old_ids = [cid for cid, item in commands.items() if item.get("created_at", 0) < cutoff]
        for cid in old_ids:
            commands.pop(cid, None)


def require_login(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("authenticated"):
            if request.path.startswith("/api/"):
                return jsonify(ok=False, error="Требуется авторизация"), 401
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def csrf_error():
    expected = session.get("csrf_token", "")
    provided = request.headers.get("X-CSRF-Token", "")
    if not expected or not provided or not hmac.compare_digest(expected, provided):
        return jsonify(ok=False, error="CSRF-проверка не пройдена"), 403
    return None


def agent_authorized():
    auth = request.headers.get("Authorization", "")
    if not AGENT_TOKEN:
        return False
    if not auth.startswith("Bearer "):
        return False
    supplied = auth[7:]
    return hmac.compare_digest(supplied, AGENT_TOKEN)


def require_agent(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not agent_authorized():
            return jsonify(ok=False, error="Agent authorization failed"), 401
        return view(*args, **kwargs)
    return wrapped


@app.get("/health")
def health():
    return jsonify(ok=True)


@app.get("/login")
def login():
    if session.get("authenticated"):
        return redirect(url_for("index"))
    return render_template("login.html")


@app.post("/login")
def login_post():
    if not PANEL_PASSWORD:
        return render_template(
            "login.html",
            error="На хостинге не задан REMOTE_PANEL_PASSWORD.",
        ), 503

    password = request.form.get("password", "")
    if hmac.compare_digest(password, PANEL_PASSWORD):
        session.clear()
        session["authenticated"] = True
        session["csrf_token"] = secrets.token_urlsafe(32)
        return redirect(url_for("index"))

    return render_template("login.html", error="Неверный пароль"), 401


@app.post("/logout")
@require_login
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/")
@require_login
def index():
    return render_template("index.html", csrf_token=session["csrf_token"])


@app.get("/api/status")
@require_login
def api_status():
    with lock:
        state = {
            "online": is_agent_online(),
            "last_seen": agent_state.get("last_seen", 0),
            "system": dict(agent_state.get("system") or {}),
            "agent_version": agent_state.get("agent_version"),
        }
    return jsonify(ok=True, data=state)


@app.get("/api/processes")
@require_login
def api_processes():
    with lock:
        items = list(agent_state.get("processes") or [])
    return jsonify(ok=True, data=items, online=is_agent_online())


@app.post("/api/command")
@require_login
def api_command():
    err = csrf_error()
    if err:
        return err

    if not is_agent_online():
        return jsonify(ok=False, error="ПК сейчас не подключён к хостингу"), 503

    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip()
    args = payload.get("args") or {}

    if action not in ALLOWED_ACTIONS:
        return jsonify(ok=False, error="Неизвестное действие"), 400
    if not isinstance(args, dict):
        return jsonify(ok=False, error="Некорректные параметры"), 400

    cleanup_commands()
    with lock:
        if len(pending) >= 20:
            return jsonify(ok=False, error="Слишком много ожидающих команд"), 429

        command_id = uuid.uuid4().hex
        item = {
            "id": command_id,
            "action": action,
            "args": args,
            "status": "pending",
            "created_at": now(),
            "message": "Команда отправлена",
            "data": {},
        }
        commands[command_id] = item
        pending.append(command_id)

    return jsonify(ok=True, command_id=command_id, message="Команда отправлена на ПК")


@app.get("/api/command/<command_id>")
@require_login
def api_command_result(command_id):
    cleanup_commands()
    with lock:
        item = commands.get(command_id)
        if not item:
            return jsonify(ok=False, error="Команда не найдена"), 404
        response = {
            "id": item["id"],
            "status": item["status"],
            "message": item.get("message", ""),
            "data": item.get("data") or {},
        }
    return jsonify(ok=True, data=response)


@app.post("/agent/heartbeat")
@require_agent
def agent_heartbeat():
    payload = request.get_json(silent=True) or {}
    system = payload.get("system") or {}
    processes = payload.get("processes") or []

    if not isinstance(system, dict) or not isinstance(processes, list):
        return jsonify(ok=False, error="Bad heartbeat"), 400

    with lock:
        agent_state["last_seen"] = now()
        agent_state["system"] = system
        agent_state["processes"] = processes[:100]
        agent_state["agent_version"] = payload.get("agent_version")

    return jsonify(ok=True)


@app.get("/agent/poll")
@require_agent
def agent_poll():
    with lock:
        agent_state["last_seen"] = now()

        while pending:
            command_id = pending.popleft()
            item = commands.get(command_id)
            if not item or item.get("status") != "pending":
                continue

            if now() - item.get("created_at", 0) > 120:
                item["status"] = "expired"
                item["message"] = "Команда устарела"
                continue

            item["status"] = "running"
            return jsonify(
                ok=True,
                command={
                    "id": item["id"],
                    "action": item["action"],
                    "args": item.get("args") or {},
                },
                screen_requested=now() < float(agent_state.get("screen_watch_until") or 0),
            )

        screen_requested = now() < float(agent_state.get("screen_watch_until") or 0)

    return jsonify(ok=True, command=None, screen_requested=screen_requested)



@app.post("/api/screen/watch")
@require_login
def api_screen_watch():
    err = csrf_error()
    if err:
        return err

    # Пока браузер регулярно вызывает этот endpoint, агент знает,
    # что пользователю действительно нужен просмотр экрана.
    with lock:
        agent_state["screen_watch_until"] = now() + 8.0

    return jsonify(ok=True, online=is_agent_online())


@app.get("/api/screen/frame")
@require_login
def api_screen_frame():
    from flask import Response

    with lock:
        frame = agent_state.get("screen_bytes")
        updated_at = float(agent_state.get("screen_updated_at") or 0)

    if not frame:
        return Response(status=204)

    response = Response(frame, mimetype="image/jpeg")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Screen-Updated-At"] = str(updated_at)
    return response


@app.post("/agent/screen")
@require_agent
def agent_screen():
    if request.content_type != "image/jpeg":
        return jsonify(ok=False, error="Expected image/jpeg"), 415

    data = request.get_data(cache=False)
    if not data:
        return jsonify(ok=False, error="Empty frame"), 400

    # Ограничиваем размер одного кадра 2.5 МБ.
    if len(data) > 2_500_000:
        return jsonify(ok=False, error="Frame too large"), 413

    with lock:
        agent_state["last_seen"] = now()
        agent_state["screen_bytes"] = bytes(data)
        agent_state["screen_updated_at"] = now()

    return jsonify(ok=True)


@app.post("/agent/result")
@require_agent
def agent_result():
    payload = request.get_json(silent=True) or {}
    command_id = str(payload.get("command_id", ""))
    success = bool(payload.get("success"))
    message = str(payload.get("message", ""))
    data = payload.get("data") or {}

    with lock:
        agent_state["last_seen"] = now()
        item = commands.get(command_id)
        if not item:
            return jsonify(ok=False, error="Unknown command"), 404
        item["status"] = "done" if success else "error"
        item["message"] = message
        item["data"] = data if isinstance(data, dict) else {}

    return jsonify(ok=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
