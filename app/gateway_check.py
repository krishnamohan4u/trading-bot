"""Does IB Gateway really answer, and is it connected to IBKR?

An open port proves little: on 2026-12-18 the gateway sat at "Connecting to
server..." for 12 hours with its port open while every request timed out.
"""
import logging

from ib_insync import IB

logger = logging.getLogger(__name__)

BROKEN = {1100, 2110}  # gateway is up, but cut off from IBKR's servers
RESTORED = {1101, 1102}


def gateway_problem(host: str, port: int, client_id: int, timeout: float = 20.0) -> str | None:
    """None if the gateway answers and is connected to IBKR, else a short reason."""
    ib = IB()
    ib.RequestTimeout = timeout
    cut_off = False

    def on_error(_req_id, code, _message, _contract):
        nonlocal cut_off
        if code in BROKEN:
            cut_off = True
        elif code in RESTORED:
            cut_off = False

    ib.errorEvent += on_error
    try:
        ib.connect(host, port, clientId=client_id, readonly=True, timeout=timeout)
        ib.reqCurrentTime()
        ib.sleep(1)  # let a "connection lost" message arrive
        return "not connected to IBKR" if cut_off else None
    except Exception as exc:  # any failure here means the bot can't use the gateway
        return f"not answering ({type(exc).__name__})"
    finally:
        ib.disconnect()
