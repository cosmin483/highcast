"""Command line: python -m highcast <command>

  worker     run the always-on pipeline (fetch, predict, retrain)
  serve      run the dashboard
  backfill   download/refresh history once
  train      train and select a model now
  status     print a short summary of the data
"""
from __future__ import annotations

import logging
import sys


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "worker":
        from .worker import run
        run()
    elif cmd == "serve":
        import uvicorn
        from .config import settings
        uvicorn.run("highcast.web.app:app", host="0.0.0.0", port=settings.port, log_level="info")
    elif cmd == "backfill":
        from . import db, pipeline
        db.migrate()
        pipeline.backfill(full="--full" in sys.argv)
    elif cmd == "train":
        from . import db, models
        db.migrate()
        print(models.train_and_select())
    elif cmd == "status":
        from . import db
        db.migrate()
        for table in ("stations", "events", "buckets", "observations", "daily_highs", "forecasts",
                      "predictions", "paper_bets", "model_runs"):
            print(f"{table:14} {db.scalar(f'SELECT count(*) FROM {table}'):>10,}")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
