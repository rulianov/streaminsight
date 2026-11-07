"""d_responders.py <source-id> <seconds>: ask `si.v1.probe.cmd.<id>.state` every 200 ms with request-reply and count how many pods answer.
FAIL if any request is answered by more than one pod (a duplicate responder would run a command twice). A request with no responder is counted and reported (the gateway answers
"receiver is starting" in that case), and more than 2 consecutive misses (0.4 s) is a FAIL: a make-before-break must not leave a gap."""
from lib13 import *

sid, seconds = sys.argv[1], float(sys.argv[2])


async def main():
    nc = await nats_connect()
    subject, body = f"si.v1.probe.cmd.{sid}.state", b'{"v":1,"args":{}}'
    inbox, replies = nc.new_inbox(), []
    async def on_reply(m):
        replies.append((m.data, time.time()))
    sub = await nc.subscribe(inbox, cb=on_reply)
    end, sent, dupes, misses, worst = time.time() + seconds, 0, 0, 0, 0
    run_len = 0
    while time.time() < end:
        n0 = len(replies)
        await nc.publish(subject, body, reply=inbox)
        await asyncio.sleep(0.2)
        got = len(replies) - n0
        sent += 1
        if got > 1:
            dupes += 1
        if got == 0:
            misses += 1
            run_len += 1
            worst = max(worst, run_len)
        else:
            run_len = 0
    await nc.close()
    info(f"requests {sent}, answered by >1 pod {dupes}, unanswered {misses}, longest unanswered run {worst}")
    check("no request answered by two pods", dupes == 0)
    check("no gap longer than 0.4 s", worst <= 2, f"{worst} consecutive misses")

run(main())
finish()
