import asyncio
import hashlib
import hmac
import ipaddress
import json
import re
import os
import sqlite3
import ssl
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

HOST = os.environ.get("HA_URL", "").rstrip("/")
TOKEN = os.environ.get("HA_ACCESS_TOKEN", "")
SECURITY_PIN = os.environ.get("HUB_SECURITY_PIN", "")
SECURITY_ENTITY = os.environ.get("HUB_SECURITY_ENTITY", "alarm_control_panel.alarmo")
SECURITY_ACTIONS = frozenset(("arm_home", "arm_away", "arm_night", "arm_vacation", "arm_custom_bypass", "alarm_disarm"))
SECURITY_ATTEMPTS = []
CAMERA_ENTITIES = frozenset(
    value.strip() for value in os.environ.get("HUB_CAMERA_ENTITIES", "").split(",")
    if re.fullmatch(r"camera\.[a-z0-9_]+", value.strip())
)
SLEEP_SOUNDS = ("None", "White", "Pink", "Brown", "Rain", "Ocean", "Brook",
                "Wind", "Fire", "Crickets", "Fan", "Cabin")
ALARM_EVENTS = frozenset("esphome.alarm_" + name for name in ("ringing", "snoozed", "stopped"))
CALENDAR_ENTITIES = frozenset(
    value.strip() for value in os.environ.get("HUB_CALENDAR_ENTITIES", "").split(",")
    if re.fullmatch(r"calendar\.[a-z0-9_]+", value.strip())
)
REMINDER_LISTS = {}
for pair in os.environ.get("HUB_REMINDER_LISTS", "").split(","):
    device_id, _, entity = pair.strip().partition("=")
    if re.fullmatch(r"[0-9a-f]{32}", device_id) and re.fullmatch(r"todo\.[a-z0-9_]+", entity):
        REMINDER_LISTS[device_id] = entity
REMINDER_LISTS = {device: entity for device, entity in REMINDER_LISTS.items()
                  if list(REMINDER_LISTS.values()).count(entity) == 1}
IMMICH_URL = os.environ.get("HUB_IMMICH_URL", "").rstrip("/")
IMMICH_KEY = os.environ.get("HUB_IMMICH_API_KEY", "")
UUID_PATTERN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
IMMICH_ALBUMS = tuple(dict.fromkeys(item.strip() for item in os.environ.get("HUB_IMMICH_ALBUMS", "").split(",")
                                  if UUID_PATTERN.fullmatch(item.strip())))[:8]
IMMICH_DISPLAYS = frozenset(item.strip() for item in os.environ.get("HUB_IMMICH_DISPLAYS", "").split(",")
                            if re.fullmatch(r"[0-9a-f]{32}", item.strip()))
INTERCOM_DISCOVERY = """
{%- set found = namespace(devices=[]) -%}
{%- set sound_entities = states.select | selectattr('entity_id', 'search', '_white_noise_layer_[12]$') | list -%}
{%- set wake_buttons = states.button | selectattr('entity_id', 'search', '_assistant_[12]_wake$') | list -%}
{%- for s in states.sensor if s.entity_id.endswith('_ip_address') and s.state not in ['unknown', 'unavailable'] -%}
  {%- if device_attr(s.entity_id, 'manufacturer') | lower in ['lanovo', 'echolocal'] and s.entity_id in integration_entities('esphome') -%}
    {%- set sats = namespace(ids=[]) -%}
    {%- for entity in device_entities(device_id(s.entity_id)) if entity.startswith('assist_satellite.') and states(entity) not in ['unknown', 'unavailable'] -%}
      {%- set sats.ids = sats.ids + [entity] -%}
    {%- endfor -%}
    {%- set layers = namespace(items=[]) -%}
    {%- for sound in sound_entities if device_id(sound.entity_id) == device_id(s.entity_id) or device_attr(sound.entity_id, 'via_device_id') == device_id(s.entity_id) -%}
      {%- set layers.items = layers.items + [[sound.entity_id[-1], sound.entity_id]] -%}
    {%- endfor -%}
    {%- set wake = namespace(ids=[]) -%}
    {%- for button in wake_buttons | sort(attribute='entity_id') if button.state != 'unavailable' and (device_id(button.entity_id) == device_id(s.entity_id) or device_attr(button.entity_id, 'via_device_id') == device_id(s.entity_id)) -%}
      {%- set wake.ids = wake.ids + [button.entity_id] -%}
    {%- endfor -%}
    {%- set found.devices = found.devices + [[s.state, device_attr(s.entity_id, 'name'), sats.ids | first | default(none), layers.items, device_id(s.entity_id), wake.ids | first | default(none)]] -%}
  {%- endif -%}
{%- endfor -%}
{{ found.devices | to_json }}
"""

def normalized_address(value):
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address

def match_intercom_device(remote, devices):
    if not remote:
        return None
    address = normalized_address(remote)
    matches = set()
    for reported, name, satellite, layers, device_id, wake in devices:
        if not isinstance(name, str):
            continue
        for item in reported.split(","):
            try:
                if normalized_address(item.strip()) == address:
                    source = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
                    if source:
                        matches.add((source, satellite, tuple(map(tuple, layers)), device_id, wake))
            except ValueError:
                continue
    return next(iter(matches)) if len(matches) == 1 else None

async def discover_intercom_devices(session):
    try:
        async with session.post(
            HOST + "/api/template",
            headers={"Authorization": "Bearer " + TOKEN},
            json={"template": INTERCOM_DISCOVERY},
            timeout=ClientTimeout(total=6),
        ) as response:
            response.raise_for_status()
            devices = json.loads(await response.text())
            return [device for device in devices if isinstance(device, list) and len(device) == 6] if isinstance(devices, list) else []
    except (ClientError, TimeoutError, ValueError):
        return []

async def discover_intercom_device(session, remote):
    return match_intercom_device(remote, await discover_intercom_devices(session))

async def discover_intercom_source(session, remote):
    device = await discover_intercom_device(session, remote)
    return device[0] if device else None
DISPLAY_NETWORKS = [
    ipaddress.ip_network(value.strip(), strict=False)
    for value in os.environ.get("HUB_LAN_NETWORKS", "").split(",")
    if value.strip()
]
HTML = Path(__file__).with_name("hub.html")

def authorize(request):
    if not request.remote or not any(
        ipaddress.ip_address(request.remote) in network for network in DISPLAY_NETWORKS
    ):
        raise web.HTTPForbidden(text="This display is not allowed.")
    if not HOST or not TOKEN:
        raise web.HTTPServiceUnavailable(text="Configure the Home Assistant connection in Arcane.")

async def index(request):
    authorize(request)
    return web.FileResponse(HTML, headers={"Cache-Control": "no-store"})

async def sleep_sounds(request):
    authorize(request)
    if request.method == "POST" and request.headers.get("Origin") != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden()
    try:
        async with ClientSession(timeout=ClientTimeout(total=12)) as session:
            device = await discover_intercom_device(session, request.remote)
            entities = dict(device[2]) if device else {}
            entities = {layer: entity for layer, entity in entities.items()
                        if layer in ("1", "2") and re.fullmatch(r"select\.[a-z0-9_]+_white_noise_layer_[12]", entity)}
            if not entities:
                raise web.HTTPNotFound()
            headers = {"Authorization": "Bearer " + TOKEN}
            if request.method == "POST":
                data = await request.json()
                layer = data.get("layer") if isinstance(data, dict) else None
                option = data.get("option") if isinstance(data, dict) else None
                if not isinstance(layer, str) or layer not in entities or option not in SLEEP_SOUNDS:
                    raise web.HTTPBadRequest()
                async with session.post(HOST + "/api/services/select/select_option",
                                        headers=headers, allow_redirects=False,
                                        json={"entity_id": entities[layer], "option": option}) as reply:
                    reply.raise_for_status()
                return web.Response(status=204)
            async def read_layer(layer, entity):
                async with session.get(HOST + "/api/states/" + entity, headers=headers, allow_redirects=False) as reply:
                    reply.raise_for_status()
                    result = await reply.json()
                options = result.get("attributes", {}).get("options", [])
                return {"layer": layer, "value": result.get("state"),
                        "options": [option for option in SLEEP_SOUNDS if option in options]}
            return web.json_response(await asyncio.gather(*(read_layer(layer, entity) for layer, entity in sorted(entities.items()))),
                                     headers={"Cache-Control": "no-store"})
    except (ClientError, TimeoutError, ValueError):
        raise web.HTTPBadGateway() from None

async def calendar_events(request):
    authorize(request)
    entity = request.query.get("entity", "")
    if entity not in CALENDAR_ENTITIES:
        raise web.HTTPForbidden()
    try:
        start = datetime.fromisoformat(request.query.get("start", ""))
        end = datetime.fromisoformat(request.query.get("end", ""))
        if start.tzinfo is None or end.tzinfo is None or not timedelta() < end-start <= timedelta(days=43):
            raise ValueError
    except ValueError:
        raise web.HTTPBadRequest() from None
    try:
        async with ClientSession(timeout=ClientTimeout(total=12)) as session:
            async with session.get(
                HOST + "/api/calendars/" + entity,
                params={"start": start.isoformat(), "end": end.isoformat()},
                headers={"Authorization": "Bearer " + TOKEN},
                allow_redirects=False,
            ) as response:
                response.raise_for_status()
                events = await response.json()
        return web.json_response(
            [{key: event.get(key) for key in ("summary", "start", "end")} for event in events[:300]],
            headers={"Cache-Control": "no-store"},
        )
    except (ClientError, TimeoutError, ValueError):
        raise web.HTTPBadGateway() from None

async def forecast_audio(request):
    authorize(request)
    if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden()
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest() from None
    message = data.get("message") if isinstance(data, dict) else None
    if not isinstance(message, str) or not 0 < len(message.strip()) <= 1400:
        raise web.HTTPBadRequest()
    try:
        async with ClientSession(timeout=ClientTimeout(total=90)) as session:
            authorization = {"Authorization": "Bearer " + TOKEN}
            device = await discover_intercom_device(session, request.remote)
            path = await tts_media_path(session, authorization, message)
            if device and isinstance(device[1], str) and re.fullmatch(r"assist_satellite\.[a-z0-9_]+", device[1]):
                await announce_on_satellite(session, authorization, device[1], path)
                return web.Response(status=204)
            async with session.get(HOST + path, allow_redirects=False) as audio:
                if audio.status != 200 or not audio.content_type.startswith("audio/"):
                    raise web.HTTPBadGateway()
                chunks = bytearray()
                async for chunk in audio.content.iter_chunked(65536):
                    chunks.extend(chunk)
                    if len(chunks) > 8 * 1024 * 1024:
                        raise web.HTTPBadGateway()
                return web.Response(body=bytes(chunks), content_type=audio.content_type,
                                    headers={"Cache-Control": "no-store"})
    except (ClientError, TimeoutError, ValueError):
        raise web.HTTPBadGateway() from None

async def tts_media_path(session, headers, message):
    async with session.post(HOST + "/api/tts_get_url", headers=headers,
                            json={"engine_id": "tts.chatterbox_turbo", "message": message, "cache": True},
                            allow_redirects=False) as response:
        response.raise_for_status()
        path = (await response.json()).get("path", "")
    if not isinstance(path, str) or not re.fullmatch(r"/api/tts_proxy/[A-Za-z0-9_.-]+", path):
        raise ValueError("Invalid TTS media path")
    return path

async def announce_on_satellite(session, headers, entity, path):
    async with session.post(HOST + "/api/services/assist_satellite/announce", headers=headers,
                            json={"entity_id": entity, "media_id": HOST + path, "preannounce": False},
                            allow_redirects=False) as response:
        response.raise_for_status()

def timed_reminders(items):
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        uid, title, due = (item.get(key) for key in ("uid", "summary", "due"))
        if not all(isinstance(value, str) and value for value in (uid, title, due)):
            continue
        try:
            when = datetime.fromisoformat(due)
            if when.utcoffset() is None:
                continue
            millis = int(when.timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            continue
        result.append({"id": uid, "title": title[:200], "due": millis})
    return sorted(result, key=lambda item: item["due"])[:100]

def reminder_action(data):
    if not isinstance(data, dict):
        raise web.HTTPBadRequest()
    operation = data.get("operation")
    uid = data.get("id")
    if operation in ("edit", "delete", "dismiss") and (not isinstance(uid, str) or not 0 < len(uid) <= 256):
        raise web.HTTPBadRequest()
    if operation == "delete":
        return "remove_item", {"item": uid}
    if operation == "dismiss":
        return "update_item", {"item": uid, "status": "completed"}
    title, due = data.get("title"), data.get("due")
    if (operation not in ("add", "edit") or not isinstance(title, str) or not 0 < len(title.strip()) <= 200
            or type(due) is not int or not time.time() * 1000 < due < 4_102_444_800_000):
        raise web.HTTPBadRequest()
    when = datetime.fromtimestamp(due / 1000, timezone.utc).isoformat()
    if operation == "edit":
        return "update_item", {"item": uid, "rename": title.strip(), "due_datetime": when}
    return "add_item", {"item": title.strip(), "due_datetime": when}

REMINDER_DB = Path(os.environ.get("HUB_REMINDER_DB", "/data/reminder-deliveries.db"))

def reminder_receipts(device_id):
    with closing(sqlite3.connect(REMINDER_DB)) as database:
        database.execute("CREATE TABLE IF NOT EXISTS delivery (device TEXT, uid TEXT, due INTEGER, "
                         "PRIMARY KEY(device, uid, due))")
        return set(database.execute("SELECT uid, due FROM delivery WHERE device = ?", (device_id,)))

def save_reminder_receipt(device_id, item):
    with closing(sqlite3.connect(REMINDER_DB)) as database, database:
        database.execute("INSERT OR IGNORE INTO delivery VALUES (?, ?, ?)", (device_id, item["id"], item["due"]))

async def fetch_timed_reminders(session, entity):
    async with session.post(HOST + "/api/services/todo/get_items?return_response",
                            json={"entity_id": entity, "status": "needs_action"},
                            allow_redirects=False) as response:
        response.raise_for_status()
        data = (await response.json()).get("service_response", {})
    return timed_reminders(data.get(entity, {}).get("items", []))

async def scheduled_reminder(session, headers, device_id, satellite):
    if not isinstance(satellite, str) or not re.fullmatch(r"assist_satellite\.[a-z0-9_]+", satellite):
        return
    try:
        items = await fetch_timed_reminders(session, REMINDER_LISTS[device_id])
        receipts = reminder_receipts(device_id)
        now = time.time() * 1000
        for item in items:
            if item["due"] > now or (item["id"], item["due"]) in receipts:
                continue
            path = await tts_media_path(session, headers, "Reminder: " + item["title"])
            await announce_on_satellite(session, headers, satellite, path)
            save_reminder_receipt(device_id, item)
            break
    except (ClientError, TimeoutError, ValueError, sqlite3.Error):
        return

async def reminder_scheduler():
    headers = {"Authorization": "Bearer " + TOKEN}
    async with ClientSession(timeout=ClientTimeout(total=45), headers=headers) as session:
        while True:
            devices = await discover_intercom_devices(session)
            targets = {}
            for _, _, satellite, _, device_id, _ in devices:
                if isinstance(device_id, str) and device_id in REMINDER_LISTS and isinstance(satellite, str):
                    targets.setdefault(device_id, set()).add(satellite)
            await asyncio.gather(*(scheduled_reminder(session, headers, device_id, next(iter(satellites)))
                                   for device_id, satellites in targets.items() if len(satellites) == 1))
            await asyncio.sleep(20)

async def reminder_scheduler_context(app):
    if not (REMINDER_LISTS and HOST and TOKEN):
        yield
        return
    REMINDER_DB.parent.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(reminder_scheduler())
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

async def home_assistant_reminders(request):
    authorize(request)
    if not REMINDER_LISTS:
        raise web.HTTPNotFound()
    if request.method == "POST" and request.headers.get("Origin") != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden()
    headers = {"Authorization": "Bearer " + TOKEN}
    try:
        async with ClientSession(timeout=ClientTimeout(total=10), headers=headers) as session:
            device = await discover_intercom_device(session, request.remote)
            entity = REMINDER_LISTS.get(device[3]) if device else None
            if not entity:
                raise web.HTTPNotFound()
            async with session.get(HOST + "/api/states/" + entity, allow_redirects=False) as response:
                response.raise_for_status()
                state = await response.json()
            features = state.get("attributes", {}).get("supported_features", 0)
            required = 1 | 2 | 4 | 32  # Create, delete, update and timed due dates.
            if type(features) is not int or features & required != required:
                raise web.HTTPConflict(text="This to-do list does not support timed reminders.")
            if request.method == "POST":
                try:
                    service, data = reminder_action(await request.json())
                except ValueError:
                    raise web.HTTPBadRequest() from None
                async with session.post(HOST + "/api/services/todo/" + service, json={"entity_id": entity, **data},
                                        allow_redirects=False) as response:
                    response.raise_for_status()
                return web.Response(status=204)
            receipts = reminder_receipts(device[3])
            items = await fetch_timed_reminders(session, entity)
            for item in items:
                item["announced"] = (item["id"], item["due"]) in receipts
            return web.json_response(items,
                                     headers={"Cache-Control": "no-store"})
    except (ClientError, TimeoutError, ValueError, sqlite3.Error):
        raise web.HTTPBadGateway() from None

READ_REQUESTS = {
    "get_states", "get_config", "get_services", "alarmo/sensors", "config/area_registry/list",
    "config/device_registry/list", "config/entity_registry/list",
}
SERVICE_FIELDS = {
    ("light", "turn_on"): {"brightness_pct", "rgb_color", "color_temp_kelvin"},
    ("light", "turn_off"): set(),
    ("climate", "set_temperature"): {"temperature", "target_temp_low", "target_temp_high"},
    ("climate", "set_hvac_mode"): {"hvac_mode"},
    ("cover", "toggle"): set(),
    ("lock", "lock"): set(),
    ("lock", "unlock"): set(),
    ("homeassistant", "toggle"): set(),
    ("media_player", "media_pause"): set(),
    ("media_player", "media_play"): set(),
    ("media_player", "media_next_track"): set(),
    ("media_player", "media_previous_track"): set(),
    ("media_player", "media_play_pause"): set(),
    ("media_player", "play_media"): {"media_content_id", "media_content_type"},
    ("scene", "turn_on"): set(),
    ("script", "turn_on"): set(),
    ("tts", "speak"): {"message", "media_player_entity_id"},
    ("assist_satellite", "announce"): {"message"},
    ("music_assistant", "search"): {"config_entry_id", "name", "limit"},
    ("music_assistant", "get_library"): {"config_entry_id", "media_type", "order_by", "limit"},
}
TOGGLE_DOMAINS = {"light", "switch", "fan", "input_boolean", "binary_sensor"}
ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")

def valid_targets(value, domains):
    targets = value if isinstance(value, list) else [value]
    return bool(targets) and all(
        isinstance(item, str) and ENTITY_ID.fullmatch(item)
        and item.split(".")[0] in domains for item in targets
    )

def allowed_alarm(action, data, reply):
    if not isinstance(data, dict):
        return False
    if action in ("list", "stop", "snooze"):
        return not data and reply == (action == "list")
    if action != "set" or not reply or data.keys() != {
        "id", "name", "time", "days", "enabled", "sound", "snooze_minutes",
        "volume", "ramp_seconds", "light_minutes"
    }:
        return False
    limits = {"id": 64, "name": 80, "time": 5, "days": 27, "sound": 80, "volume": 7}
    return (
        all(isinstance(data[key], str) and len(data[key]) <= limit for key, limit in limits.items())
        and bool(re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", data["time"]))
        and set(data["days"].split(",")) <= {"", "mon", "tue", "wed", "thu", "fri", "sat", "sun"}
        and data["volume"] in ("static", "gentle", "silent")
        and type(data["enabled"]) is bool
        and all(type(data[key]) is int and 0 <= data[key] <= limit for key, limit in
                {"snooze_minutes": 60, "ramp_seconds": 300, "light_minutes": 30}.items())
    )


def allowed(message, caller=None):
    if not isinstance(message, dict) or type(message.get("id")) is not int:
        return False
    kind = message.get("type")
    if not isinstance(kind, str):
        return False
    keys = message.keys() - {"type", "id"}
    if kind == "config_entries/get":
        return keys == {"domain"} and message["domain"] == "music_assistant"
    if kind in READ_REQUESTS:
        return not keys
    if kind == "subscribe_events":
        return keys == {"event_type"} and message["event_type"] == "state_changed"
    if kind == "weather/subscribe_forecast":
        return (keys == {"forecast_type", "entity_id"}
                and message["forecast_type"] in ("daily", "hourly")
                and valid_targets(message["entity_id"], {"weather"}))
    if kind != "call_service" or keys - {"domain", "service", "service_data", "return_response"}:
        return False
    domain, service = message.get("domain"), message.get("service")
    if not isinstance(domain, str) or not isinstance(service, str):
        return False
    if domain == "number":
        data = message.get("service_data")
        if (not caller or service != "set_value" or not isinstance(data, dict)
                or data.keys() != {"entity_id", "value"}):
            return False
        entity, value = data["entity_id"], data["value"]
        if type(value) not in (int, float) or not isinstance(entity, str):
            return False
        if entity == f"number.{caller}_detection_range":
            return value in (1, 2, 3, 4, 5)
        return (bool(re.fullmatch(r"number\." + re.escape(caller)
                    + r"_(?:screen_brightness|screen_night_mode_below|playback_(?:main|media|voice|alerts|feedback)_volume)", entity))
                and 0 <= value <= 100)
    if domain == "select":
        data = message.get("service_data")
        return (bool(caller) and service == "select_option"
                and isinstance(data, dict) and data.keys() == {"entity_id", "option"}
                and data["entity_id"] in (
                    f"select.{caller}_screen_idle_screen_after",
                    f"select.{caller}_screen_idle_visual_1",
                    f"select.{caller}_screen_idle_clock_face",
                    f"select.{caller}_screen_night_mode",
                    f"select.{caller}_screen_night_mode_after",
                    f"select.{caller}_screen_wake_gesture",
                    f"select.{caller}_screen_clock_format",
                    f"select.{caller}_screen_screen_saver_next_photo_every",
                    f"select.{caller}_screen_screen_saver_photo_fit",
                    f"select.{caller}_screen_screen_saver_photo_transition",
                )
                and isinstance(data["option"], str) and 1 <= len(data["option"]) <= 80)
    if domain == "switch":
        data = message.get("service_data")
        return (bool(caller) and service in ("turn_on", "turn_off")
                and isinstance(data, dict) and data.keys() == {"entity_id"}
                and data["entity_id"] in (
                    f"switch.{caller}_screen_auto_brightness",
                    f"switch.{caller}_screen_immich_photos",
                    f"switch.{caller}_wake_on_motion",
                    f"switch.{caller}_screen_weather_on_screen_saver",
                ))
    if domain == "calendar":
        data = message.get("service_data")
        if (service != "create_event" or message.get("return_response") is True
                or not isinstance(data, dict)
                or data.keys() not in (
                    {"entity_id", "summary", "start_date", "end_date"},
                    {"entity_id", "summary", "start_date_time", "end_date_time"},
                )):
            return False
        entity, summary = data["entity_id"], data["summary"]
        if (not isinstance(entity, str) or not valid_targets(entity, {"calendar"})
                or (CALENDAR_ENTITIES and entity not in CALENDAR_ENTITIES)
                or not isinstance(summary, str) or not 1 <= len(summary.strip()) <= 200):
            return False
        try:
            if "start_date_time" in data:
                start, end = data["start_date_time"], data["end_date_time"]
                if not all(isinstance(value, str) and 1 <= len(value) <= 40 for value in (start, end)):
                    return False
                start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
                return (start.utcoffset() is not None and end.utcoffset() is not None
                        and timedelta(0) < end - start <= timedelta(days=1))
            start, end = data["start_date"], data["end_date"]
            return (all(isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
                        for value in (start, end))
                    and datetime.fromisoformat(end) - datetime.fromisoformat(start) == timedelta(days=1))
        except ValueError:
            return False
    if domain == "weather":
        data = message.get("service_data")
        return (service == "get_forecasts" and message.get("return_response") is True
                and isinstance(data, dict) and data.keys() == {"entity_id", "type"}
                and isinstance(data["entity_id"], str) and valid_targets(data["entity_id"], {"weather"})
                and data["type"] in ("daily", "hourly"))
    if domain == "esphome":
        data = message.get("service_data")
        if caller and service == caller + "_timer_start":
            if (message.get("return_response") is not True or not isinstance(data, dict)
                    or data.keys() != {"duration", "label"}):
                return False
            duration, label = data["duration"], data["label"]
            return (isinstance(duration, str) and bool(re.fullmatch(r"[1-9][0-9]{0,4} seconds", duration))
                    and int(duration.split()[0]) <= 86400
                    and isinstance(label, str) and len(label) <= 80)
        if caller and service == caller + "_timer_cancel":
            return (message.get("return_response") is True and isinstance(data, dict) and data.keys() == {"id"}
                    and isinstance(data["id"], str) and bool(re.fullmatch(r"(?:local:)?[a-zA-Z0-9_-]{1,64}", data["id"]))
                    and data["id"] != "all")
        if caller and service.startswith(caller + "_alarm_"):
            return allowed_alarm(service[len(caller) + 7:], data, message.get("return_response") is True)
        return (
            caller is not None
            and service == caller + "_call"
            and keys == {"domain", "service", "service_data"}
            and isinstance(data, dict) and data.keys() == {"peer", "video"}
            and isinstance(data["peer"], str) and 0 < len(data["peer"].strip()) <= 128
            and type(data["video"]) is bool
        )
    fields = SERVICE_FIELDS.get((domain, service))
    data = message.get("service_data")
    if fields is None or not isinstance(data, dict):
        return False
    if domain == "music_assistant":
        return not (data.keys() - fields)
    if data.keys() - fields - {"entity_id"}:
        return False
    if domain == "climate" and service == "set_temperature":
        settings = data.keys() - {"entity_id"}
        if settings not in ({"temperature"}, {"target_temp_low", "target_temp_high"}):
            return False
        if any(type(data[key]) not in (int, float) or not -100 <= data[key] <= 300 for key in settings):
            return False
        if "target_temp_low" in data and data["target_temp_low"] > data["target_temp_high"]:
            return False
    if domain == "climate" and service == "set_hvac_mode" and data.get("hvac_mode") not in (
        "off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"
    ):
        return False
    if domain == "light" and service == "turn_on":
        for key, low, high in (("brightness_pct", 0, 100), ("color_temp_kelvin", 1000, 15000)):
            if key in data and (type(data[key]) is not int or not low <= data[key] <= high):
                return False
        if "rgb_color" in data:
            channels = data["rgb_color"]
            if ("color_temp_kelvin" in data or not isinstance(channels, list) or len(channels) != 3
                    or any(type(channel) is not int or not 0 <= channel <= 255 for channel in channels)):
                return False
    if domain == "tts" and not valid_targets(data.get("media_player_entity_id"), {"media_player"}):
        return False
    target = data.get("entity_id")
    if domain == "homeassistant":
        targets = target if isinstance(target, list) else [target]
        if any(isinstance(item, str) and item.startswith("switch.")
               and item.endswith(("_screen_auto_brightness", "_screen_immich_photos")) for item in targets):
            return False
    return valid_targets(target, TOGGLE_DOMAINS if domain == "homeassistant" else {domain})

def is_text_entity(entity_id):
    return isinstance(entity_id, str) and entity_id.startswith("text.")


def dashboard_payload(payload):
    if payload.get("type") == "event":
        event = payload.get("event", {})
        if (event.get("event_type") == "state_changed"
                and is_text_entity(event.get("data", {}).get("entity_id"))):
            return None
    result = payload.get("result")
    if payload.get("type") == "result" and isinstance(result, list):
        payload["result"] = [
            item for item in result
            if not (isinstance(item, dict) and "state" in item
                    and is_text_entity(item.get("entity_id")))
        ]
    return payload


async def socket(request):
    authorize(request)
    origin = request.headers.get("Origin")
    if origin != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden()
    async with ClientSession(timeout=ClientTimeout(total=None, connect=10)) as session:
        async with session.ws_connect(HOST + "/api/websocket", heartbeat=30, max_msg_size=32 * 1024 * 1024) as upstream:
            if (await upstream.receive_json(timeout=10)).get("type") != "auth_required":
                raise web.HTTPBadGateway()
            await upstream.send_json({"type": "auth", "access_token": TOKEN})
            if (await upstream.receive_json(timeout=10)).get("type") != "auth_ok":
                raise web.HTTPBadGateway(text="Home Assistant rejected the configured credential.")
            browser = web.WebSocketResponse(heartbeat=30)
            await browser.prepare(request)
            await browser.send_json({
                "type": "auth_ok", "ha_url": HOST,
                "calendar_entities": sorted(CALENDAR_ENTITIES),
                "security_controls": bool(request.secure and re.fullmatch(r"[0-9]{4,12}", SECURITY_PIN)
                                          and re.fullmatch(r"alarm_control_panel\.[a-z0-9_]+", SECURITY_ENTITY)),
                "security_entity": SECURITY_ENTITY,
                "camera_entities": sorted(CAMERA_ENTITIES),
                "music_assistant_url": os.environ.get("HUB_MUSIC_ASSISTANT_URL", ""),
                "navidrome_url": os.environ.get("HUB_NAVIDROME_URL", ""),
                "jellyfin_url": os.environ.get("HUB_JELLYFIN_URL", ""),
            })
            alarm_subscriptions = {}
            camera_sessions = {}

            async def relay(source, destination):
                async for message in source:
                    if message.type == WSMsgType.TEXT:
                        payload = dashboard_payload(json.loads(message.data))
                        if payload is None:
                            continue
                        if alarm_subscriptions or camera_sessions:
                            camera = camera_sessions.get(payload.get("id"))
                            if camera:
                                event = payload.get("event") or {}
                                if event.get("type") == "session":
                                    camera["session_id"] = event.get("session_id")
                                if payload.get("type") == "result" and not payload.get("success"):
                                    camera_sessions.pop(payload["id"], None)
                            if payload.get("type") == "event" and payload.get("id") in alarm_subscriptions:
                                data = payload["event"].get("data", {})
                                if data.get("device_id") != alarm_subscriptions[payload["id"]]:
                                    continue
                        await destination.send_json(payload)

            async def relay_commands():
                async for frame in browser:
                    if frame.type != WSMsgType.TEXT:
                        continue
                    try:
                        command = json.loads(frame.data)
                    except ValueError:
                        await browser.close(code=1007)
                        return
                    if isinstance(command, dict) and type(command.get("id")) is int:
                        kind = command.get("type")
                        entity = command.get("entity_id")
                        if isinstance(entity, str) and entity in CAMERA_ENTITIES:
                            if kind in ("camera/capabilities", "camera/webrtc/get_client_config") and command.keys() == {"id", "type", "entity_id"}:
                                await upstream.send_json(command)
                                continue
                            if (kind == "camera/webrtc/offer" and not camera_sessions
                                    and command.keys() == {"id", "type", "entity_id", "offer"}
                                    and isinstance(command["offer"], str) and len(command["offer"]) <= 65536):
                                camera_sessions[command["id"]] = {"entity_id": entity, "session_id": None}
                                await upstream.send_json(command)
                                continue
                            if (kind == "camera/webrtc/candidate"
                                    and command.keys() == {"id", "type", "entity_id", "session_id", "candidate"}
                                    and isinstance(command["session_id"], str) and isinstance(command["candidate"], dict)
                                    and any(s["entity_id"] == entity and s["session_id"] == command["session_id"]
                                            for s in camera_sessions.values())):
                                await upstream.send_json(command)
                                continue
                        if (kind == "unsubscribe_events" and command.keys() == {"id", "type", "subscription"}
                                and type(command["subscription"]) is int and command["subscription"] in camera_sessions):
                            camera_sessions.pop(command["subscription"])
                            await upstream.send_json(command)
                            continue
                    if (isinstance(command, dict) and command.get("type") == "hub/security_action"
                            and type(command.get("id")) is int
                            and command.keys() == {"id", "type", "action", "pin"}):
                        action, pin = command["action"], command["pin"]
                        outcome = "Security controls are unavailable."
                        if (request.secure and re.fullmatch(r"[0-9]{4,12}", SECURITY_PIN)
                                and re.fullmatch(r"alarm_control_panel\.[a-z0-9_]+", SECURITY_ENTITY)
                                and isinstance(action, str) and action in SECURITY_ACTIONS
                                and isinstance(pin, str) and re.fullmatch(r"[0-9]{4,12}", pin)):
                            now = time.monotonic()
                            SECURITY_ATTEMPTS[:] = [attempt for attempt in SECURITY_ATTEMPTS if now-attempt < 60]
                            if len(SECURITY_ATTEMPTS) >= 5:
                                outcome = "Too many attempts. Try again in one minute."
                            else:
                                SECURITY_ATTEMPTS.append(now)
                                outcome = "PIN was not accepted."
                                if hmac.compare_digest(pin, SECURITY_PIN):
                                    service = action if action == "alarm_disarm" else "alarm_" + action
                                    try:
                                        async with session.post(
                                            HOST + "/api/services/alarm_control_panel/" + service,
                                            headers={"Authorization": "Bearer " + TOKEN},
                                            json={"entity_id": SECURITY_ENTITY, "code": pin},
                                            allow_redirects=False, timeout=ClientTimeout(total=8)
                                        ) as response:
                                            outcome = ("Request sent. Check the panel status."
                                                       if 200 <= response.status < 300 else "Alarmo rejected the request.")
                                    except (ClientError, TimeoutError):
                                        outcome = "Could not reach Alarmo."
                        await browser.send_json({"type": "result", "id": command["id"],
                                                 "success": True, "result": outcome})
                        continue
                    if (isinstance(command, dict) and command.get("type") == "hub/intercom_source"
                            and type(command.get("id")) is int and command.keys() == {"type", "id"}):
                        source = await discover_intercom_source(session, request.remote)
                        await browser.send_json({"type": "result", "id": command["id"],
                                                 "success": True, "result": source})
                        continue
                    if (isinstance(command, dict) and command.get("type") == "hub/display_identity"
                            and type(command.get("id")) is int and command.keys() == {"type", "id"}):
                        device = await discover_intercom_device(session, request.remote)
                        identity = {"source": device[0], "device_id": device[3],
                                    "reminders_linked": device[3] in REMINDER_LISTS,
                                    "ambient_photos": immich_enabled(device[3])} if device else None
                        await browser.send_json({"type": "result", "id": command["id"],
                                                 "success": True, "result": identity})
                        continue
                    if (isinstance(command, dict) and command.get("type") == "hub/assistant_wake"
                            and type(command.get("id")) is int and command.keys() == {"type", "id"}):
                        device = await discover_intercom_device(session, request.remote)
                        button = device[4] if device else None
                        started = False
                        if isinstance(button, str) and re.fullmatch(r"button\.[a-z0-9_]+_assistant_[12]_wake", button):
                            try:
                                async with session.post(HOST + "/api/services/button/press",
                                                        headers={"Authorization": "Bearer " + TOKEN},
                                                        json={"entity_id": button}, allow_redirects=False,
                                                        timeout=ClientTimeout(total=5)) as response:
                                    started = 200 <= response.status < 300
                            except (ClientError, TimeoutError):
                                pass
                        await browser.send_json({"type": "result", "id": command["id"],
                                                 "success": True, "result": started})
                        continue
                    caller = None
                    if (isinstance(command, dict) and command.get("type") == "subscribe_events"
                            and command.keys() == {"type", "id", "event_type"}
                            and type(command["id"]) is int
                            and isinstance(command["event_type"], str)
                            and command["event_type"] in ALARM_EVENTS):
                        device = await discover_intercom_device(session, request.remote)
                        if device and len(alarm_subscriptions) < len(ALARM_EVENTS) and command["id"] not in alarm_subscriptions:
                            alarm_subscriptions[command["id"]] = device[3]
                            await upstream.send_json(command)
                            continue
                    if (isinstance(command, dict) and command.get("type") == "call_service"
                            and command.get("domain") in ("esphome", "number", "switch", "select")):
                        caller = await discover_intercom_source(session, request.remote)
                    if allowed(command, caller):
                        await upstream.send_json(command)
                    elif isinstance(command, dict) and type(command.get("id")) is int:
                        await browser.send_json({
                            "type": "result", "id": command["id"], "success": False,
                            "error": {"code": "not_allowed", "message": "Unavailable on this hub."},
                        })

            tasks = [
                asyncio.create_task(relay_commands()),
                asyncio.create_task(relay(upstream, browser)),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await browser.close()
            return browser

async def health(request):
    return web.Response(text="ok")

DEFAULT_NEWS_FEEDS = (
    ("prx-audio", "The World from PRX", "https://latest-edition.feed.theworld.org/", True),
    ("pbs-headlines", "PBS News headlines", "https://www.pbs.org/newshour/feeds/rss/headlines", False),
    ("pbs-audio", "PBS NewsHour segments", "https://www.pbs.org/newshour/feeds/rss/podcasts/segments", True),
    ("bbc-headlines", "BBC News", "https://feeds.bbci.co.uk/news/rss.xml", False),
    ("bbc-audio", "BBC Global News Podcast", "https://podcasts.files.bbci.co.uk/p02nq0gn.rss", True),
    ("npr-audio", "NPR News Now", "https://feeds.npr.org/500005/podcast.xml", True),
)

def configured_news_feeds(raw):
    if not raw:
        return DEFAULT_NEWS_FEEDS
    try:
        values = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(values, list):
        return ()
    feeds = {}
    for value in values[:8]:
        if not isinstance(value, dict):
            continue
        name, url, audio = (value.get(key) for key in ("name", "url", "audio"))
        if not isinstance(name, str) or not name.strip() or not isinstance(url, str) or type(audio) is not bool:
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.fragment:
            continue
        key = hashlib.sha256(url.encode()).hexdigest()[:16]
        feeds.setdefault(key, (key, name.strip()[:80], url, audio))
    return tuple(feeds.values())

NEWS_FEEDS = configured_news_feeds(os.environ.get("HUB_NEWS_FEEDS", ""))
NEWS_LIMIT = 2_500_000
news_lock = asyncio.Lock()
news_cache = {}

def parse_news_feed(payload, audio):
    xml = payload.decode("utf-8-sig")
    if "<!DOCTYPE" in xml.upper():
        return []
    entries = []
    for item in ElementTree.fromstring(xml).iterfind("./channel/item"):
        title = " ".join(item.findtext("title", "").split())[:240]
        if not title:
            continue
        entry = {"title": title}
        if audio:
            enclosure = item.find("enclosure")
            if enclosure is None or not enclosure.get("type", "").startswith("audio/"):
                continue
            url = enclosure.get("url", "")
            # The BBC RSS feed advertises a legacy HTTP redirect with a TLS equivalent.
            if url.startswith("http://open.live.bbc.co.uk/mediaselector/6/redir/"):
                url = "https://" + url[7:].replace("/proto/http/", "/proto/https/", 1)
            parts = urlsplit(url)
            if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
                continue
            entry["audio"] = url
        entries.append(entry)
        if len(entries) >= (1 if audio else 8):
            break
    return entries

async def read_news_feed(session, feed):
    key, name, url, audio = feed
    expires, cached = news_cache.get(key, (0, []))
    if expires > time.monotonic():
        return {"id": key, "name": name, "entries": cached}
    try:
        async with session.get(url) as response:
            response.raise_for_status()
            payload = bytearray()
            async for chunk in response.content.iter_chunked(32768):
                payload.extend(chunk)
                if len(payload) > NEWS_LIMIT:
                    raise ValueError("News feed exceeds size limit")
        entries = parse_news_feed(payload, audio)
    except (ClientError, asyncio.TimeoutError, ValueError, ElementTree.ParseError):
        entries = []
    news_cache[key] = (time.monotonic() + (300 if entries else 45), entries or cached)
    return {"id": key, "name": name, "entries": entries or cached}

async def news(request):
    async with news_lock:
        async with ClientSession(timeout=ClientTimeout(total=8)) as session:
            feeds = await asyncio.gather(*(read_news_feed(session, feed) for feed in NEWS_FEEDS))
    return web.json_response(feeds)

def immich_enabled(device):
    return bool(immich_connection(device))

def valid_immich_address(url):
    try:
        base = urlsplit(url)
        port = base.port
        return (base.scheme == "https" and bool(base.hostname) and (port is None or port > 0)
                and not (base.username or base.password or base.query or base.fragment)
                and not any(char.isspace() or char == "\\" for char in url))
    except (TypeError, ValueError):
        return False

IMMICH_DB = Path("/data/immich-connections.db")

def immich_connection(device):
    if not device:
        return None
    if IMMICH_DB.exists():
        with closing(sqlite3.connect(IMMICH_DB)) as database:
            if database.execute("SELECT 1 FROM sqlite_master WHERE name = 'immich_connection'").fetchone():
                row = database.execute("SELECT url, api_key FROM immich_connection WHERE device = ?", (device,)).fetchone()
            else:
                row = None
        if row:
            return (*row, ())
    if device in IMMICH_DISPLAYS and IMMICH_KEY and IMMICH_ALBUMS and valid_immich_address(IMMICH_URL):
        return IMMICH_URL, IMMICH_KEY, IMMICH_ALBUMS
    return None

def save_immich_connection(device, url, api_key):
    IMMICH_DB.parent.mkdir(parents=True, exist_ok=True)
    IMMICH_DB.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(IMMICH_DB)) as database, database:
        database.execute("CREATE TABLE IF NOT EXISTS immich_connection (device TEXT PRIMARY KEY, url TEXT, api_key TEXT)")
        database.execute("INSERT OR REPLACE INTO immich_connection VALUES (?, ?, ?)", (device, url, api_key))

ambient_cache = {}
ambient_lock = asyncio.Lock()
ambient_devices = {}
AMBIENT_HEADERS = {"Cache-Control": "no-store", "Cross-Origin-Resource-Policy": "same-origin"}

async def authorized_ambient_device(request):
    authorize(request)
    now = time.monotonic()
    expiry, identity = ambient_devices.get(request.remote, (0, None))
    if expiry <= now:
        async with ClientSession(timeout=ClientTimeout(total=8)) as session:
            device = await discover_intercom_device(session, request.remote)
        identity = device[3] if device else None
        if identity:
            if len(ambient_devices) >= 32:
                ambient_devices.clear()
            ambient_devices[request.remote] = (now + 45, identity)
    if not identity:
        raise web.HTTPNotFound()
    return identity

async def list_immich_albums(session, url):
    async with session.get(url + "/api/albums", allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError("Could not list Immich albums")
        albums = await response.json()
    if not isinstance(albums, list):
        raise ValueError("Invalid Immich album list")
    return [{"id": item["id"], "name": str(item.get("albumName") or "Album")[:120]}
            for item in albums if isinstance(item, dict) and isinstance(item.get("id"), str)
            and UUID_PATTERN.fullmatch(item["id"])]

async def immich_settings(request):
    if not request.secure:
        raise web.HTTPForbidden(text="Open the Hub over HTTPS to configure Immich.")
    device = await authorized_ambient_device(request)
    connection = immich_connection(device)
    if request.method == "GET":
        return web.json_response({"url": connection[0] if connection else "", "connected": bool(connection)},
                                 headers=AMBIENT_HEADERS)
    if request.headers.get("Origin") != f"{request.scheme}://{request.host}":
        raise web.HTTPForbidden()
    try:
        data = await request.json()
        url, key = data.get("url", ""), data.get("key", "")
        if not isinstance(url, str) or len(url) > 512 or not valid_immich_address(url):
            raise web.HTTPBadRequest(text="Enter a trusted HTTPS Immich address.")
        url = url.rstrip("/")
        if not key and connection and url == connection[0]:
            key = connection[1]
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,256}", key):
            raise web.HTTPBadRequest(text="Enter the Immich API key.")
        async with ClientSession(timeout=ClientTimeout(total=10), headers={"x-api-key": key}) as session:
            await list_immich_albums(session, url)
        save_immich_connection(device, url, key)
        return web.json_response({"url": url, "connected": True}, headers=AMBIENT_HEADERS)
    except (AttributeError, ClientError, TimeoutError, ValueError, sqlite3.Error):
        raise web.HTTPBadGateway(text="Could not connect to Immich or read its albums.") from None

def ambient_asset_ids(assets):
    return list(dict.fromkeys(asset["id"] for asset in assets if isinstance(asset, dict)
                              and asset.get("type") == "IMAGE" and isinstance(asset.get("id"), str)
                              and UUID_PATTERN.fullmatch(asset["id"])))[:100]

async def immich_album(session, album, url=None):
    url = url or IMMICH_URL
    async with session.get(url + "/api/albums/" + album, allow_redirects=False) as response:
        if response.status != 200:
            return None
        data = await response.json()
    assets = data.get("assets")
    if not isinstance(assets, list):
        async with session.post(url + "/api/search/metadata", allow_redirects=False,
                                json={"albumIds": [album], "type": "IMAGE", "size": 100}) as response:
            if response.status != 200:
                return None
            result = await response.json()
            assets = result.get("assets", {}).get("items", [])
    return {"id": album, "name": str(data.get("albumName") or "Album")[:120],
            "photos": ambient_asset_ids(assets)}

async def ambient_catalog(connection, album=None):
    url, key, allowed_albums = connection
    cache_key = (url, hashlib.sha256(key.encode()).digest(), allowed_albums, album)
    async with ambient_lock:
        expiry, albums = ambient_cache.get(cache_key, (0, []))
        if time.monotonic() < expiry:
            return albums
        async with ClientSession(timeout=ClientTimeout(total=10), headers={"x-api-key": key}) as session:
            if album is None and not allowed_albums:
                albums = await list_immich_albums(session, url)
            else:
                ids = (album,) if album else allowed_albums
                results = await asyncio.gather(*(immich_album(session, item, url) for item in ids),
                                               return_exceptions=True)
                albums = [result for result in results if isinstance(result, dict)]
        if len(ambient_cache) >= 128:
            ambient_cache.clear()
        ambient_cache[cache_key] = (time.monotonic() + (300 if albums else 30), albums)
        return albums

async def ambient_album_list(request):
    connection = immich_connection(await authorized_ambient_device(request))
    if not connection:
        raise web.HTTPNotFound()
    ids = tuple(dict.fromkeys(request.query.get("ids", "").split(",")))[:8]
    try:
        albums = await ambient_catalog(connection)
        if request.query.get("ids"):
            selected = [item["id"] for item in albums if item["id"] in ids]
            if not connection[2]:
                results = await asyncio.gather(*(ambient_catalog(connection, item) for item in selected))
                albums = [item for result in results for item in result]
            else:
                albums = [item for item in albums if item["id"] in selected]
        return web.json_response(albums, headers=AMBIENT_HEADERS)
    except (ClientError, TimeoutError, ValueError):
        raise web.HTTPBadGateway() from None

async def ambient_photo(request):
    connection = immich_connection(await authorized_ambient_device(request))
    if not connection:
        raise web.HTTPNotFound()
    asset = request.match_info["asset"]
    album = request.query.get("album", "")
    if not UUID_PATTERN.fullmatch(asset) or not UUID_PATTERN.fullmatch(album):
        raise web.HTTPNotFound()
    try:
        if not any(album == entry["id"] for entry in await ambient_catalog(connection)) or not any(
                asset in entry["photos"] for entry in await ambient_catalog(connection, album)):
            raise web.HTTPNotFound()
        url, key, _ = connection
        async with ClientSession(timeout=ClientTimeout(total=10), headers={"x-api-key": key}) as session:
            async with session.get(url + "/api/assets/" + asset + "/thumbnail",
                                   params={"size": "preview"}, allow_redirects=False) as result:
                if result.status != 200 or result.content_type not in ("image/jpeg", "image/webp", "image/png"):
                    raise web.HTTPBadGateway()
                payload = bytearray()
                async for chunk in result.content.iter_chunked(65536):
                    payload.extend(chunk)
                    if len(payload) > 4 * 1024 * 1024:
                        raise web.HTTPBadGateway()
                return web.Response(body=bytes(payload), content_type=result.content_type,
                                    headers={**AMBIENT_HEADERS, "Cache-Control": "private, max-age=300"})
    except (ClientError, TimeoutError, ValueError):
        raise web.HTTPBadGateway() from None

app = web.Application()
app.cleanup_ctx.append(reminder_scheduler_context)
app.add_routes([web.get("/", index), web.get("/api/websocket", socket), web.get("/health", health), web.get("/api/news", news),
                web.get("/api/reminders", home_assistant_reminders), web.post("/api/reminders", home_assistant_reminders),
                web.get("/api/ambient/immich", immich_settings), web.post("/api/ambient/immich", immich_settings),
                web.get("/api/ambient/albums", ambient_album_list), web.get("/api/ambient/photo/{asset}", ambient_photo),
                web.post("/api/weather-audio", forecast_audio), web.get("/api/calendar", calendar_events),
                web.get("/api/sleep-sounds", sleep_sounds), web.post("/api/sleep-sounds", sleep_sounds)])
if __name__ == "__main__":
    tls = None
    if os.environ.get("HUB_TLS_CERT") and os.environ.get("HUB_TLS_KEY"):
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(os.environ["HUB_TLS_CERT"], os.environ["HUB_TLS_KEY"])
    web.run_app(app, port=80, ssl_context=tls)
