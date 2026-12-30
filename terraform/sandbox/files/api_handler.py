"""sandbox-api-handler: a do-almost-nothing function for the M8 latency fixture.

It exists to produce real Lambda metrics (Duration, Invocations) and real
cold starts for the latency tools to read. It touches no AWS service and no data.
"""

import json
import time

STARTED = time.time()  # module import = init phase; a cold start runs this once


def handler(event, context):
    """Lambda entry point: sleep a few milliseconds and report how long the instance has been warm.

    Args:
        event: The invocation event (ignored).
        context: The Lambda context (ignored).

    Returns:
        An HTTP-style response with status 200 and a small JSON body.
    """
    time.sleep(0.002)  # a few ms of "work", so Duration isn't zero
    return {"statusCode": 200, "body": json.dumps({"ok": True, "warm_for_s": round(time.time() - STARTED, 1)})}
