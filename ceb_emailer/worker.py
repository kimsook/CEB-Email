"""Background entry point; this module never imports Qt or the desktop interface."""
from __future__ import annotations
import argparse
import json
import math
import sys
import time
from .delivery import run_once
from .storage import Store


def main(argv=None):
    parser=argparse.ArgumentParser(description='Process approved CEB Emailer queue')
    parser.add_argument('--data-dir')
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--poll-seconds',type=float,default=10)
    args=parser.parse_args(argv)
    if not math.isfinite(args.poll_seconds) or args.poll_seconds<1:
        parser.error('--poll-seconds must be a finite value of at least one')
    try:
        store=Store(args.data_dir)
        while True:
            result=run_once(store)
            if sys.stdout is not None and (args.once or result['submitted'] or result['recovered']):
                print(json.dumps(result),flush=True)
            if args.once:
                return 0
            time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        if sys.stderr is not None:
            print(f'CEB Emailer worker stopped ({type(exc).__name__}). Open History and review before continuing.',file=sys.stderr)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
