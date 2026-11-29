"""Compact evidence of native completed-bar revisions (no fabricated OHLC)."""
import base64
import hashlib
import json
import math
import zlib
import pandas as pd


def fingerprints(bars, latest, max_bars=5000):
    columns = [c for c in ("open","high","low","close","volume") if c in bars]
    confirmed = bars.loc[bars.index <= latest, columns].tail(max_bars)
    result = {}
    for at, values in zip(confirmed.index, confirmed.to_numpy(dtype=float)):
        payload = json.dumps([columns,[float(x) if math.isfinite(x) else None for x in values]],
                             separators=(",",":"),allow_nan=False)
        result[at.isoformat()] = hashlib.sha256(payload.encode()).hexdigest()[:32]
    return result


def pack_fingerprints(values):
    rows = [[int(pd.Timestamp(at).timestamp()), digest] for at,digest in sorted(values.items())]
    return base64.b64encode(zlib.compress(json.dumps(rows,separators=(",",":")).encode(),9)).decode()


def unpack_fingerprints(value):
    if not value:
        return {}
    rows = json.loads(zlib.decompress(base64.b64decode(value,validate=True)))
    return {pd.Timestamp(at,unit="s",tz="UTC").isoformat():digest for at,digest in rows}


def observe_changes(bars, latest, previous, max_bars=5000):
    """Compare only the overlap of confirmed returned observations.

    A previously observed timestamp outside today's response is not evidence
    that it disappeared. Within the overlap its absence is explicit evidence.
    """
    old = unpack_fingerprints(previous.get("bar_fingerprints"))
    current = fingerprints(bars,latest,max_bars=max(len(bars),max_bars))
    first = bars.index[0]
    removed = sorted(at for at in old if first <= pd.Timestamp(at) <= latest and at not in current)
    revised = {at:{"old":old[at],"new":current[at]} for at in old.keys() & current.keys()
               if old[at] != current[at]}
    return removed,revised,pack_fingerprints(dict(list(current.items())[-max_bars:]))


def encode_recovery(value):
    """Lossless compression if the durable ledger grows beyond inline budget."""
    raw = json.dumps(value,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    if len(raw) <= 130000:
        return value
    packed = base64.b64encode(zlib.compress(raw.encode(),9)).decode()
    if len(packed) > 165000:
        raise ValueError("Recovery ledger requires durable archival; refusing truncation")
    return {"encoding":"json+zlib+base64-v1","payload":packed,
            "processed_through":value.get("processed_through"),
            "continuous_through":value.get("continuous_through"),
            "missing_count":len(value.get("open_gaps",{})),
            "pending_replay_count":len(value.get("pending_replay",[]))}


def decode_recovery(value):
    if value.get("encoding") == "json+zlib+base64-v1":
        return json.loads(zlib.decompress(base64.b64decode(value["payload"],validate=True)))
    return value
