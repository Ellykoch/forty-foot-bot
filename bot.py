#!/usr/bin/env python3
from __future__ import annotations
"""
Forty Foot Swimming Bot

Every evening at 20:00 Dublin time:
  - Fetches TOMORROW's forecast
  - Checks morning window (7–9) and evening window (17–19)
  - Sends a message ONLY if at least one window is good
  - Silence = conditions are bad, no need to bother

Data sources:
  - Open-Meteo (free, no key): weather + sea surface temperature
  - WorldTides (free tier, optional key): tide extremes
"""

import asyncio
import logging
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Bot, Update
from telegram.ext import Application, CommandHandler, ContextTypes

# ── Logging ───────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────────────────
TOKEN          = os.environ["TELEGRAM_TOKEN"]
CHAT_ID        = os.environ["CHAT_ID"]
WORLDTIDES_KEY = os.environ.get("WORLDTIDES_KEY", "")

TZ  = ZoneInfo("Europe/Dublin")
LAT = 53.2783
LON = -6.1047

# ── Thresholds ────────────────────────────────────────────────────────────────────────────
MIN_SEA_C    = 12.0
MAX_WIND_KMH = 30.0
MAX_RAIN_MMH = 0.2


async def fetch_weather() -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": LAT, "longitude": LON,
                "hourly": "temperature_2m,precipitation,wind_speed_10m",
                "wind_speed_unit": "kmh",
                "timezone": "Europe/Dublin",
                "forecast_days": 2,
            },
        )
        r.raise_for_status()
        return r.json()


async def fetch_marine() -> dict:
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://marine-api.open-meteo.com/v1/marine",
            params={
                "latitude": LAT, "longitude": LON,
                "hourly": "sea_surface_temperature,wave_height",
                "timezone": "Europe/Dublin",
                "forecast_days": 2,
            },
        )
        r.raise_for_status()
        return r.json()


async def fetch_tides() -> dict | None:
    if not WORLDTIDES_KEY:
        return None
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://www.worldtides.info/api/v3",
            params={
                "extremes": "", "lat": LAT, "lon": LON,
                "key": WORLDTIDES_KEY, "days": 2,
                "timezone": "Europe/Dublin",
            },
        )
        r.raise_for_status()
        return r.json()


def hour_value(data: dict, field: str, target_date, hour: int) -> float | None:
    for t, v in zip(data["hourly"]["time"], data["hourly"][field]):
        dt = datetime.fromisoformat(t)
        if dt.date() == target_date and dt.hour == hour:
            return v
    return None


def analyze(start_h: int, end_h: int, target_date, weather: dict, marine: dict):
    hours = range(start_h, end_h)
    rain  = max((hour_value(weather, "precipitation",      target_date, h) or 0) for h in hours)
    wind  = max((hour_value(weather, "wind_speed_10m",     target_date, h) or 0) for h in hours)
    sea_c = hour_value(marine,  "sea_surface_temperature", target_date, start_h)
    wave  = hour_value(marine,  "wave_height",             target_date, start_h)
    air_c = hour_value(weather, "temperature_2m",          target_date, start_h)
    conds = dict(rain=rain, wind=wind, sea_c=sea_c, wave=wave, air_c=air_c)
    issues: list[str] = []
    if sea_c is not None and sea_c < MIN_SEA_C:
        issues.append(f"sea {sea_c:.1f}\u00b0C < {MIN_SEA_C:.0f}\u00b0C")
    if rain > MAX_RAIN_MMH:
        issues.append(f"rain {rain:.1f} mm/h")
    if wind > MAX_WIND_KMH:
        issues.append(f"wind {wind:.0f} km/h")
    return (not issues), conds, issues


def high_tide_nearby(tides: dict | None, target_date, start_h: int, end_h: int) -> tuple[bool, str]:
    if not tides or "extremes" not in tides:
        return True, ""
    for ex in tides["extremes"]:
        if ex["type"] != "High":
            continue
        dt = datetime.fromisoformat(ex["date"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        if dt.date() == target_date and (start_h - 2) <= dt.hour <= (end_h + 2):
            return True, dt.strftime("%H:%M")
    return False, ""


def tide_block(tides: dict | None, target_date, start_h: int, end_h: int) -> str:
    if not tides or "extremes" not in tides:
        return ""
    lines: list[str] = []
    for ex in tides["extremes"]:
        dt = datetime.fromisoformat(ex["date"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        if dt.date() == target_date and (start_h - 2) <= dt.hour <= (end_h + 2):
            kind = "High tide" if ex["type"] == "High" else "Low tide"
            lines.append(f"  {dt.strftime('%H:%M')} {kind} ({ex['height']:.1f} m)")
    return ("\nTides:\n" + "\n".join(lines)) if lines else ""


def build_window_block(label: str, c: dict, tides_str: str) -> str:
    rows = [label]
    if c["sea_c"] is not None:
        air = f" / Air {c['air_c']:.1f}\u00b0C" if c["air_c"] else ""
        rows.append(f"  Sea {c['sea_c']:.1f}\u00b0C{air}")
    rows.append(f"  Wind {c['wind']:.0f} km/h")
    rain_str = "none" if c["rain"] < 0.05 else f"{c['rain']:.1f} mm/h"
    rows.append(f"  Rain {rain_str}")
    if c["wave"] is not None:
        rows.append(f"  Waves {c['wave']:.1f} m")
    if tides_str:
        rows.append(tides_str)
    return "\n".join(rows)


async def evening_check(bot: Bot) -> None:
    try:
        tomorrow = (datetime.now(TZ) + timedelta(days=1)).date()
        weather, marine, tides = await asyncio.gather(
            fetch_weather(), fetch_marine(), fetch_tides()
        )
        morning_ok, morning_c, _ = analyze(7,  9,  tomorrow, weather, marine)
        evening_ok, evening_c, _ = analyze(17, 19, tomorrow, weather, marine)
        morning_tide_ok, morning_tide_t = high_tide_nearby(tides, tomorrow, 7,  9)
        evening_tide_ok, evening_tide_t = high_tide_nearby(tides, tomorrow, 17, 19)
        morning_ok = morning_ok and morning_tide_ok
        evening_ok = evening_ok and evening_tide_ok

        if not morning_ok and not evening_ok:
            log.info("Tomorrow %s: no good windows, staying silent.", tomorrow)
            return

        date_str = tomorrow.strftime("%A, %d %b")
        lines = [f"\U0001f3ca Fancy a dip?\n{date_str}\n"]

        if morning_ok:
            t_str = tide_block(tides, tomorrow, 7, 9)
            label = "Morning 7-9" + (f"  (high tide {morning_tide_t})" if morning_tide_t else "")
            lines.append(build_window_block(label, morning_c, t_str))

        if evening_ok:
            if morning_ok:
                lines.append("")
            t_str = tide_block(tides, tomorrow, 17, 19)
            label = "Evening 17-19" + (f"  (high tide {evening_tide_t})" if evening_tide_t else "")
            lines.append(build_window_block(label, evening_c, t_str))

        await bot.send_message(CHAT_ID, "\n".join(lines))
        log.info("Tomorrow %s: sent (morning=%s, evening=%s)", tomorrow, morning_ok, evening_ok)

    except Exception as exc:
        log.error("evening_check failed: %s", exc, exc_info=True)
        await bot.send_message(CHAT_ID, f"Data fetch error: {exc}")


_app: Application = None  # type: ignore[assignment]


async def _job_evening_check() -> None:
    await evening_check(_app.bot)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Forty Foot Swimming Bot\n\n"
        "Every evening at 20:00 I check tomorrow's forecast.\n"
        "You only hear from me if conditions are good.\n\n"
        f"Thresholds: sea >=12C, wind <30 km/h, no rain\n\n"
        "/check — check tomorrow right now"
    )


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await evening_check(ctx.bot)


async def on_startup(app: Application) -> None:
    scheduler = AsyncIOScheduler(timezone="Europe/Dublin")
    scheduler.add_job(_job_evening_check, "cron", hour=20, minute=0)
    scheduler.start()
    app.bot_data["scheduler"] = scheduler
    log.info("Scheduler started - daily check at 20:00 Dublin time")


async def on_shutdown(app: Application) -> None:
    scheduler: AsyncIOScheduler = app.bot_data.get("scheduler")
    if scheduler and scheduler.running:
        scheduler.shutdown(wait=False)


def main() -> None:
    global _app
    _app = (
        Application.builder()
        .token(TOKEN)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )
    _app.add_handler(CommandHandler("start", cmd_start))
    _app.add_handler(CommandHandler("check", cmd_check))
    log.info("Forty Foot Bot starting...")
    _app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
