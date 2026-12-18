"""Single entry point: Telegram listener + daily scheduler in one process.

    .venv\\Scripts\\python -m app.run

Stop with Ctrl+C. IB Gateway must be running and logged in (paper, port 4002).
"""
import logging
import threading
import time

from .logsetup import setup_logging


def main() -> None:
    setup_logging("bot")
    log = logging.getLogger("app.run")

    from .scheduler import _notify, build_scheduler
    from .telegram_listener import main as listener_main

    stop = threading.Event()
    sched = build_scheduler()
    sched.start()
    for job in sched.get_jobs():
        log.info("Scheduled %-8s next run %s", job.id, job.next_run_time)

    listener = threading.Thread(target=listener_main, kwargs={"stop_event": stop},
                                name="telegram", daemon=True)
    listener.start()
    _notify("Trading bot started. Send /status or /help.")

    from .config import load_config
    from .heartbeat import CLIENT_OFFSET, INTERVAL_SECONDS, beat, heartbeat_url

    hb_url = heartbeat_url()
    broker_cfg = load_config()["broker"]
    log.info("Heartbeat %s", "on" if hb_url else "off (HEALTHCHECK_URL not set)")
    next_beat = time.monotonic() + 60  # give the gateway a minute after start-up

    try:
        while listener.is_alive():
            if hb_url and time.monotonic() >= next_beat:
                try:
                    beat(hb_url, broker_cfg["host"], int(broker_cfg["port"]),
                         int(broker_cfg["client_id"]) + CLIENT_OFFSET)
                except Exception:
                    log.exception("Heartbeat failed")
                next_beat = time.monotonic() + INTERVAL_SECONDS
            time.sleep(1)
        log.error("Telegram listener stopped unexpectedly.")
    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        stop.set()
        sched.shutdown(wait=False)


if __name__ == "__main__":
    main()
