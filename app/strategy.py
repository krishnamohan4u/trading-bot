from typing import Dict, Any, Optional
import logging
import math

logger = logging.getLogger(__name__)

def evaluate_trend_volume_swing_long(
    indicators: Dict[str, Any],
    earnings_status: str,  # "PASS" or "BLOCKED"
    params: Dict[str, Any]
) -> Dict[str, Any]:
    rules = {}
    critical_fail = False
    non_critical_fail = False

    def _num(key):
        v = indicators.get(key)
        if v is None:
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return None if math.isnan(v) else v

    current_price = _num("current_price")
    sma_50 = _num("sma_50")
    sma_200 = _num("sma_200")
    ret_1m = _num("return_1m_pct")
    avg_vol_30 = _num("avg_volume_30d")
    rsi_14 = _num("rsi_14")

    if current_price and sma_50:
        above_sma_50 = current_price > sma_50
        rules["price_above_sma_50"] = {
            "pass": above_sma_50,
            "current_price": current_price,
            "sma_50": sma_50,
        }
        if not above_sma_50:
            critical_fail = True
    else:
        rules["price_above_sma_50"] = {"pass": False, "reason": "insufficient_data"}
        critical_fail = True

    if current_price and sma_200:
        above_sma_200 = current_price > sma_200
        rules["price_above_sma_200"] = {
            "pass": above_sma_200,
            "current_price": current_price,
            "sma_200": sma_200,
        }
        if not above_sma_200:
            critical_fail = True
    else:
        rules["price_above_sma_200"] = {"pass": False, "reason": "insufficient_data"}
        critical_fail = True

    min_ret = params.get("min_return_1m_pct", 3.0)
    max_ret = params.get("max_return_1m_pct", 10.0)
    if ret_1m is not None:
        ret_ok = min_ret <= ret_1m <= max_ret
        rules["return_1m_in_range"] = {
            "pass": ret_ok,
            "return_1m_pct": ret_1m,
            "min": min_ret,
            "max": max_ret,
        }
        if not ret_ok:
            non_critical_fail = True
    else:
        rules["return_1m_in_range"] = {"pass": False, "reason": "insufficient_data"}
        non_critical_fail = True

    min_vol = params.get("min_avg_volume_30d", 300000)
    if avg_vol_30 is not None:
        vol_ok = avg_vol_30 >= min_vol
        rules["avg_volume_30d_ok"] = {
            "pass": vol_ok,
            "avg_volume_30d": avg_vol_30,
            "min": min_vol,
        }
        if not vol_ok:
            critical_fail = True
    else:
        rules["avg_volume_30d_ok"] = {"pass": False, "reason": "insufficient_data"}
        critical_fail = True

    rsi_min = params.get("rsi_min", 45.0)
    rsi_max = params.get("rsi_max", 70.0)
    if rsi_14 is not None:
        rsi_ok = rsi_min <= rsi_14 <= rsi_max
        rules["rsi_in_range"] = {
            "pass": rsi_ok,
            "rsi_14": rsi_14,
            "min": rsi_min,
            "max": rsi_max,
        }
        if not rsi_ok:
            non_critical_fail = True
    else:
        rules["rsi_in_range"] = {"pass": False, "reason": "insufficient_data"}
        non_critical_fail = True

    earnings_ok = earnings_status == "PASS"
    rules["earnings_gate"] = {
        "pass": earnings_ok,
        "earnings_status": earnings_status,
    }
    if not earnings_ok:
        critical_fail = True

    if critical_fail:
        decision = "BLOCKED"
    elif non_critical_fail:
        decision = "WATCH"
    else:
        decision = "PASS"

    failed = [name for name, r in rules.items() if not r.get("pass")]
    reason = "all rules passed" if not failed else "failed: " + ", ".join(failed)

    return {
        "decision": decision,
        "rules": rules,
        "reason": reason,
    }
