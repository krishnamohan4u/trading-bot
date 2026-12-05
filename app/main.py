import logging
from pathlib import Path
from .config import load_config
from .ib_client import IBClient
from .data import bars_to_dataframe, compute_indicators
from .strategy import evaluate_trend_volume_swing_long

logs_dir = Path(__file__).resolve().parent.parent / "logs"
logs_dir.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(logs_dir / "app.log")
    ]
)
logger = logging.getLogger(__name__)

def main():
    cfg = load_config()
    logger.info(f"Execution mode: {cfg['execution_mode']}")
    logger.info(f"Watchlist: {cfg.get('watchlist', [])}")

    ib = IBClient(
        host=cfg["broker"]["host"],
        port=cfg["broker"]["port"],
        client_id=cfg["broker"]["client_id"]
    )

    try:
        ib.connect()
        logger.info("IB Gateway connected successfully")

        net_liq = ib.get_account_value("NetLiquidation")
        logger.info(f"Account NetLiquidation: {net_liq}")

        watchlist = cfg.get("watchlist", [])
        strategy_params = cfg.get("strategy", {}).get("params", {})

        for symbol in watchlist:
            try:
                contract = ib.get_stock_contract(symbol)
                bars = ib.request_historical_bars(contract, duration="1 Y", bar_size="1 day")
                df = bars_to_dataframe(bars)
                if df.empty:
                    logger.warning(f"No historical bars for {symbol}")
                    continue

                indicators = compute_indicators(df)
                logger.info(f"{symbol} indicators: {indicators}")

                # v1 minimal: assume earnings OK (we will add real earnings gate later)
                earnings_status = "PASS"

                result = evaluate_trend_volume_swing_long(
                    indicators=indicators,
                    earnings_status=earnings_status,
                    params=strategy_params,
                )
                logger.info(f"{symbol} decision: {result['decision']} ({result.get('reason')})")

            except Exception as e:
                logger.error(f"Error processing {symbol}: {e}", exc_info=True)

    except Exception as e:
        logger.error(f"Error during execution: {e}", exc_info=True)
    finally:
        ib.disconnect()
        logger.info("IB Gateway disconnected")

if __name__ == "__main__":
    main()
