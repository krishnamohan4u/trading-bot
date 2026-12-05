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

    try:
        while listener.is_alive():
            time.sleep(1)
        log.error("Telegram listener stopped unexpectedly.")
    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        stop.set()
        sched.shutdown(wait=False)


if __name__ == "__main__":
    main()
