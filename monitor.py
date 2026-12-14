
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import re
import sys
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

BASE_URL = "https://www.reservix.de"

CONFIG_PATH = Path("events.json")
STATE_PATH = Path("state.json")

TIMEZONE = ZoneInfo("Europe/Berlin")

MAX_EVENTS_TO_MONITOR = 2

BROWSER_TIMEOUT = 60000
API_TIMEOUT = 30000

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:162.0) "
        "Gecko/20100101 Firefox/162.0"
    )
}


# --------------------------------------------------
# TELEGRAM
# --------------------------------------------------

def telegram_send(message: str) -> None:
    if not TOKEN or not CHAT_ID:
        raise RuntimeError("Missing Telegram credentials.")

    response = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": message,
        },
        timeout=20,
    )

    response.raise_for_status()

    payload = response.json()

    if not payload.get("ok"):
        raise RuntimeError(f"Telegram error: {payload}")


# --------------------------------------------------
# JSON / STATE
# --------------------------------------------------

def read_json(path: Path, default):
    if not path.exists():
        return default

    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def save_state(state: dict) -> None:
    temporary = STATE_PATH.with_suffix(".tmp")

    with temporary.open("w", encoding="utf-8") as file:
        json.dump(
            state,
            file,
            ensure_ascii=False,
            indent=2,
        )
        file.write("\n")

    temporary.replace(STATE_PATH)


# --------------------------------------------------
# EVENT DATES
# --------------------------------------------------

def get_event_datetime(event: dict) -> datetime:
    event_date = datetime.strptime(
        event["date"], "%Y-%m-%d"
    ).date()

    title = event.get("title", "")

    match = re.search(
        r"\b(\d{1,2}):(\d{2})\s*Uhr\b",
        title,
    )

    hour, minute = (
        (int(match.group(1)), int(match.group(2)))
        if match
        else (0, 0)
    )

    return datetime(
        event_date.year,
        event_date.month,
        event_date.day,
        hour,
        minute,
        tzinfo=TIMEZONE,
    )


def get_upcoming_events(events):
    now = datetime.now(TIMEZONE)
    upcoming = []

    for event in events:
        if not isinstance(event, dict):
            continue

        try:
            event_datetime = get_event_datetime(event)
        except (ValueError, TypeError, KeyError):
            continue

        if event_datetime >= now:
            upcoming.append((event_datetime, event))

    upcoming.sort(key=lambda item: item[0])

    return [
        event
        for _, event in upcoming[:MAX_EVENTS_TO_MONITOR]
    ]


# --------------------------------------------------
# PLAYWRIGHT: RESERVIX SEATING MAP
# --------------------------------------------------

def accept_cookies(page):
    print("Looking for cookie consent...")

    try:
        button = page.get_by_role(
            "button",
            name="Akzeptieren",
            exact=False,
        ).first

        if button.is_visible(timeout=2000):
            button.click(timeout=5000)
            print("Cookie consent accepted.")
            page.wait_for_timeout(1500)
            return

    except PlaywrightTimeoutError:
        pass

    except Exception as exc:
        print(f"Cookie consent handling: {exc}")

    print("No cookie consent button found or already accepted.")


def open_seating_map(page, event_url: str, event_id: str, map_id: str) -> int:
    api_part = (
        f"/ajax/seating-map/{map_id}/seat/{event_id}"
    )

    print("Opening event page...")

    response = page.goto(
        event_url,
        wait_until="domcontentloaded",
        timeout=BROWSER_TIMEOUT,
    )

    if response is None:
        raise RuntimeError("Event page returned no HTTP response.")

    print(f"Event page HTTP: {response.status}")

    if response.status >= 400:
        raise RuntimeError(
            f"Event page returned HTTP {response.status}"
        )

    page.wait_for_timeout(2000)

    accept_cookies(page)

    print("Looking for seating-plan button...")

    button = page.get_by_text(
        "Plätze auswählen",
        exact=False,
    ).first

    try:
        button.wait_for(
            state="visible",
            timeout=15000,
        )
    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            "Could not find the 'Plätze auswählen' button."
        ) from exc

    print("Clicking Plätze auswählen...")

    # Capture the seating-map API response triggered by the click.
    try:
        with page.expect_response(
            lambda r: api_part in r.url,
            timeout=API_TIMEOUT,
        ) as response_info:

            button.click(timeout=10000)

        api_response = response_info.value

    except PlaywrightTimeoutError as exc:
        raise RuntimeError(
            "Timed out waiting for the seating-map API response."
        ) from exc

    print(f"Seating API HTTP: {api_response.status}")

    if api_response.status != 200:
        raise RuntimeError(
            f"Seating API returned HTTP {api_response.status}"
        )

    try:
        payload = api_response.json()
    except Exception as exc:
        raise RuntimeError(
            "Reservix did not return valid seating-map JSON."
        ) from exc

    seats = payload.get("data")

    if not isinstance(seats, list):
        raise RuntimeError(
            "Unexpected seating-map response: missing data list."
        )

    total_results = payload.get("totalResults")

    if isinstance(total_results, int) and total_results > len(seats):
        raise RuntimeError(
            f"Incomplete seating map: received {len(seats)} "
            f"of {total_results} seats."
        )

    unavailable = sum(
        1
        for seat in seats
        if isinstance(seat, dict)
        and seat.get("free") is False
    )

    print(f"Total seats: {len(seats)}")
    print(f"Unavailable seats: {unavailable}")

    return unavailable


# --------------------------------------------------
# MONITOR
# --------------------------------------------------

def main():
    config = read_json(CONFIG_PATH, [])
    state = read_json(STATE_PATH, {})

    if not isinstance(config, list) or not config:
        raise RuntimeError(
            "events.json must contain a non-empty JSON list."
        )

    if not isinstance(state, dict):
        raise RuntimeError(
            "state.json must contain a JSON object."
        )

    events = get_upcoming_events(config)

    print(f"Current German time: {datetime.now(TIMEZONE)}")
    print(f"Events loaded: {len(config)}")
    print(f"Events selected: {len(events)}")

    if not events:
        print("No upcoming events.")
        return

    for event in events:
        print(
            f"SELECTED: {event.get('event_id')} | "
            f"{event.get('date')} | {event.get('title')}"
        )

    changed = False
    successful_checks = 0
    failed_checks = 0

    with sync_playwright() as playwright:
        browser = playwright.firefox.launch(
            headless=True,
        )

        context = browser.new_context(
            locale="de-DE",
            timezone_id="Europe/Berlin",
            user_agent=HEADERS["User-Agent"],
        )

        page = context.new_page()

        try:
            for event in events:
                required_fields = (
                    "event_id",
                    "map_id",
                    "title",
                    "date",
                )

                missing = [
                    field
                    for field in required_fields
                    if not event.get(field)
                ]

                event_url = (
                    event.get("event_url")
                    or event.get("url")
                )

                if not event_url:
                    missing.append("event_url")

                if missing:
                    print(
                        f"Skipping invalid event: "
                        f"missing {', '.join(missing)}"
                    )
                    failed_checks += 1
                    continue

                event_id = str(
                    event["event_id"]
                ).removeprefix("e")

                map_id = str(event["map_id"])
                title = event["title"]

                state_key = f"{event_id}-{title}"

                print(f"\nChecking: {title}")

                try:
                    current = open_seating_map(
                        page,
                        event_url,
                        event_id,
                        map_id,
                    )

                    successful_checks += 1

                except Exception as exc:
                    failed_checks += 1

                    print(
                        f"ERROR checking event {event_id}: {exc}",
                        file=sys.stderr,
                    )

                    continue

                # Migrate old numeric-only state keys.
                if state_key not in state and event_id in state:
                    state[state_key] = state[event_id]
                    del state[event_id]
                    changed = True

                previous = state.get(state_key)

                # First observation: establish baseline.
                if previous is None:
                    state[state_key] = current
                    changed = True

                    print(
                        "Initial baseline saved. "
                        "No notification sent."
                    )

                    continue

                try:
                    previous = int(previous)
                except (ValueError, TypeError):
                    print(
                        f"Invalid previous count for {state_key}. "
                        "Keeping existing baseline."
                    )
                    continue

                if current > previous:
                    message = (
                        f"{title}\n"
                        f"Unavailable seats increased!\n"
                        f"Previous: {previous}\n"
                        f"Current: {current}"
                    )

                    try:
                        telegram_send(message)

                        print("Telegram notification sent.")

                        state[state_key] = current
                        changed = True

                    except Exception as exc:
                        print(
                            f"ERROR sending Telegram notification: {exc}",
                            file=sys.stderr,
                        )

                        # Keep the old count so the alert is retried.
                        continue

                elif current != previous:
                    state[state_key] = current
                    changed = True

                    print(
                        f"Count changed: {previous} -> {current}"
                    )

                else:
                    print("No change.")

        finally:
            context.close()
            browser.close()

    # --------------------------------------------------
    # MONITORING ERROR / RECOVERY ALERTS
    # --------------------------------------------------

    monitoring_failed = failed_checks > 0

    was_failed = state.get("__monitor_error__", False)

    if monitoring_failed and not was_failed:
        try:
            telegram_send(
                "⚠️ RESERVIX MONITOR ERROR\n"
                f"Failed checks: {failed_checks}\n"
                f"Successful checks: {successful_checks}\n"
                "Please check GitHub Actions logs."
            )

            state["__monitor_error__"] = True
            changed = True

            print("Monitoring error notification sent.")

        except Exception as exc:
            print(
                f"ERROR sending monitoring alert: {exc}",
                file=sys.stderr,
            )

    elif not monitoring_failed and was_failed:
        try:
            telegram_send(
                "✅ RESERVIX MONITOR RECOVERED\n"
                "Seating-map monitoring is working again."
            )

            del state["__monitor_error__"]
            changed = True

            print("Recovery notification sent.")

        except Exception as exc:
            print(
                f"ERROR sending recovery notification: {exc}",
                file=sys.stderr,
            )

    if changed:
        save_state(state)
        print("\nState saved to state.json.")

    print("\nMonitoring finished.")
    print(f"Successful checks: {successful_checks}")
    print(f"Failed checks: {failed_checks}")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"FATAL ERROR: {exc}", file=sys.stderr)

        try:
            telegram_send(
                "🚨 RESERVIX MONITOR FATAL ERROR\n"
                f"{exc}"
            )
        except Exception:
            pass

        sys.exit(1)