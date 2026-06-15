#!/usr/bin/env python3
"""
Forty Foot Swimming Bot

Every evening at 20:00 Dublin time:
  - Fetches TOMORROW's forecast
  - Checks morning window (7â9) and evening window (17â19)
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

# ââ Logging âââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ
logging.basicConfig(
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    level=logging.INFO,
)
log = logging.getLogger(__name__)

# ââ Config ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ
TOKEN          = os.environ["TELEGRAM_TOKEN"]   # from @BotFather
CHAT_ID        = os.environ["CHAT_ID"]          # from @userinfobot
WORLDTIDES_KEY = os.environ.get("WORLDTIDES_KEY", "")  # optional

TZ  = ZoneInfo("Europe/Dublin")
LAT = 53.2783   # Forty Foot, Sandycove
LON = -6.1047

# ââ Thresholds ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ
MIN_SEA_C    = 12.0   # Â°C
MAX_WIND_KMH = 30.0   # km/h
MAX_RAIN_MMH = 0.2    # mm/h


# ââ API calls âââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

async def fetch_weather() -> dict:
    """Open-Meteo 2-day hourly forecast. Day 0 = today, day 1 = tomorrow."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": LAT,
                "longitude": LON,
                "hourly": "temperature_2m,precipitation,wind_speed_10m",
                "wind_speed_unit": "kmh",
                "timezone": "Europe/Dublin",
                "forecast_days": 2,
            },
        )
        r.raise_for_status()
        return r.json()


async def fetch_marine() -> dict:
    """Open-Meteo Marine API â sea surface temp + wave height."""
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://marine-api.open-meteo.com/v1/marine",
            params={
                "latitude": LAT,
                "longitude": LON,
                "hourly": "sea_surface_temperature,wave_height",
                "timezone": "Europe/Dublin",
                "forecast_days": 2,
            },
        )
        r.raise_for_status()
        return r.json()


async def fetch_tides() -> dict | None:
    """WorldTides API â free tier 30 req/day. Fetches 2 days."""
    if not WORLDTIDES_KEY:
        return None
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.get(
            "https://www.worldtides.info/api/v3",
            params={
                "extremes": "",
                "lat": LAT,
                "lon": LON,
                "key": WORLDTIDES_KEY,
                "days": 2,
                "timezone": "Europe/Dublin",
            },
        )
        r.raise_for_status()
        return r.json()


# ââ Data helpers ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

def hour_value(data: dict, field: str, target_date, hour: int) -> float | None:
    """Extract value for a specific date + hour from Open-Meteo hourly arrays."""
    for t, v in zip(data["hourly"]["time"], data["hourly"][field]):
        dt = datetime.fromisoformat(t)
        if dt.date() == target_date and dt.hour == hour:
            return v
    return None


def analyze(start_h: int, end_h: int, target_date, weather: dict, marine: dict):
    """
    Check conditions for [start_h, end_h) on target_date.
    Returns (is_good: bool, conditions: dict, issues: list[str])
    Uses MAX wind/rain across the window (worst case).
    """
    hours = range(start_h, end_h)

    rain  = max((hour_value(weather, "precipitation",         target_date, h) or 0) for h in hours)
    wind  = max((hour_value(weather, "wind_speed_10m",        target_date, h) or 0) for h in hours)
    sea_c = hour_value(marine,  "sea_surface_temperature",    target_date, start_h)
    wave  = hour_value(marine,  "wave_height",                target_date, start_h)
    air_c = hour_value(weather, "temperature_2m",             target_date, start_h)

    conds = dict(rain=rain, wind=wind, sea_c=sea_c, wave=wave, air_c=air_c)

    issues: list[str] = []
    if sea_c is not None and sea_c < MIN_SEA_C:
        issues.append(f"voda {sea_c:.1f}Â°C < {MIN_SEA_C:.0f}Â°C")
    if rain > MAX_RAIN_MMH:
        issues.append(f"dozhdÊ¼ {rain:.1f} mm/h")
    if wind > MAX_WIND_KMH:
        issues.append(f"veter {wind:.0f} km/h")

    return (not issues), conds, issues


def high_tide_nearby(tides: dict | None, target_date, start_h: int, end_h: int) -> tuple[bool, str]:
    """
    Returns (is_near_high_tide, high_tide_time_str).
    A High tide is "nearby" if it falls within [start_h-2, end_h+2] on target_date.
    If no tide data available â returns (True, "") so the bot still works without a key.
    """
    if not tides or "extremes" not in tides:
        return True, ""  # no data â don't block, but show no tide info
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
    """Format all nearby tide extremes (high + low) for the message."""
    if not tides or "extremes" not in tides:
        return ""
    lines: list[str] = []
    for ex in tides["extremes"]:
        dt = datetime.fromisoformat(ex["date"])
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        if dt.date() == target_date and (start_h - 2) <= dt.hour <= (end_h + 2):
            kind = "High tide ð" if ex["type"] == "High" else "Low tide ð"
            lines.append(f"  {dt.strftime('%H:%M')} {kind} ({ex['height']:.1f} m)")
    return ("\nð *Tides:*\n" + "\n".join(lines)) if lines else ""


def build_window_block(label: str, c: dict, tides_str: str) -> str:
    rows = [f"*{label}*"]
    if c["sea_c"] is not None:
        rows.append(f"  ð¡ Sea {c['sea_c']:.1f}Â°C Â· Air {c['air_c']:.1f}Â°C" if c["air_c"] else f"  ð¡ Sea {c['sea_c']:.1f}Â°C")
    rows.append(f"  ð¨ Wind {c['wind']:.0f} km/h")
    rain_str = "none" if c["rain"] < 0.05 else f"{c['rain']:.1f} mm/h"
    rows.append(f"  ð§ Rain {rain_str}")
    if c["wave"] is not None:
        rows.append(f"  ð Waves {c['wave']:.1f} m")
    if tides_str:
        rows.append(tides_str)
    return "\n".join(rows)


# ââ Main evening job ââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

async def evening_check(bot: Bot) -> None:
    """Run at 20:00. Checks tomorrow's windows. Sends only if â¥1 window is good."""
    try:
        tomorrow = (datetime.now(TZ) + timedelta(days=1)).date()
        weather, marine, tides = await asyncio.gather(
            fetch_weather(), fetch_marine(), fetch_tides()
        )

        morning_ok, morning_c, _ = analyze(7,  9,  tomorrow, weather, marine)
        evening_ok, evening_c, _ = analyze(17, 19, tomorrow, weather, marine)

        # High tide check: only notify if within Â±2h of high tide
        morning_tide_ok, morning_tide_t = high_tide_nearby(tides, tomorrow, 7,  9)
        evening_tide_ok, evening_tide_t = high_tide_nearby(tides, tomorrow, 17, 19)

        morning_ok = morning_ok and morning_tide_ok
        evening_ok = evening_ok and evening_tide_ok

        if not morning_ok and not evening_ok:
            log.info("Tomorrow %s: no good windows (weather or tide), staying silent.", tomorrow)
            return

        date_str = tomorrow.strftime("%A, %d %b")  # e.g. "Tuesday, 17 Jun"
        lines = [f"ð *Fancy a dip?*\n_{date_str}_\n"]

        if morning_ok:
            t_str = tide_block(tides, tomorrow, 7, 9)
            label = f"Morning 7â9 ð" + (f"  _(high tide {morning_tide_t})_" if morning_tide_t else "")
            lines.append(build_window_block(label, morning_c, t_str))

        if evening_ok:
            if morning_ok:
                lines.append("")
            t_str = tide_block(tides, tomorrow, 17, 19)
            label = f"Evening 17â19 ð" + (f"  _(high tide {evening_tide_t})_" if evening_tide_t else "")
            lines.append(build_window_block(label, evening_c, t_str))

        await bot.send_message(CHAT_ID, "\n".join(lines), parse_mode="Markdown")
        log.info("Tomorrow %s: sent (morning=%s, evening=%s)", tomorrow, morning_ok, evening_ok)

    except Exception as exc:
        log.error("evening_check failed: %s", exc, exc_info=True)
        await bot.send_message(CHAT_ID, f"â ï¸ Data fetch error:\n`{exc}`", parse_mode="Markdown")


# ââ Scheduled job wrapper âââââââââââââââââââââââââââââââââââââââââââââââââââââ

_app: Application = None  # type: ignore[assignment]


async def _job_evening_check() -> None:
    await evening_check(_app.bot)


# ââ Telegram commands âââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "ð *Forty Foot Swimming Bot*\n\n"
        "Every evening at 20:00 I check *tomorrow's* forecast.\n"
        "You only hear from me if conditions are good.\n\n"
        f"Thresholds: sea â¥{MIN_SEA_C:.0f}Â°C Â· wind <{MAX_WIND_KMH:.0f} km/h Â· no rain\n\n"
        "Commands:\n"
        "/check â check tomorrow right now",
        parse_mode="Markdown",
    )


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Manual trigger â checks tomorrow same as the scheduled job."""
    await evening_check(ctx.bot)


# ââ Application lifecycle âââââââââââââââââââââââââââââââââââââââââââââââââââââ

async def on_startup(app: Application) -> None:
    scheduler = AsyncIOScheduler(timezone="Europe/Dublin")
    scheduler.add_job(_job_evening_check, "cron", hour=20, minute=0)
    scheduler.start()
    app.bot_data["scheduler"] = scheduler
    log.info("Scheduler started â daily check at 20:00 Dublin time")


async def on_shutdown(app: Application) -> None:
    scheduler: AsyncIOScheduler = app.bot_data.get("scheduler")
    if scheduler and scheduler.running:
        scheduler.shutdown(wait=False)


# ââ Entry point âââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââââ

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

    log.info("ð Forty Foot Bot starting...")
    _app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
