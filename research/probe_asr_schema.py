#!/usr/bin/env python3
# 零成本校验 ASR 提交接口：鉴权头 + Resource-Id + 请求体 schema。
# 用一个不可达 URL 提交，预期返回任务受理（随后查询会显示下载失败），而非鉴权错误。
# 失败任务不产生音频处理计费。输出脱敏，绝不打印 API Key。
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


def redact(s, key):
    return s.replace(key, "<REDACTED>") if key else s


def header_of(hdrs, name):
    for k, v in hdrs.items():
        if k.lower() == name.lower():
            return v
    return None


def main():
    cfg = load_env(ENV_PATH)
    key = cfg.get("VS_SPEECH_API_KEY", "")
    if not key:
        print("ERROR: VS_SPEECH_API_KEY missing")
        return 1
    print("api key: <redacted len=%d>" % len(key))

    fake_url = "https://example.invalid/voicescribe-schema-probe.mp3"
    req_id = str(uuid.uuid4())
    body = {
        "audio": {
            "url": fake_url,
            "format": "mp3",
            "codec": "raw",
            "rate": 16000,
            "bits": 16,
            "channel": 1,
        },
        "request": {
            "model_name": "bigmodel",
            "enable_speaker_info": True,
            "show_utterances": True,
            "ssd_version": "300",
            "enable_itn": True,
            "enable_punc": True,
        },
    }
    print("request id:", req_id)
    print("submit body:", json.dumps(body, ensure_ascii=False))

    code, hdrs, raw = post(SUBMIT, key, req_id, body)
    print("")
    print("[submit] HTTP %d" % code)
    print("[submit] X-Tt-Logid:", header_of(hdrs, "X-Tt-Logid"))
    print("[submit] X-Api-Status-Code:", header_of(hdrs, "X-Api-Status-Code"))
    print("[submit] X-Api-Message:", header_of(hdrs, "X-Api-Message"))
    print("[submit] all headers:")
    for k, v in hdrs.items():
        print("    %s: %s" % (k, redact(str(v)[:200], key)))
    print("[submit] body:", redact(raw[:1200], key))

    task_id = None
    try:
        j = json.loads(raw)
        pm = j.get("payload_msg") or {}
        task_id = pm.get("task_id") or j.get("task_id")
    except Exception:
        pass

    if task_id:
        print("")
        print("task accepted: task_id=%s" % task_id)
        print("=> 鉴权头 / Resource-Id / 请求体 schema 全部正确（含 ssd_version=300）")
        qcode, qhdrs, qraw = post(QUERY, key, task_id, {})
        print("")
        print("[query] HTTP %d" % qcode)
        print("[query] body:", redact(qraw[:1500], key))
    else:
        print("")
        print("=> 任务未受理。错误码解读：401/403=鉴权；400=参数；其他=服务端限制")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
