#!/usr/bin/env python3
# 探测 submit 返回空 body 时 task_id 的来源：
# 假设 A: task_id == 我们发送的 X-Api-Request-Id（响应头有回显）
# 假设 B: URL 不可达导致任务未创建，需换可达 URL
# 零成本：query 不产生音频处理费用。输出脱敏。
import json
import urllib.error
import urllib.request
import uuid

ENV_PATH = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/.env"
SUBMIT = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
QUERY = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"


def load_env(path):
    cfg = {}
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        cfg[k.strip()] = v.strip().strip(chr(34) + chr(39))
    return cfg


def post(url, key, req_id, body):
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Api-Key", key)
    req.add_header("X-Api-Resource-Id", "volc.seedasr.auc")
    req.add_header("X-Api-Request-Id", req_id)
    req.add_header("X-Api-Sequence", "-1")
    try:
        with urllib.request.urlopen(req, timeout=40) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode("utf-8", "replace")


def hget(hdrs, name):
    for k, v in hdrs.items():
        if k.lower() == name.lower():
            return v
    return None


def redact(s, key):
    return s.replace(key, "<REDACTED>") if key else s


def main():
    cfg = load_env(ENV_PATH)
    key = cfg.get("VS_SPEECH_API_KEY", "")
    rid = str(uuid.uuid4())
    body = {
        "audio": {
            "url": "https://example.invalid/probe.mp3",
            "format": "mp3",
        },
        "request": {
            "model_name": "bigmodel",
            "enable_speaker_info": True,
            "show_utterances": True,
            "ssd_version": "300",
        },
    }
    code, hdrs, raw = post(SUBMIT, key, rid, body)
    print("[submit] HTTP %d  status-code=%s  message=%s" % (
        code, hget(hdrs, "X-Api-Status-Code"), hget(hdrs, "X-Api-Message")))
    print("[submit] echoed X-Api-Request-Id:", hget(hdrs, "X-Api-Request-Id"))
    print("[submit] body:", redact(raw[:400], key))

    # 假设 A：用我们发送的 rid 当 task_id 去 query
    for label, tid in (("sent-rid", rid),):
        qc, qh, qraw = post(QUERY, key, tid, {})
        print("")
        print("[query %s] HTTP %d  status-code=%s  message=%s" % (
            label, qc, hget(qh, "X-Api-Status-Code"), hget(qh, "X-Api-Message")))
        print("[query %s] body:" % label, redact(qraw[:800], key))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
