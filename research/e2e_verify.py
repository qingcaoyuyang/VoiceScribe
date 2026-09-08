#!/usr/bin/env python3
# 端到端验证：本地音频 -> TOS 上传 -> 预签名 URL -> ASR 2.0 submit -> 轮询 query
#               -> 保存原始 JSON -> 删除 TOS 对象 -> 打印说话人分离统计
# 全程脱敏：不打印 API Key / AK / SK / 完整预签名 URL。
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

ENV_PATH = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/.env"
SUBMIT = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
QUERY = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
OUT_DIR = "/tmp/vstest/e2e"
AUDIO = "/tmp/vstest/e2e/meeting_16k.wav"
FORMAT = "wav"


def load_env(path):
    cfg = {}
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        cfg[k.strip()] = v.strip().strip(chr(34) + chr(39))
    return cfg


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def asr_post(url, key, req_id, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Api-Key", key)
    req.add_header("X-Api-Resource-Id", "volc.seedasr.auc")
    req.add_header("X-Api-Request-Id", req_id)
    req.add_header("X-Api-Sequence", "-1")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")


def hget(hdrs, name):
    for k, v in hdrs.items():
        if k.lower() == name.lower():
            return v
    return None


def main():
    cfg = load_env(ENV_PATH)
    key = cfg["VS_SPEECH_API_KEY"]
    bucket = cfg["VS_TOS_BUCKET"]
    region = cfg.get("VS_TOS_REGION", "cn-beijing")
    endpoint = cfg.get("VS_TOS_ENDPOINT", "tos-cn-beijing.volces.com")
    ssd = cfg.get("VS_SSD_VERSION", "300")
    if not bucket:
        log("ERROR: VS_TOS_BUCKET empty")
        return 1
    log("bucket=%s region=%s ssd_version=%s" % (bucket, region, ssd))
    log("audio=%s size=%.1fMB" % (AUDIO, os.path.getsize(AUDIO) / 1048576.0))

    import tos
    client = tos.TosClientV2(ak=cfg["VS_TOS_AK"], sk=cfg["VS_TOS_SK"], endpoint=endpoint, region=region)

    # 1) 上传
    obj_key = "e2e/%s.wav" % uuid.uuid4().hex[:12]
    t0 = time.time()
    client.put_object_from_file(bucket, obj_key, AUDIO)
    log("uploaded -> %s (%.1fs)" % (obj_key, time.time() - t0))

    try:
        # 2) 预签名 URL（GET，1 小时有效）
        pre = client.pre_signed_url(tos.HttpMethodType.Http_Method_Get, bucket, obj_key, expires=3600)
        signed = pre.signed_url
        log("presigned url OK (host=%s, len=%d, redacted)" % (signed.split("/")[2], len(signed)))

        # 3) submit
        task_id = str(uuid.uuid4())
        body = {
            "audio": {
                "url": signed,
                "format": FORMAT,
                "codec": "raw",
                "rate": 16000,
                "bits": 16,
                "channel": 1,
            },
            "request": {
                "model_name": "bigmodel",
                "enable_speaker_info": True,
                "show_utterances": True,
                "ssd_version": ssd,
                "enable_itn": True,
                "enable_punc": True,
            },
        }
        code, hdrs, raw = asr_post(SUBMIT, key, task_id, body)
        sc = hget(hdrs, "X-Api-Status-Code")
        log("submit HTTP=%d status-code=%s message=%s" % (code, sc, hget(hdrs, "X-Api-Message")))
        log("task_id (=X-Api-Request-Id) %s" % task_id)
        if sc != "20000000":
            log("submit body: %s" % raw[:500].replace(key, "<REDACTED>"))
            return 1

        # 4) 轮询 query
        result = None
        deadline = time.time() + 900
        attempt = 0
        while time.time() < deadline:
            attempt += 1
            qc, qh, qraw = asr_post(QUERY, key, task_id, {})
            qsc = hget(qh, "X-Api-Status-Code")
            qmsg = hget(qh, "X-Api-Message")
            if attempt <= 3 or attempt % 5 == 0:
                log("query#%d status-code=%s message=%s" % (attempt, qsc, str(qmsg)[:80]))
            if qsc == "20000001":
                time.sleep(min(10 + attempt * 2, 30))
                continue
            if qsc == "20000000":
                result = json.loads(qraw)
                log("query SUCCESS after %d attempts (%.0fs)" % (attempt, time.time() - t0))
                break
            log("query FAILED status-code=%s message=%s body=%s" % (qsc, str(qmsg)[:120], qraw[:400].replace(key, "<REDACTED>")))
            return 1
        if result is None:
            log("TIMEOUT: 900s exceeded")
            return 1

        # 5) 落盘原始 JSON
        os.makedirs(OUT_DIR, exist_ok=True)
        raw_path = os.path.join(OUT_DIR, "asr_result_raw.json")
        io.open(raw_path, "w", encoding="utf-8").write(json.dumps(result, ensure_ascii=False, indent=2))
        log("raw json saved: %s (%.1fKB)" % (raw_path, os.path.getsize(raw_path) / 1024.0))

        # 6) 统计
        text_all = (result.get("result") or {}).get("text") or ""
        utts = (result.get("result") or {}).get("utterances") or []
        log("top-level keys: %s" % sorted(result.keys()))
        log("result keys: %s" % sorted((result.get("result") or {}).keys()))
        log("full text chars=%d" % len(text_all))
        log("utterances=%d" % len(utts))
        if utts:
            u0 = utts[0]
            log("utterance keys: %s" % sorted(u0.keys()))
            log("has words: %s (count=%d)" % ("words" in u0, len(u0.get("words") or [])))
            log("additions: %s" % json.dumps(u0.get("additions") or {}, ensure_ascii=False)[:200])
            spk = {}
            for u in utts:
                s = (u.get("additions") or {}).get("speaker", "?")
                d = spk.setdefault(s, {"n": 0, "ms": 0})
                d["n"] += 1
                d["ms"] += (u.get("end_time") or 0) - (u.get("start_time") or 0)
            log("SPEAKERS DETECTED = %d" % len(spk))
            for s in sorted(spk, key=lambda x: str(x)):
                log("  speaker %-4s utterances=%-4d total=%.1f min" % (s, spk[s]["n"], spk[s]["ms"] / 60000.0))
            log("--- first 5 utterances ---")
            for u in utts[:5]:
                s = (u.get("additions") or {}).get("speaker", "?")
                log("  [%s] %6.1fs-%6.1fs  %s" % (s, (u.get("start_time") or 0) / 1000.0, (u.get("end_time") or 0) / 1000.0, (u.get("text") or "")[:60]))
            log("--- audio_info ---")
            log("  %s" % json.dumps(result.get("audio_info") or {}, ensure_ascii=False)[:300])
        return 0
    finally:
        # 7) 清理 TOS 对象（不等 1 天生命周期）
        try:
            client.delete_object(bucket, obj_key)
            log("cleanup: deleted %s" % obj_key)
        except Exception as e:
            log("cleanup FAILED: %s (1-day lifecycle will handle it)" % str(e)[:200])


if __name__ == "__main__":
    raise SystemExit(main())
