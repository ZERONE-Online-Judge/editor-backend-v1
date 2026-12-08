"""Keep the helper alive until its client has received canonical close ACK.

The canonical serve command releases its registry lease after the arena is
removed. Its return must not terminate the container while a concurrent close
exec is still syncing or writing its response. Only the controller, after that
response, requests normal termination of this wrapper's exact container.
"""
import json
import signal
import sys
import time

from . import taskfs


def serve(run=None, sleep=None, install_signal=None):
    run = taskfs.main if run is None else run
    sleep = time.sleep if sleep is None else sleep
    install_signal = signal.signal if install_signal is None else install_signal
    stopping = False
    def request_stop(*_):
        # Signal handlers must not acquire an Event/Condition lock held by
        # interrupted code in this same main thread.
        nonlocal stopping
        stopping = True
    previous = install_signal(signal.SIGTERM, request_stop)
    try:
        # A TERM arriving after close ACK but before canonical serve returns
        # cannot bypass its original registry lease release.
        run()
        while not stopping:
            sleep(.05)
    finally:
        install_signal(signal.SIGTERM, previous)


def main():
    try:
        taskfs.require(len(sys.argv) > 1 and sys.argv[1] == 'serve', 'Invalid helper lifetime action')
        serve()
    except taskfs.TaskFSCapacityError:
        print(json.dumps({'ready': False, 'error': 'capacity', 'retryable': True}), flush=True)
        print(json.dumps({'taskfs_error': 'capacity', 'retryable': True}), file=sys.stderr, flush=True)
        return 75
    except Exception as error:
        print(json.dumps({'ready': False, 'error': 'infrastructure', 'type': type(error).__name__}), flush=True)
        print(json.dumps({'taskfs_error': 'infrastructure', 'type': type(error).__name__,
                          'causes': taskfs.trusted_error_chain(error)}), file=sys.stderr, flush=True)
        return 70
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
