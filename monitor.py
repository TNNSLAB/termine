
from datetime import datetime
from zoneinfo import ZoneInfo
import json
import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

BASE_URL = "https://www.reservix.de"

CONFIG_PATH = Path("events.json")
STATE_PATH = Path("state.json")

TIMEZONE = ZoneInfo("Europe/Berlin")

MAX_EVENTS_TO_MONITOR = 2

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

BROWSER_TIMEOUT = 60000
PAGE_WAIT_SECONDS = 5

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:162.0) "
    "Gecko/20100101 Firefox/162.0"
)


# --------------------------------------------------
# TELEGRAM
# --------------------------------------------------

def telegram_send(message: str) -> None:
    """Send a Telegram notification."""

    if not TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID."
        )

    import urllib.request
    import urllib.error

    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"

    payload = json.dumps({
        "chat_id": CHAT_ID,
        "text": message,
    }).encode("utf-8")

    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))

        if not result.get("ok"):
            raise RuntimeError(f"Telegram error: {result}")

    except Exception as exc:
        raise RuntimeError(
            f"Could not send Telegram notification: {exc}"
        ) from exc


# --------------------------------------------------
# JSON / STATE
# --------------------------------------------------

def read_json(path: Path, default):
    if not path.exists():
        return default

    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def save_state(state: dict) -> None:
    """Atomically save monitoring state."""

    temporary_path = STATE_PATH.with_suffix(".tmp")

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            state,
            file,
            ensure_ascii=False,
            indent=2,
        )
        file.write("\n")

    temporary_path.replace(STATE_PATH)


# --------------------------------------------------
# EVENT SELECTION
# --------------------------------------------------

def get_event_datetime(event: dict) -> datetime:

    event_date = datetime.strptime(
        event["date"],
        "%Y-%m-%d",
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
# RESERVIX / PLAYWRIGHT
# --------------------------------------------------

def get_booked_count(page, event: dict) -> int:
    """
    Retrieve the seating map using a real browser session.

    'Unavailable' means free=False.
    It does not necessarily mean confirmed purchases.
    """

    event_id = str(event["event_id"]).removeprefix("e")
    map_id = str(event["map_id"])

    event_url = (
        event.get("event_url")
        or event.get("url")
    )

    if not event_url:
        raise RuntimeError("Missing event URL.")

    if not event_url.startswith(BASE_URL + "/"):
        raise RuntimeError("Invalid Reservix event URL.")

    api_url = (
        f"{BASE_URL}/ajax/seating-map/"
        f"{map_id}/seat/{event_id}"
    )

    print("Opening event page...")

    response = page.goto(
        event_url,
        wait_until="domcontentloaded",
        timeout=BROWSER_TIMEOUT,
    )

    if response is None:
        raise RuntimeError("Event page returned no response.")

    print("Event page HTTP:", response.status)

    if response.status != 200:
        raise RuntimeError(
            f"Event page returned HTTP {response.status}"
        )

    page.wait_for_timeout(PAGE_WAIT_SECONDS * 1000)

    print("Fetching seating map...")

    result = page.evaluate(
        """
        async (url) => {
            const response = await fetch(url, {
                method: "GET",
                credentials: "same-origin",
                headers: {
                    "X-Requested-With": "XMLHttpRequest",
                    "Accept": "application/json, text/javascript, */*; q=0.01"
                }
            });

            return {
                status: response.status,
                contentType: response.headers.get("content-type"),
                text: await response.text()
            };
        }
        """,
        api_url,
    )

    status = result["status"]

    print("Seating API HTTP:", status)

    if status != 200:
        raise RuntimeError(
            f"Seating API returned HTTP {status}: "
            f"{result['text'][:200]}"
        )

    try:
        payload = json.loads(result["text"])
    except (ValueError, TypeError) as exc:
        raise RuntimeError(
            "Reservix did not return valid seating-map JSON. "
            f"Content-Type: {result.get('contentType')}. "
            f"Response: {result['text'][:200]}"
        ) from exc

    seats = payload.get("data")

    if not isinstance(seats, list):
        raise RuntimeError(
            "Unexpected seating-map response: missing data list."
        )

    total_results = payload.get("totalResults")

    if (
        isinstance(total_results, int)
        and total_results > len(seats)
    ):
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

    return unavailable


# --------------------------------------------------
# ERROR / RECOVERY NOTIFICATIONS
# --------------------------------------------------

def notify_event_error(
    state: dict,
    state_key: str,
    event: dict,
    error: Exception,
):
    """Notify only once while an error remains ongoing."""

    errors = state.setdefault("_monitor_errors", {})

    if state_key in errors:
        print("Error already reported. No duplicate alert.")
        return

    message = (
        "⚠️ RESERVIX MONITOR ERROR\n\n"
        f"Event: {event.get('title', state_key)}\n"
        f"Event ID: {event.get('event_id')}\n"
        f"Error: {error}\n\n"
        "Seat availability could not be checked."
    )

    telegram_send(message)

    errors[state_key] = {
        "error": str(error),
        "notified_at": datetime.now(TIMEZONE).isoformat(),
    }

    save_state(state)


def notify_event_recovery(
    state: dict,
    state_key: str,
    event: dict,
):
    """Notify when a previously failing event works again."""

    errors = state.setdefault("_monitor_errors", {})

    if state_key not in errors:
        return

    message = (
        "✅ RESERVIX MONITOR RECOVERED\n\n"
        f"Event: {event.get('title', state_key)}\n"
        f"Event ID: {event.get('event_id')}\n\n"
        "Seat availability monitoring is working again."
    )

    telegram_send(message)

    del errors[state_key]

    save_state(state)


# --------------------------------------------------
# MAIN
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

    print(
        f"Current German time: {datetime.now(TIMEZONE)}"
    )

    print(f"Events loaded: {len(config)}")
    print(f"Events selected: {len(events)}")

    if not events:
        print("No upcoming events.")
        return

    for event in events:
        print(
            f"SELECTED: {event['event_id']} | "
            f"{event['date']} | {event['title']}"
        )

    successful_checks = 0
    failed_checks = 0
    alerts_sent = 0

    with sync_playwright() as playwright:

        browser = playwright.firefox.launch(
            headless=True,
        )

        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            timezone_id="Europe/Berlin",
        )

        page = context.new_page()

        page.set_default_timeout(BROWSER_TIMEOUT)

        for event in events:

            event_id = str(
                event.get("event_id", "")
            ).removeprefix("e")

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

            if not (event.get("event_url") or event.get("url")):
                missing.append("event_url")

            if missing:
                print(
                    f"Skipping invalid event: "
                    f"{', '.join(missing)}"
                )
                failed_checks += 1
                continue

            title = event["title"]
            state_key = f"{event_id}-{title}"

            print(f"\nChecking: {title}")

            try:
                current = get_booked_count(page, event)

                print(f"Unavailable seats: {current}")

                previous = state.get(state_key)

                # Migrate old numeric-only state keys.
                if previous is None and event_id in state:
                    previous = state[event_id]
                    state[state_key] = previous
                    del state[event_id]

                if previous is None:
                    state[state_key] = current

                    save_state(state)

                    print(
                        "Initial baseline saved. "
                        "No notification sent."
                    )

                else:
                    try:
                        previous = int(previous)
                    except (ValueError, TypeError):
                        raise RuntimeError(
                            f"Invalid previous count: {previous}"
                        )

                    if current > previous:

                        message = (
                            f"{title}\n"
                            f"Unavailable seats: {current}\n"
                            f"Previously: {previous}\n"
                            f"Change: +{current - previous}"
                        )

                        telegram_send(message)

                        alerts_sent += 1

                        print(
                            "Telegram seat-change notification sent."
                        )

                    if current != previous:
                        state[state_key] = current
                        save_state(state)

                notify_event_recovery(
                    state,
                    state_key,
                    event,
                )

                successful_checks += 1

            except Exception as exc:

                failed_checks += 1

                print(
                    f"ERROR checking event {event_id}: {exc}",
                    file=sys.stderr,
                )

                try:
                    notify_event_error(
                        state,
                        state_key,
                        event,
                        exc,
                    )

                except Exception as telegram_exc:
                    print(
                        f"ERROR sending failure notification: "
                        f"{telegram_exc}",
                        file=sys.stderr,
                    )

        browser.close()

    print("\n--------------------------------")
    print("MONITORING SUMMARY")
    print("--------------------------------")

    print(f"Successful checks: {successful_checks}")
    print(f"Failed checks: {failed_checks}")
    print(f"Seat alerts sent: {alerts_sent}")

    if failed_checks:
        print(
            "\nWARNING: Some events could not be monitored.",
            file=sys.stderr,
        )

    if successful_checks == 0:
        raise RuntimeError(
            "No events were successfully monitored."
        )

    print("\nMonitoring finished.")


# --------------------------------------------------
# ENTRY POINT
# --------------------------------------------------

if __name__ == "__main__":

    try:
        main()

    except Exception as exc:

        print(
            f"FATAL MONITOR ERROR: {exc}",
            file=sys.stderr,
        )

        try:
            telegram_send(
                "🚨 RESERVIX MONITOR FATAL ERROR\n\n"
                f"{exc}\n\n"
                "The monitoring run could not complete."
            )
        except Exception as telegram_exc:
            print(
                f"Telegram notification failed: {telegram_exc}",
                file=sys.stderr,
            )

        sys.exit(1)