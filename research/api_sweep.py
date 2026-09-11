#!/usr/bin/env python3
# S0 实机回归探针：对全部工程逐一打「播放源 Range / 波形 / 逐字稿 / 逐句即时切片」四个端点。
# 只读，不改任何数据。用法：.venv/bin/python research/api_sweep.py [base_url]
import json
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8787"


def get(path: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    """返回 (status, 小写头, 原始字节)。4xx/5xx 也照常返回，不抛异常。"""
    req = urllib.request.Request(BASE + path, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


def main() -> int:
    _, _, page = (lambda t: (t[0], t[1], json.loads(t[2])))(get("/api/projects"))
    rows = page["data"]["items"]
    bad: list[str] = []
    for p in rows:
        pid, name = p["id"], p["name"]
        tag = f"{name[:14]}({pid[:8]})"
        line = [f"{tag:<26}"]

        st, hd, body = get(f"/api/projects/{pid}/audio", {"Range": "bytes=0-1023"})
        line.append(f"audio={st}/{hd.get('content-type')}/{len(body)}B")
        if st != 206:
            bad.append(f"{tag} audio {st}")

        st, _, raw = get(f"/api/projects/{pid}/peaks")
        peaks = json.loads(raw) if st == 200 else {}
        line.append(f"peaks={st}/{len(peaks['data']['peaks']) if st == 200 else '-'}")
        if st != 200:
            bad.append(f"{tag} peaks {st}")

        st, _, raw = get(f"/api/projects/{pid}/transcript")
        utts = json.loads(raw)["data"]["utterances"] if st == 200 else []
        line.append(f"utts={len(utts) if st == 200 else '-'}")
        if st != 200:
            bad.append(f"{tag} transcript {st}")

        if utts:
            u = utts[0]
            q = urllib.parse.urlencode({"start": u["start_ms"], "end": u["end_ms"]})
            st, hd, body = get(f"/api/projects/{pid}/segment?{q}")
            line.append(f"seg={st}/{hd.get('content-type')}/{len(body)}B")
            if st != 200 or len(body) == 0:
                bad.append(f"{tag} segment {st}")

            speakers = {u.get("speaker_id") or "?" for u in utts}
            line.append(f"spk={len(speakers)}")
        print(" ".join(line))

    print(f"\n工程数={len(rows)} 失败项={len(bad)}")
    for b in bad:
        print("  FAIL", b)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
