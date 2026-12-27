#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""مشكاة — مرسل تنبيهات الصلاة (Web Push).

يعمل من GitHub Actions كل 5 دقائق:
  - يقرأ الاشتراكات من Supabase (مفتاح سري).
  - يحسب مواقيت اليوم في توقيت المشترك نفسه بنفس خوارزمية التطبيق (PrayTimes / الهيئة المصرية).
  - يرسل إشعارًا قبل الصلاة بدقيقتين (أو في وقتها لو تأخر التشغيل)، مرة واحدة لكل صلاة في اليوم.
"""
import base64
import datetime as dt
import json
import math
import os
import sys
from zoneinfo import ZoneInfo

import requests
from pywebpush import webpush, WebPushException

SUPA = os.environ["SUPABASE_URL"].rstrip("/")
SECRET = os.environ["SUPABASE_SECRET"]
VAPID_B64 = os.environ["VAPID_PRIVATE_KEY_B64"]
VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:noreply@mishkat.app")
TEST_MODE = (os.environ.get("TEST_MODE", "") or "").strip().lower() in ("1", "true", "yes", "on")
EARLY_MIN = int(os.environ.get("EARLY_MINUTES", "2"))
LATE_WINDOW = int(os.environ.get("LATE_WINDOW_MINUTES", "20"))
DEFAULT_TZ = "Africa/Cairo"

HEADERS = {
    "apikey": SECRET,
    "Authorization": "Bearer " + SECRET,
    "Content-Type": "application/json",
}

PRAYERS = [
    ("fajr", "الفجر"),
    ("dhuhr", "الظهر"),
    ("asr", "العصر"),
    ("maghrib", "المغرب"),
    ("isha", "العشاء"),
]

METHODS = {
    "egypt": {"fajr": 19.5, "isha": 17.5},
    "mwl": {"fajr": 18, "isha": 17},
    "isna": {"fajr": 15, "isha": 15},
    "makkah": {"fajr": 18.5, "ishaMin": 90},
    "karachi": {"fajr": 18, "isha": 18},
    "dubai": {"fajr": 18.2, "isha": 18.2},
    "turkey": {"fajr": 18, "isha": 17},
}

D2R = math.pi / 180.0
R2D = 180.0 / math.pi


def fix_angle(a):
    a = a - 360 * math.floor(a / 360.0)
    return a + 360 if a < 0 else a


def fix_hour(a):
    a = a - 24 * math.floor(a / 24.0)
    return a + 24 if a < 0 else a


def julian(y, m, d):
    if m <= 2:
        y -= 1
        m += 12
    a = math.floor(y / 100.0)
    b = 2 - a + math.floor(a / 4.0)
    return math.floor(365.25 * (y + 4716)) + math.floor(30.6001 * (m + 1)) + d + b - 1524.5


def sun_position(jd):
    d = jd - 2451545.0
    g = fix_angle(357.529 + 0.98560028 * d)
    q = fix_angle(280.459 + 0.98564736 * d)
    L = fix_angle(q + 1.915 * math.sin(g * D2R) + 0.020 * math.sin(2 * g * D2R))
    e = 23.439 - 0.00000036 * d
    RA = math.atan2(math.cos(e * D2R) * math.sin(L * D2R), math.cos(L * D2R)) * R2D / 15
    decl = math.asin(math.sin(e * D2R) * math.sin(L * D2R)) * R2D
    eqt = q / 15 - fix_hour(RA)
    return decl, eqt


def compute_day(day, lat, lng, method_key, tz_hours):
    """نفس خوارزمية prayer.js في التطبيق — ترجع ساعات بالتوقيت المحلي للجدار."""
    M = METHODS.get(method_key) or METHODS["egypt"]
    jd = julian(day.year, day.month, day.day) - lng / (15 * 24)
    decl, eqt = sun_position(jd)
    tz = tz_hours
    noon = fix_hour(12 - eqt - lng / 15 + tz)

    def sun_angle_time(angle, ccw):
        cos_v = (-math.sin(angle * D2R) - math.sin(decl * D2R) * math.sin(lat * D2R)) / (
            math.cos(decl * D2R) * math.cos(lat * D2R)
        )
        if cos_v > 1 or cos_v < -1:
            return None
        d = math.acos(cos_v) * R2D / 15
        return noon + (-d if ccw else d)

    def asr_time(factor):
        angle = -math.atan(1.0 / (factor + math.tan(abs(lat - decl) * D2R))) * R2D
        return sun_angle_time(angle, False)

    fajr = sun_angle_time(M["fajr"], True)
    sunrise = sun_angle_time(0.833, True)
    dhuhr = noon + 1 / 60.0
    asr = asr_time(1)
    sunset = sun_angle_time(0.833, False)
    maghrib = None if sunset is None else sunset + 1 / 60.0
    isha = (None if sunset is None else sunset + M["ishaMin"] / 60.0) if M.get("ishaMin") else sun_angle_time(M["isha"], False)

    if fajr is None or sunrise is None or sunset is None:
        return {}
    night = fix_hour(sunrise + 24 - sunset)
    if math.isnan(fajr):
        fajr = sunrise - night / 2
    if isha is None or (isinstance(isha, float) and math.isnan(isha)):
        isha = sunset + night / 2
    if asr is None:
        return {}
    return {
        "fajr": fix_hour(fajr),
        "sunrise": fix_hour(sunrise),
        "dhuhr": fix_hour(dhuhr),
        "asr": fix_hour(asr),
        "maghrib": fix_hour(maghrib),
        "isha": fix_hour(isha),
    }


def supa_get(path):
    r = requests.get(SUPA + path, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_subs():
    return supa_get("/rest/v1/push_subs?select=id,endpoint,p256dh,auth,tz,lat,lng,method,label,wird_at")


def claim(sub_id, day, prayer):
    """يسجّل أن هذه الصلاة أُرسلت لهذا المشترك. False لو مسجّلة بالفعل."""
    body = {"sub_id": sub_id, "day": day.isoformat(), "prayer": prayer}
    r = requests.post(
        SUPA + "/rest/v1/push_log",
        headers=dict(HEADERS, Prefer="return=minimal"),
        json=body,
        timeout=30,
    )
    if r.status_code == 409:
        return False
    if r.status_code >= 300:
        print("claim failed", r.status_code, r.text[:200])
        return False
    return True


def unclaim(sub_id, day, prayer):
    requests.delete(
        SUPA + "/rest/v1/push_log?sub_id=eq.%d&day=eq.%s&prayer=eq.%s" % (sub_id, day.isoformat(), prayer),
        headers=HEADERS,
        timeout=30,
    )


def drop_sub(sub_id, endpoint):
    print("dropping dead subscription", sub_id, endpoint[:40])
    requests.delete(SUPA + "/rest/v1/push_subs?id=eq.%d" % sub_id, headers=HEADERS, timeout=30)


def load_vapid_key():
    raw = base64.b64decode(VAPID_B64).decode("utf-8")
    path = "/tmp/vapid_private.pem"
    with open(path, "w") as f:
        f.write(raw)
    return path


def push(sub, key_path, title, body, tag):
    info = {"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}}
    payload = json.dumps({"title": title, "body": body, "tag": tag, "url": "./"}, ensure_ascii=False)
    try:
        webpush(
            subscription_info=info,
            data=payload,
            vapid_private_key=key_path,
            vapid_claims={"sub": VAPID_SUBJECT},
            ttl=1800,
            headers={"Urgency": "high"},
        )
        return True
    except TypeError:
        try:
            webpush(
                subscription_info=info,
                data=payload,
                vapid_private_key=key_path,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=1800,
            )
            return True
        except WebPushException as e:
            return handle_error(sub, e)
    except WebPushException as e:
        return handle_error(sub, e)


def handle_error(sub, e):
    code = getattr(getattr(e, "response", None), "status_code", None)
    print("push failed", sub["id"], code, str(e)[:200])
    if code in (404, 410):
        drop_sub(sub["id"], sub["endpoint"])
    return False


def tz_hours_for(day, tz):
    """فرق التوقيت بالساعات عن UTC في منتصف ذلك اليوم."""
    noon = dt.datetime.combine(day, dt.time(12, 0), tzinfo=tz)
    return noon.utcoffset().total_seconds() / 3600.0


def due_for(sub, now_utc):
    tzname = sub.get("tz") or DEFAULT_TZ
    try:
        tz = ZoneInfo(tzname)
    except Exception:
        tz = ZoneInfo(DEFAULT_TZ)
    lat = float(sub.get("lat") or 30.0444)
    lng = float(sub.get("lng") or 31.2357)
    method = sub.get("method") or "egypt"
    local_today = now_utc.astimezone(tz).date()
    out = []
    for offset in (0, -1):
        day = local_today + dt.timedelta(days=offset)
        hours = compute_day(day, lat, lng, method, tz_hours_for(day, tz))
        for key, name in PRAYERS:
            h = hours.get(key)
            if h is None:
                continue
            target = dt.datetime.combine(day, dt.time(0, 0), tzinfo=tz) + dt.timedelta(hours=h)
            if key == "isha" and h < 12:  # بعد منتصف الليل
                target += dt.timedelta(days=1)
            # نسمح بتقديم دقيقة ونصف حتى لا تفوت الصلاة لو جاء التشغيل في أول الدقيقة
            start = target - dt.timedelta(minutes=EARLY_MIN) - dt.timedelta(seconds=90)
            if start <= now_utc < start + dt.timedelta(minutes=LATE_WINDOW):
                out.append((day, key, name, target))
    return out


def wird_time(sub):
    """وقت التذكير اليومي (HH:MM) أو None."""
    w = (sub.get("wird_at") or "").strip()
    if not w:
        return None
    try:
        parts = w.split(":")
        hh, mm = int(parts[0]), int(parts[1])
    except Exception:
        return None
    if not (0 <= hh < 24 and 0 <= mm < 60):
        return None
    return hh, mm


def wird_due(sub, now_utc):
    wt = wird_time(sub)
    if not wt:
        return None
    try:
        tz = ZoneInfo(sub.get("tz") or DEFAULT_TZ)
    except Exception:
        tz = ZoneInfo(DEFAULT_TZ)
    local_today = now_utc.astimezone(tz).date()
    for offset in (0, -1):
        day = local_today + dt.timedelta(days=offset)
        at = dt.datetime.combine(day, dt.time(wt[0], wt[1]), tzinfo=tz)
        if at <= now_utc < at + dt.timedelta(minutes=LATE_WINDOW):
            return day, at
    return None


def sync_schedule(subs, now_utc):
    """يكتب مواقيت الأيام القادمة في قاعدة البيانات حتى يستخدمها المُشغِّل الدقيق (pg_cron)."""
    rows = []
    for sub in subs:
        try:
            tz = ZoneInfo(sub.get("tz") or DEFAULT_TZ)
        except Exception:
            tz = ZoneInfo(DEFAULT_TZ)
        lat = float(sub.get("lat") or 30.0444)
        lng = float(sub.get("lng") or 31.2357)
        method = sub.get("method") or "egypt"
        local_today = now_utc.astimezone(tz).date()
        for offset in (0, 1, 2):
            day = local_today + dt.timedelta(days=offset)
            hours = compute_day(day, lat, lng, method, tz_hours_for(day, tz))
            for key, _name in PRAYERS:
                h = hours.get(key)
                if h is None:
                    continue
                at = dt.datetime.combine(day, dt.time(0, 0), tzinfo=tz) + dt.timedelta(hours=h)
                if key == "isha" and h < 12:
                    at += dt.timedelta(days=1)
                rows.append({
                    "sub_id": sub["id"],
                    "day": day.isoformat(),
                    "prayer": key,
                    "at": at.isoformat(),
                    "dispatch_at": (at - dt.timedelta(minutes=EARLY_MIN)).isoformat(),
                })
            wt = wird_time(sub)
            if wt:
                wat = dt.datetime.combine(day, dt.time(wt[0], wt[1]), tzinfo=tz)
                rows.append({
                    "sub_id": sub["id"],
                    "day": day.isoformat(),
                    "prayer": "wird",
                    "at": wat.isoformat(),
                    "dispatch_at": wat.isoformat(),
                })
    if not rows:
        return 0
    r = requests.post(
        SUPA + "/rest/v1/prayer_times",
        headers=dict(HEADERS, Prefer="resolution=merge-duplicates,return=minimal"),
        json=rows,
        timeout=30,
    )
    if r.status_code >= 300:
        print("schedule sync failed", r.status_code, r.text[:200])
    return len(rows)


def text_for(name, target, now_utc, label):
    mins = (target - now_utc).total_seconds() / 60.0
    if mins <= 0.5:
        title = "%s الآن" % name
    elif mins <= 3:
        title = "%s بعد دقيقتين" % name
    else:
        n = int(round(mins))
        word = "دقيقة" if n == 1 else ("دقيقتين" if n == 2 else ("دقائق" if n <= 10 else "دقيقة"))
        title = "%s بعد %d %s" % (name, n, word)
    body = "موعد صلاة %s %s" % (name, target.strftime("%H:%M"))
    if label:
        body += " — " + label
    return title, body


def process_requests(subs_by_id, key_path):
    rows = supa_get("/rest/v1/push_requests?select=id,sub_id&done_at=is.null&order=id&limit=20")
    for row in rows:
        sub = subs_by_id.get(row["sub_id"])
        if sub:
            push(sub, key_path, "مشكاة", "التنبيه شغّال — هيوصلك إشعار قبل كل صلاة بإذن الله.", "mishkat-test")
        requests.patch(
            SUPA + "/rest/v1/push_requests?id=eq.%d" % row["id"],
            headers=dict(HEADERS, Prefer="return=minimal"),
            json={"done_at": dt.datetime.now(dt.timezone.utc).isoformat()},
            timeout=30,
        )
    return len(rows)


def main():
    now_utc = dt.datetime.now(dt.timezone.utc)
    key_path = load_vapid_key()
    subs = fetch_subs()
    print("subscribers:", len(subs), "utc now:", now_utc.isoformat())
    if not subs:
        return 0

    if TEST_MODE:
        for sub in subs:
            ok = push(sub, key_path, "مشكاة", "تجربة: هكذا سيوصلك تنبيه الصلاة والتطبيق مقفول.", "mishkat-test")
            print("test ->", sub["id"], ok)
        return 0

    subs_by_id = {s["id"]: s for s in subs}
    print("schedule rows synced:", sync_schedule(subs, now_utc))
    process_requests(subs_by_id, key_path)

    sent = 0
    for sub in subs:
        for day, key, name, target in due_for(sub, now_utc):
            if not claim(sub["id"], day, key):
                continue
            title, body = text_for(name, target, now_utc, sub.get("label"))
            ok = push(sub, key_path, title, body, "mishkat-%s-%s" % (day.isoformat(), key))
            if ok:
                sent += 1
                print("sent", sub["id"], key, target.isoformat(), title)
            else:
                unclaim(sub["id"], day, key)
        wd = wird_due(sub, now_utc)
        if wd and claim(sub["id"], wd[0], "wird"):
            wtitle = "وردك اليومي"
            wbody = "افتح مشكاة — ورد النهاردة مستنيك: آية وذكر وصفحة قرآن."
            wok = push(sub, key_path, wtitle, wbody, "mishkat-wird-%s" % wd[0].isoformat())
            if wok:
                sent += 1
                print("sent wird", sub["id"], wd[1].isoformat())
            else:
                unclaim(sub["id"], wd[0], "wird")
    print("sent:", sent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
