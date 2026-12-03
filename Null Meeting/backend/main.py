from fastapi import FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session
from jose import jwt, JWTError
from database import engine, Base, get_db
from models import User
from meeting_model import Meeting
from auth import verify_password, hash_password, create_access_token, SECRET_KEY, ALGORITHM
import random
import asyncio
import os

Base.metadata.create_all(bind=engine)

app = FastAPI(title="PROJECT-X API", version="2.0")
# Comma-separated deployed frontend origins, for example:
# FRONTEND_ORIGINS=https://your-app.vercel.app,https://www.example.com
_frontend_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv("FRONTEND_ORIGINS", "").split(",")
    if origin.strip()
]
_allowed_origins = list(dict.fromkeys(
    ["http://localhost:3000", "http://127.0.0.1:5500", "http://localhost:5500"]
    + _frontend_origins
))
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"]
)

security = HTTPBearer()

# Runtime meeting state. This is intentionally in memory for the live meeting layer.
# Database remains responsible for users and meeting records.
meeting_rooms = {}


def decode_access_token(token):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("user_id")
        return int(user_id) if user_id is not None else None
    except (JWTError, ValueError, TypeError):
        return None


def get_room(meeting_id):
    return meeting_rooms.setdefault(meeting_id, {
        "active": [],
        "waiting": [],
        "locked": False,
        "waiting_room": False,
        "ended": False,
    })


def public_participant(p):
    return {
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
        "raised_hand": p.get("raised_hand", False),
        "muted": p.get("muted", False),
    }


def public_waiting(p):
    return {
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
    }


async def send_json_safe(ws, data):
    try:
        await ws.send_json(data)
        return True
    except Exception:
        return False


async def broadcast_active(meeting_id, data, exclude=None):
    room = meeting_rooms.get(meeting_id)
    if not room:
        return
    print(
        f"Broadcast {data.get('type')} in {meeting_id}: "
        f"active={[(p['participant_id'], p['name']) for p in room['active']]}"
    )
    for p in list(room["active"]):
        if exclude and p["participant_id"] == exclude:
            continue
        await send_json_safe(p["websocket"], data)


async def send_room_info(p, meeting_id):
    room = meeting_rooms[meeting_id]
    roster = [public_participant(x) for x in room["active"]]
    await send_json_safe(p["websocket"], {
        "type": "room_info",
        "meeting_id": meeting_id,
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
        "host_id": p["host_id"],
        "participants": len(room["active"]),
        "locked": room["locked"],
        "waiting_room": room["waiting_room"],
        "participant_details": roster,
        "existing_participants": [x["participant_id"] for x in room["active"] if x["participant_id"] != p["participant_id"]],
        "existing_participant_details": [x for x in roster if x["participant_id"] != p["participant_id"]],
    })


@app.websocket("/ws/{meeting_id}")
async def meeting_websocket(websocket: WebSocket, meeting_id: str):
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=1008)
        print("WebSocket rejected: Token missing")
        return

    user_id = decode_access_token(token)
    if user_id is None:
        await websocket.close(code=1008)
        print("WebSocket rejected: Invalid token")
        return

    db = next(get_db())
    active_participant = None
    waiting_participant = None
    admitted = False

    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            await websocket.close(code=1008)
            return

        meeting = db.query(Meeting).filter(Meeting.meeting_id == meeting_id).first()
        if not meeting:
            await websocket.close(code=1008)
            print("WebSocket rejected: Meeting not found", meeting_id)
            return

        room = get_room(meeting_id)
        if room["ended"]:
            await websocket.accept()
            await websocket.send_json({"type": "end_meeting", "message": "This meeting has ended."})
            await websocket.close(code=1000)
            return

        is_host = meeting.host_id == user.id
        await websocket.accept()

        participant_id = str(random.randint(100000, 999999))
        used_ids = {p["participant_id"] for p in room["active"] + room["waiting"]}
        while participant_id in used_ids:
            participant_id = str(random.randint(100000, 999999))

        base = {
            "participant_id": participant_id,
            "user_id": user.id,
            "name": user.name,
            "email": user.email,
            "is_host": is_host,
            "host_id": meeting.host_id,
            "websocket": websocket,
            "raised_hand": False,
            "muted": False,
        }

        # Hosts and participants can enter directly by default.
        # The host can still enable the waiting room later from the controls.
        must_wait = (not is_host) and (room["waiting_room"] or room["locked"])

        if must_wait:
            waiting_participant = base
            room["waiting"].append(waiting_participant)
            await websocket.send_json({
                "type": "waiting_room",
                "meeting_id": meeting_id,
                "participant_id": participant_id,
                "name": user.name,
                "message": "Please wait. The host will let you into the meeting.",
                "locked": room["locked"],
            })

            await broadcast_active(meeting_id, {
                "type": "join_request",
                "participant_id": participant_id,
                "user_id": user.id,
                "name": user.name,
                "is_host": False,
                "waiting_count": len(room["waiting"]),
            })
        else:
            active_participant = base
            room["active"].append(active_participant)
            admitted = True
            await send_room_info(active_participant, meeting_id)
            await broadcast_active(meeting_id, {
                "type": "user_joined",
                "participant_id": participant_id,
                "user_id": user.id,
                "name": user.name,
                "is_host": is_host,
                "participants": len(room["active"]),
            }, exclude=participant_id)

        print(f"Connected: {user.name} | id={participant_id} | host={is_host} | waiting={must_wait}")

        while True:
            message = await websocket.receive_json()
            message_type = message.get("type")
            target_id = message.get("target_id")

            # A waiting participant can be moved to the active list by the
            # host from a DIFFERENT websocket coroutine. Synchronize the
            # local coroutine state from the authoritative room before
            # applying the waiting-room gate. Without this, the admitted
            # participant's WebRTC offers/answers/ICE were silently ignored.
            if not admitted:
                current_active = next(
                    (x for x in room["active"] if x["participant_id"] == participant_id),
                    None,
                )
                if current_active:
                    active_participant = current_active
                    waiting_participant = None
                    admitted = True

            # Waiting users may only request to leave/cancel until they are
            # actually present in room["active"].
            if not admitted:
                if message_type == "leave_waiting":
                    break
                if message_type not in {"heartbeat"}:
                    continue

            message["sender_id"] = participant_id
            message["sender_user_id"] = user.id
            message["sender_name"] = user.name
            message["sender_is_host"] = is_host

            host_only = {"mute_participant", "remove_participant", "lock_meeting", "end_meeting", "admit_participant", "reject_participant", "waiting_room_toggle"}
            if message_type in host_only and not is_host:
                await websocket.send_json({"type": "error", "message": "Only the meeting host can perform this action."})
                continue

            room = meeting_rooms.get(meeting_id)
            if not room:
                break

            # Host admission from waiting room.
            if message_type == "admit_participant":
                pending = next((x for x in room["waiting"] if x["participant_id"] == target_id), None)
                if not pending:
                    await websocket.send_json({"type": "error", "message": "Waiting participant not found."})
                    continue
                room["waiting"] = [x for x in room["waiting"] if x["participant_id"] != target_id]
                room["active"].append(pending)
                pending["waiting"] = False
                if pending["participant_id"] == participant_id:
                    active_participant = pending
                    waiting_participant = None
                    admitted = True
                await send_room_info(pending, meeting_id)
                await send_json_safe(pending["websocket"], {"type": "admitted", "message": "The host admitted you into the meeting."})
                await broadcast_active(meeting_id, {
                    "type": "user_joined",
                    "participant_id": pending["participant_id"],
                    "user_id": pending["user_id"],
                    "name": pending["name"],
                    "is_host": False,
                    "participants": len(room["active"]),
                }, exclude=pending["participant_id"])
                await websocket.send_json({"type": "waiting_updated", "waiting": [public_waiting(x) for x in room["waiting"]]})
                continue

            if message_type == "reject_participant":
                pending = next((x for x in room["waiting"] if x["participant_id"] == target_id), None)
                if pending:
                    room["waiting"].remove(pending)
                    await send_json_safe(pending["websocket"], {"type": "rejected", "message": "The host did not admit you to the meeting."})
                    try:
                        await pending["websocket"].close(code=1000)
                    except Exception:
                        pass
                await websocket.send_json({"type": "waiting_updated", "waiting": [public_waiting(x) for x in room["waiting"]]})
                continue

            if message_type == "waiting_room_toggle":
                room["waiting_room"] = bool(message.get("enabled", True))
                await broadcast_active(meeting_id, {
                    "type": "waiting_room_state",
                    "enabled": room["waiting_room"],
                    "locked": room["locked"],
                })
                await websocket.send_json({"type": "waiting_updated", "waiting": [public_waiting(x) for x in room["waiting"]]})
                continue

            if message_type == "lock_meeting":
                room["locked"] = bool(message.get("locked", False))
                await broadcast_active(meeting_id, {
                    "type": "lock_meeting",
                    "locked": room["locked"],
                })
                continue

            if message_type == "end_meeting":
                room["ended"] = True
                everyone = list(room["active"]) + list(room["waiting"])
                for p in everyone:
                    await send_json_safe(p["websocket"], {"type": "end_meeting", "message": "The host ended the meeting."})
                    try:
                        await p["websocket"].close(code=1000)
                    except Exception:
                        pass
                room["active"].clear()
                room["waiting"].clear()
                break

            if message_type == "remove_participant":
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target and target["participant_id"] != participant_id:
                    await send_json_safe(target["websocket"], {"type": "removed", "message": "The host removed you from the meeting."})
                    try:
                        await target["websocket"].close(code=1000)
                    except Exception:
                        pass
                continue

            if message_type == "mute_participant":
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target:
                    target["muted"] = True
                    await send_json_safe(target["websocket"], {"type": "mute_participant", "target_id": target_id})
                    await broadcast_active(meeting_id, {
                        "type": "participant_state",
                        "participant_id": target_id,
                        "muted": True,
                    })
                continue

            # Normal WebRTC/chat/hand signalling.
            if target_id:
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target:
                    await send_json_safe(target["websocket"], message)
            else:
                await broadcast_active(meeting_id, message, exclude=participant_id)

    except WebSocketDisconnect:
        pass
    except Exception as error:
        print("WebSocket error:", error)
    finally:
        room = meeting_rooms.get(meeting_id)
        if room:
            if active_participant:
                room["active"] = [x for x in room["active"] if x["participant_id"] != active_participant["participant_id"]]
                await broadcast_active(meeting_id, {
                    "type": "user_left",
                    "participant_id": active_participant["participant_id"],
                    "user_id": active_participant["user_id"],
                    "name": active_participant["name"],
                    "is_host": active_participant["is_host"],
                    "participants": len(room["active"]),
                })
            if waiting_participant:
                room["waiting"] = [x for x in room["waiting"] if x["participant_id"] != waiting_participant["participant_id"]]
            if not room["active"] and not room["waiting"]:
                meeting_rooms.pop(meeting_id, None)


@app.get("/health")
def health_check():
    return {"status": "ok", "service": "Null Meeting API"}


@app.get("/")
def home():
    return {"message": "PROJECT-X Backend is running 🚀", "version": "2.0"}


class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str


@app.post("/register")
def register(data: RegisterRequest, db: Session = Depends(get_db)):
    existing_user = db.query(User).filter(User.email == data.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    new_user = User(name=data.name, email=data.email, password=hash_password(data.password))
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return {"message": "Account created successfully", "user": {"id": new_user.id, "name": new_user.name, "email": new_user.email}}


class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/login")
def login(data: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == data.email).first()
    if not user or not verify_password(data.password, user.password):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_access_token({"user_id": user.id, "email": user.email})
    return {
        "message": "Login successful",
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": user.id, "name": user.name, "email": user.email}
    }


def get_user_id(credentials: HTTPAuthorizationCredentials = Depends(security)):
    user_id = decode_access_token(credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user_id


@app.get("/me")
def get_current_user(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"message": "User is logged in", "user": {"id": user.id, "name": user.name, "email": user.email}}


@app.post("/meetings")
def create_meeting(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    while True:
        meeting_id = f"{random.randint(100,999)} {random.randint(100,999)} {random.randint(100,999)}"
        if not db.query(Meeting).filter(Meeting.meeting_id == meeting_id).first():
            break
    new_meeting = Meeting(meeting_id=meeting_id, host_id=user.id)
    db.add(new_meeting)
    db.commit()
    db.refresh(new_meeting)
    return {"message": "Meeting created successfully", "meeting": {"id": new_meeting.id, "meeting_id": new_meeting.meeting_id, "host_id": new_meeting.host_id, "created_at": new_meeting.created_at}}


class JoinMeetingRequest(BaseModel):
    meeting_id: str


@app.post("/meetings/join")
def join_meeting(data: JoinMeetingRequest, user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    meeting = db.query(Meeting).filter(Meeting.meeting_id == data.meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return {"message": "Join request accepted", "meeting": {"meeting_id": meeting.meeting_id, "host_id": meeting.host_id, "joined_user_id": user_id, "waiting_room": False}}
import os
import random
from datetime import datetime
from typing import Optional

from fastapi import FastAPI, Depends, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session
from jose import jwt, JWTError

from database import engine, Base, get_db
from models import User
from meeting_model import Meeting
from auth import verify_password, hash_password, create_access_token, SECRET_KEY, ALGORITHM

Base.metadata.create_all(bind=engine)

app = FastAPI(title="Null Meeting API", version="3.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

security = HTTPBearer()
meeting_rooms: dict = {}


def decode_access_token(token: str) -> Optional[int]:
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("user_id")
        return int(user_id) if user_id is not None else None
    except (JWTError, ValueError, TypeError):
        return None


def get_room(meeting_id: str) -> dict:
    return meeting_rooms.setdefault(meeting_id, {
        "active": [],
        "waiting": [],
        "locked": False,
        "waiting_room": False,
        "chat_disabled": False,
        "screen_share_host_only": False,
        "spotlight_id": None,
        "ended": False,
    })


def public_participant(p: dict) -> dict:
    return {
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
        "is_cohost": p.get("is_cohost", False),
        "raised_hand": p.get("raised_hand", False),
        "muted": p.get("muted", False),
        "camera_off": p.get("camera_off", True),
        "screen_sharing": p.get("screen_sharing", False),
    }


def public_waiting(p: dict) -> dict:
    return {
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
    }


def can_moderate(p: dict) -> bool:
    return bool(p.get("is_host") or p.get("is_cohost"))


async def send_json_safe(ws: WebSocket, data: dict) -> bool:
    try:
        await ws.send_json(data)
        return True
    except Exception:
        return False


async def broadcast_active(meeting_id: str, data: dict, exclude: Optional[str] = None):
    room = meeting_rooms.get(meeting_id)
    if not room:
        return
    for p in list(room["active"]):
        if exclude and p["participant_id"] == exclude:
            continue
        await send_json_safe(p["websocket"], data)


async def send_room_info(p: dict, meeting_id: str):
    room = meeting_rooms[meeting_id]
    roster = [public_participant(x) for x in room["active"]]
    await send_json_safe(p["websocket"], {
        "type": "room_info",
        "meeting_id": meeting_id,
        "participant_id": p["participant_id"],
        "user_id": p["user_id"],
        "name": p["name"],
        "is_host": p["is_host"],
        "is_cohost": p.get("is_cohost", False),
        "host_id": p["host_id"],
        "participants": len(room["active"]),
        "locked": room["locked"],
        "waiting_room": room["waiting_room"],
        "chat_disabled": room["chat_disabled"],
        "screen_share_host_only": room["screen_share_host_only"],
        "spotlight_id": room["spotlight_id"],
        "waiting_list": [public_waiting(w) for w in room["waiting"]] if can_moderate(p) else [],
        "participant_details": roster,
        "existing_participants": [
            x["participant_id"] for x in room["active"] if x["participant_id"] != p["participant_id"]
        ],
        "existing_participant_details": [
            x for x in roster if x["participant_id"] != p["participant_id"]
        ],
    })


@app.websocket("/ws/{meeting_id}")
async def meeting_websocket(websocket: WebSocket, meeting_id: str):
    token = websocket.query_params.get("token")
    if not token:
        await websocket.close(code=1008)
        return

    user_id = decode_access_token(token)
    if user_id is None:
        await websocket.close(code=1008)
        return

    db = next(get_db())
    active_participant = None
    waiting_participant = None
    admitted = False

    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            await websocket.close(code=1008)
            return

        meeting = db.query(Meeting).filter(Meeting.meeting_id == meeting_id).first()
        if not meeting:
            await websocket.close(code=1008)
            return

        room = get_room(meeting_id)
        if room["ended"]:
            await websocket.accept()
            await websocket.send_json({"type": "end_meeting", "message": "This meeting has ended."})
            await websocket.close(code=1000)
            return

        is_host = meeting.host_id == user.id
        await websocket.accept()

        # Remove stale duplicate connection for same user_id on reconnect
        for stale in [x for x in room["active"] if x["user_id"] == user.id]:
            room["active"].remove(stale)
            try:
                await stale["websocket"].close(code=1000)
            except Exception:
                pass
            await broadcast_active(meeting_id, {
                "type": "user_left",
                "participant_id": stale["participant_id"],
                "user_id": stale["user_id"],
                "name": stale["name"],
                "participants": len(room["active"]),
            })

        participant_id = str(random.randint(100000, 999999))
        used_ids = {p["participant_id"] for p in room["active"] + room["waiting"]}
        while participant_id in used_ids:
            participant_id = str(random.randint(100000, 999999))

        base = {
            "participant_id": participant_id,
            "user_id": user.id,
            "name": user.name,
            "email": user.email,
            "is_host": is_host,
            "is_cohost": False,
            "host_id": meeting.host_id,
            "websocket": websocket,
            "raised_hand": False,
            "muted": False,
            "camera_off": True,
            "screen_sharing": False,
        }

        if not is_host and room["locked"]:
            await websocket.send_json({
                "type": "rejected",
                "message": "This meeting is locked by the host.",
            })
            await websocket.close(code=1000)
            return

        must_wait = (not is_host) and room["waiting_room"]

        if must_wait:
            waiting_participant = base
            room["waiting"].append(waiting_participant)
            await websocket.send_json({
                "type": "waiting_room",
                "meeting_id": meeting_id,
                "participant_id": participant_id,
                "name": user.name,
                "message": "Waiting for the host to let you in...",
            })
            for mod in [x for x in room["active"] if can_moderate(x)]:
                await send_json_safe(mod["websocket"], {
                    "type": "join_request",
                    "participant_id": participant_id,
                    "user_id": user.id,
                    "name": user.name,
                    "waiting": [public_waiting(w) for w in room["waiting"]],
                })
        else:
            active_participant = base
            room["active"].append(active_participant)
            admitted = True
            await send_room_info(active_participant, meeting_id)
            await broadcast_active(meeting_id, {
                "type": "user_joined",
                "participant_id": participant_id,
                "user_id": user.id,
                "name": user.name,
                "is_host": is_host,
                "is_cohost": False,
                "participants": len(room["active"]),
            }, exclude=participant_id)

        while True:
            message = await websocket.receive_json()
            message_type = message.get("type")
            target_id = message.get("target_id")

            # Keep-alive heartbeat for mobile networks & cloud proxies
            if message_type in {"ping", "heartbeat"}:
                await send_json_safe(websocket, {"type": "pong", "ts": datetime.utcnow().isoformat()})
                continue

            if not admitted:
                current_active = next(
                    (x for x in room["active"] if x["participant_id"] == participant_id),
                    None,
                )
                if current_active:
                    active_participant = current_active
                    waiting_participant = None
                    admitted = True

            if not admitted:
                if message_type == "leave_waiting":
                    break
                continue

            room = meeting_rooms.get(meeting_id)
            if not room or not active_participant:
                break

            message["sender_id"] = participant_id
            message["sender_user_id"] = user.id
            message["sender_name"] = user.name
            message["sender_is_host"] = active_participant["is_host"]
            message["sender_is_cohost"] = active_participant["is_cohost"]

            mod_actions = {
                "mute_participant",
                "mute_all",
                "remove_participant",
                "lock_meeting",
                "end_meeting",
                "admit_participant",
                "admit_all",
                "reject_participant",
                "waiting_room_toggle",
                "toggle_chat_lock",
                "toggle_screen_lock",
                "spotlight_participant",
                "promote_cohost",
                "lower_all_hands",
            }
            if message_type in mod_actions and not can_moderate(active_participant):
                await send_json_safe(websocket, {
                    "type": "error",
                    "message": "Only the host or co-host can perform this action.",
                })
                continue

            # --- HOST / MODERATOR CONTROLS ---
            if message_type == "admit_participant":
                pending = next((x for x in room["waiting"] if x["participant_id"] == target_id), None)
                if pending:
                    room["waiting"] = [x for x in room["waiting"] if x["participant_id"] != target_id]
                    room["active"].append(pending)
                    await send_room_info(pending, meeting_id)
                    await send_json_safe(pending["websocket"], {"type": "admitted"})
                    await broadcast_active(meeting_id, {
                        "type": "user_joined",
                        "participant_id": pending["participant_id"],
                        "user_id": pending["user_id"],
                        "name": pending["name"],
                        "is_host": False,
                        "is_cohost": False,
                        "participants": len(room["active"]),
                    }, exclude=pending["participant_id"])
                for mod in [x for x in room["active"] if can_moderate(x)]:
                    await send_json_safe(mod["websocket"], {
                        "type": "waiting_updated",
                        "waiting": [public_waiting(x) for x in room["waiting"]],
                    })
                continue

            if message_type == "admit_all":
                for pending in list(room["waiting"]):
                    room["waiting"].remove(pending)
                    room["active"].append(pending)
                    await send_room_info(pending, meeting_id)
                    await send_json_safe(pending["websocket"], {"type": "admitted"})
                    await broadcast_active(meeting_id, {
                        "type": "user_joined",
                        "participant_id": pending["participant_id"],
                        "user_id": pending["user_id"],
                        "name": pending["name"],
                        "is_host": False,
                        "is_cohost": False,
                        "participants": len(room["active"]),
                    }, exclude=pending["participant_id"])
                for mod in [x for x in room["active"] if can_moderate(x)]:
                    await send_json_safe(mod["websocket"], {"type": "waiting_updated", "waiting": []})
                continue

            if message_type == "reject_participant":
                pending = next((x for x in room["waiting"] if x["participant_id"] == target_id), None)
                if pending:
                    room["waiting"].remove(pending)
                    await send_json_safe(pending["websocket"], {
                        "type": "rejected",
                        "message": "The host declined your request to join.",
                    })
                    try:
                        await pending["websocket"].close(code=1000)
                    except Exception:
                        pass
                for mod in [x for x in room["active"] if can_moderate(x)]:
                    await send_json_safe(mod["websocket"], {
                        "type": "waiting_updated",
                        "waiting": [public_waiting(x) for x in room["waiting"]],
                    })
                continue

            if message_type == "waiting_room_toggle":
                room["waiting_room"] = bool(message.get("enabled", True))
                await broadcast_active(meeting_id, {
                    "type": "room_security_updated",
                    "waiting_room": room["waiting_room"],
                    "locked": room["locked"],
                    "chat_disabled": room["chat_disabled"],
                    "screen_share_host_only": room["screen_share_host_only"],
                })
                continue

            if message_type == "lock_meeting":
                room["locked"] = bool(message.get("locked", False))
                await broadcast_active(meeting_id, {
                    "type": "room_security_updated",
                    "waiting_room": room["waiting_room"],
                    "locked": room["locked"],
                    "chat_disabled": room["chat_disabled"],
                    "screen_share_host_only": room["screen_share_host_only"],
                })
                continue

            if message_type == "toggle_chat_lock":
                room["chat_disabled"] = bool(message.get("disabled", False))
                await broadcast_active(meeting_id, {
                    "type": "room_security_updated",
                    "waiting_room": room["waiting_room"],
                    "locked": room["locked"],
                    "chat_disabled": room["chat_disabled"],
                    "screen_share_host_only": room["screen_share_host_only"],
                })
                continue

            if message_type == "toggle_screen_lock":
                room["screen_share_host_only"] = bool(message.get("host_only", False))
                await broadcast_active(meeting_id, {
                    "type": "room_security_updated",
                    "waiting_room": room["waiting_room"],
                    "locked": room["locked"],
                    "chat_disabled": room["chat_disabled"],
                    "screen_share_host_only": room["screen_share_host_only"],
                })
                continue

            if message_type == "spotlight_participant":
                room["spotlight_id"] = target_id or None
                await broadcast_active(meeting_id, {
                    "type": "spotlight_updated",
                    "spotlight_id": room["spotlight_id"],
                })
                continue

            if message_type == "promote_cohost":
                if not is_host:
                    continue
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target and not target["is_host"]:
                    target["is_cohost"] = not target.get("is_cohost", False)
                    await broadcast_active(meeting_id, {
                        "type": "participant_state",
                        "participant_id": target_id,
                        "is_cohost": target["is_cohost"],
                    })
                continue

            if message_type == "mute_participant":
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target:
                    target["muted"] = True
                    await send_json_safe(target["websocket"], {"type": "force_mute", "by": user.name})
                    await broadcast_active(meeting_id, {
                        "type": "participant_state",
                        "participant_id": target_id,
                        "muted": True,
                    })
                continue

            if message_type == "mute_all":
                for p in room["active"]:
                    if p["participant_id"] != participant_id and not p["is_host"]:
                        p["muted"] = True
                        await send_json_safe(p["websocket"], {"type": "force_mute", "by": user.name})
                await broadcast_active(meeting_id, {
                    "type": "all_muted",
                    "by": user.name,
                    "exclude_id": participant_id,
                })
                continue

            if message_type == "lower_all_hands":
                for p in room["active"]:
                    p["raised_hand"] = False
                await broadcast_active(meeting_id, {"type": "all_hands_lowered"})
                continue

            if message_type == "remove_participant":
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target and not target["is_host"]:
                    await send_json_safe(target["websocket"], {
                        "type": "removed",
                        "message": "The host removed you from the meeting.",
                    })
                    try:
                        await target["websocket"].close(code=1000)
                    except Exception:
                        pass
                continue

            if message_type == "end_meeting":
                if not is_host:
                    continue
                room["ended"] = True
                for p in list(room["active"]) + list(room["waiting"]):
                    await send_json_safe(p["websocket"], {
                        "type": "end_meeting",
                        "message": "The host ended the meeting for everyone.",
                    })
                    try:
                        await p["websocket"].close(code=1000)
                    except Exception:
                        pass
                room["active"].clear()
                room["waiting"].clear()
                break

            # --- PARTICIPANT STATE UPDATES ---
            if message_type == "media_state":
                active_participant["muted"] = bool(message.get("muted", active_participant["muted"]))
                active_participant["camera_off"] = bool(message.get("camera_off", active_participant["camera_off"]))
                active_participant["screen_sharing"] = bool(message.get("screen_sharing", False))
                await broadcast_active(meeting_id, {
                    "type": "participant_state",
                    "participant_id": participant_id,
                    "muted": active_participant["muted"],
                    "camera_off": active_participant["camera_off"],
                    "screen_sharing": active_participant["screen_sharing"],
                }, exclude=participant_id)
                continue

            if message_type == "raise_hand":
                active_participant["raised_hand"] = bool(message.get("raised", False))
                await broadcast_active(meeting_id, {
                    "type": "participant_state",
                    "participant_id": participant_id,
                    "raised_hand": active_participant["raised_hand"],
                    "name": user.name,
                })
                continue

            if message_type == "chat":
                if room["chat_disabled"] and not can_moderate(active_participant):
                    await send_json_safe(websocket, {
                        "type": "error",
                        "message": "Chat is currently disabled by the host.",
                    })
                    continue

            # --- DIRECT OR BROADCAST SIGNALING (offer, answer, ice-candidate, chat, reaction) ---
            if target_id:
                target = next((x for x in room["active"] if x["participant_id"] == target_id), None)
                if target:
                    await send_json_safe(target["websocket"], message)
            else:
                await broadcast_active(meeting_id, message, exclude=participant_id)

    except WebSocketDisconnect:
        pass
    except Exception as error:
        print("WebSocket error:", error)
    finally:
        room = meeting_rooms.get(meeting_id)
        if room:
            if active_participant and active_participant in room["active"]:
                room["active"].remove(active_participant)
                if room["spotlight_id"] == active_participant["participant_id"]:
                    room["spotlight_id"] = None
                await broadcast_active(meeting_id, {
                    "type": "user_left",
                    "participant_id": active_participant["participant_id"],
                    "user_id": active_participant["user_id"],
                    "name": active_participant["name"],
                    "participants": len(room["active"]),
                })
            if waiting_participant and waiting_participant in room["waiting"]:
                room["waiting"].remove(waiting_participant)
                for mod in [x for x in room["active"] if can_moderate(x)]:
                    await send_json_safe(mod["websocket"], {
                        "type": "waiting_updated",
                        "waiting": [public_waiting(w) for w in room["waiting"]],
                    })
            if not room["active"] and not room["waiting"]:
                meeting_rooms.pop(meeting_id, None)


@app.get("/")
def home():
    return {"message": "Null Meeting API is running", "version": "3.0"}


@app.get("/health")
def health():
    return {"status": "ok", "active_rooms": len(meeting_rooms)}


@app.get("/ice-servers")
def get_ice_servers():
    servers = [
        {"urls": "stun:stun.l.google.com:19302"},
        {"urls": "stun:stun1.l.google.com:19302"},
        {"urls": "stun:stun2.l.google.com:19302"},
    ]
    turn_url = os.getenv("TURN_URL")
    turn_user = os.getenv("TURN_USERNAME")
    turn_pass = os.getenv("TURN_PASSWORD")
    if turn_url and turn_user and turn_pass:
        servers.append({
            "urls": turn_url,
            "username": turn_user,
            "credential": turn_pass,
        })
    return {"iceServers": servers}


class RegisterRequest(BaseModel):
    name: str
    email: str
    password: str


@app.post("/register")
def register(data: RegisterRequest, db: Session = Depends(get_db)):
    existing_user = db.query(User).filter(User.email == data.email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    new_user = User(name=data.name, email=data.email, password=hash_password(data.password))
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return {
        "message": "Account created successfully",
        "user": {"id": new_user.id, "name": new_user.name, "email": new_user.email},
    }


class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/login")
def login(data: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == data.email).first()
    if not user or not verify_password(data.password, user.password):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_access_token({"user_id": user.id, "email": user.email})
    return {
        "message": "Login successful",
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": user.id, "name": user.name, "email": user.email},
    }


def get_user_id(credentials: HTTPAuthorizationCredentials = Depends(security)) -> int:
    user_id = decode_access_token(credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user_id


@app.get("/me")
def get_current_user(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {"message": "User is logged in", "user": {"id": user.id, "name": user.name, "email": user.email}}


@app.post("/meetings")
def create_meeting(user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    while True:
        meeting_id = f"{random.randint(100,999)} {random.randint(100,999)} {random.randint(100,999)}"
        if not db.query(Meeting).filter(Meeting.meeting_id == meeting_id).first():
            break
    new_meeting = Meeting(meeting_id=meeting_id, host_id=user.id)
    db.add(new_meeting)
    db.commit()
    db.refresh(new_meeting)
    return {
        "message": "Meeting created successfully",
        "meeting": {
            "id": new_meeting.id,
            "meeting_id": new_meeting.meeting_id,
            "host_id": new_meeting.host_id,
            "created_at": new_meeting.created_at,
        },
    }


class JoinMeetingRequest(BaseModel):
    meeting_id: str


@app.post("/meetings/join")
def join_meeting(data: JoinMeetingRequest, user_id: int = Depends(get_user_id), db: Session = Depends(get_db)):
    meeting = db.query(Meeting).filter(Meeting.meeting_id == data.meeting_id).first()
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    room = meeting_rooms.get(meeting.meeting_id)
    if room and room.get("locked") and meeting.host_id != user_id:
        raise HTTPException(status_code=403, detail="This meeting is locked by the host")
    return {
        "message": "Join request accepted",
        "meeting": {
            "meeting_id": meeting.meeting_id,
            "host_id": meeting.host_id,
            "joined_user_id": user_id,
            "waiting_room": bool(room.get("waiting_room")) if room else False,
        },
    }
