"""Probe GeeTest v4 solving against a live captcha_id.

Temporary diagnostics: prints the served captcha types and whether the
word/nine solvers produce an accepted seccode. No site credentials involved.
"""

import asyncio
import collections
import os

from wulu_geetest_bypass import Geetest

CAPTCHA_ID = os.environ.get('CAPTCHA_ID', 'cc96d05ba8b60f9112f76e18526fcb73')


async def main():
    client = Geetest(captcha_id=CAPTCHA_ID, risk_type='ai', lang='zh')
    counts = collections.Counter()
    attempts = collections.Counter()
    successes = collections.Counter()
    for index in range(14):
        try:
            data = await client.load()
        except Exception as exc:
            print(f'load {index} failed: {type(exc).__name__}', flush=True)
            continue
        kind = data.get('captcha_type')
        counts[kind] += 1
        print(f'load {index}: type={kind}', flush=True)
        if kind not in ('word', 'nine'):
            continue
        attempts[kind] += 1
        try:
            response = await client.verify(data)
        except Exception as exc:
            print(f'verify {kind} failed: {type(exc).__name__}', flush=True)
            continue
        payload = response.get('data', {})
        ok = payload.get('result') == 'success' and bool(payload.get('seccode'))
        print(
            f'verify {kind}: status={response.get("status")} '
            f'result={payload.get("result")} seccode={bool(payload.get("seccode"))}',
            flush=True,
        )
        if ok:
            successes[kind] += 1
    print('counts:', dict(counts), flush=True)
    print('attempts:', dict(attempts), flush=True)
    print('successes:', dict(successes), flush=True)


if __name__ == '__main__':
    asyncio.run(main())
