#!/usr/bin/env python3
"""诊断 TOS 开通状态。输出不含密钥。"""
import sys

ENV_PATH = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/.env"

def load_env(path):
    cfg = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg

cfg = load_env(ENV_PATH)
ak, sk = cfg["VS_TOS_AK"], cfg["VS_TOS_SK"]
region = cfg.get("VS_TOS_REGION", "cn-beijing")
endpoint = cfg.get("VS_TOS_ENDPOINT", "tos-cn-beijing.volces.com")
print(f"endpoint={endpoint} region={region} ak_len={len(ak)} sk_len={len(sk)}")

import tos
client = tos.TosClientV2(ak=ak, sk=sk, endpoint=endpoint, region=region)

# 1) ListBuckets 复测
try:
    out = client.list_buckets()
    print(f"list_buckets: OK status={out.status_code} count={len(out.buckets or [])}")
except Exception as e:
    print(f"list_buckets: FAIL {type(e).__name__} {str(e)[:300]}")

# 2) create_bucket 复测（换一个新后缀，确认错误码稳定）
import random, string
b = "vs-diag-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
try:
    client.create_bucket(b, acl=tos.ACLType.ACL_Private)
    print(f"create_bucket({b}): OK")
except Exception as e:
    msg = str(e)
    for key in ("code", "status_code", "ec", "message"):
        pass
    print(f"create_bucket({b}): FAIL {type(e).__name__}")
    d = getattr(e, "code", None)
    print(f"  code={d} status={getattr(e,'status_code',None)} ec={getattr(e,'ec',None)}")
    print(f"  message={getattr(e,'message',None)}")
