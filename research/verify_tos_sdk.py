#!/usr/bin/env python3
"""V2 验证：用官方 tos SDK + arkcli STS 临时凭据，只读列举 TOS 存储桶。
不创建/修改/删除任何资源。输出对凭据脱敏。"""
import os, re, sys, datetime, warnings
warnings.filterwarnings("ignore")

ENV = os.path.expanduser("~/.arkcli/.env")
vals = {}
for line in open(ENV, encoding="utf-8"):
    m = re.match(r'^([A-Z_]+)=(.*)$', line.strip())
    if m:
        vals[m.group(1)] = m.group(2).strip().strip('"')

ak  = vals.get("VOLCENGINE_STS_ACCESS_KEY")
sk  = vals.get("VOLCENGINE_STS_SECRET_KEY")
tok = vals.get("VOLCENGINE_STS_SESSION_TOKEN")
exp = vals.get("VOLCENGINE_STS_EXPIRES_AT_MS")

if not (ak and sk):
    print("RESULT: NO_STS  arkcli .env 中无 STS AK/SK")
    sys.exit(0)

now_ms = int(datetime.datetime.now().timestamp() * 1000)
if exp:
    left_min = (int(exp) - now_ms) / 60000
    print(f"STS_REMAINING_MIN: {left_min:.1f}")
    if left_min <= 0:
        print("RESULT: STS_EXPIRED  临时凭据已过期，需刷新 arkcli 登录态")
        sys.exit(0)

import tos
ENDPOINT = "tos-cn-beijing.volces.com"
REGION   = "cn-beijing"

def mask(s):
    if not s: return s
    return s[:6] + "****" + s[-4:] if len(s) > 12 else "****"

try:
    client = tos.TosClientV2(
        ak=ak, sk=sk, endpoint=ENDPOINT, region=REGION,
        security_token=tok if tok else None,
    )
    resp = client.list_buckets()
    names = [b.name for b in (resp.buckets or [])]
    print(f"RESULT: TOS_OK")
    print(f"BUCKET_COUNT: {len(names)}")
    for n in names[:20]:
        print("  - " + n)
except tos.exceptions.TosServerError as e:
    print(f"RESULT: TOS_SERVER_ERROR  status={e.status_code} code={e.code}")
    print(f"MESSAGE: {str(e.message)[:300]}")
except Exception as e:
    msg = str(e)
    if ak: msg = msg.replace(ak, "<AK_MASKED>")
    print(f"RESULT: ERROR  {type(e).__name__}: {msg[:300]}")

