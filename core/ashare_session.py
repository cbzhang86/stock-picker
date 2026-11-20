"""SSE/SZSE stock cancellation windows; holiday calendar is a separate input.

Rules must be checked for the applicable date and any exchange exceptions.
Sources: https://www.sse.com.cn/lawandrules/sselawsrules2025/fund/trading/c/c_20260424_10817739.shtml
and https://investor.szse.cn/knowledge/stock/deal/t20171016_538498.html
"""
from datetime import date, time


def continuous_session_end(at):
    """Return the exclusive end of the current continuous-auction session."""
    t = at.time()
    if time(9, 30) <= t < time(11, 30):
        return at.replace(hour=11, minute=30, second=0, microsecond=0)
    if time(13) <= t < time(14, 57):
        return at.replace(hour=14, minute=57, second=0, microsecond=0)
    return None


def sh_sz_cancel_allowed(code, at):
    # This helper is restricted to the examined modern stock-rule period.
    if at.date() < date(2023, 1, 1) or not str(code).startswith(('0', '3', '6')):
        return False
    t = at.time()
    return (time(9, 15) <= t < time(9, 20) or
            time(9, 30) <= t < time(11, 30) or
            time(13, 0) <= t < time(14, 57))
