#!/usr/bin/env python3
"""V2 验证：用 arkcli 的 STS 临时凭据探测火山 TOS 是否可用（ListBuckets）。
只做只读列举，不创建/删除任何资源。"""
import hashlib, hmac, os, re, sys, datetime, urllib.request, urllib.error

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
    print("RESULT: NO_STS  (arkcli .env 中无 STS AK/SK)")
    sys.exit(0)

now_ms = int(datetime.datetime.now().timestamp() * 1000)
if exp and now_ms > int(exp):
    print(f"RESULT: STS_EXPIRED  (过期 {round((now_ms-int(exp))/60000)} 分钟前)")

host    = "tos-cn-beijing.volces.com"
region  = "cn-beijing"
service = "tos"
method  = "GET"
uri     = "/"

t  = datetime.datetime.now(datetime.timezone.utc)
xdate   = t.strftime("%Y%m%dT%H%M%SZ")
shortd  = t.strftime("%Y%m%d")
payload = hashlib.sha256(b"").hexdigest()

headers = {
    "host": host,
    "x-tos-date": xdate,
    "x-tos-content-sha256": payload,
}
if tok:
    headers["x-tos-security-token"] = tok

signed_keys = ";".join(sorted(headers))
canon_h = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted(headers))
canon_req = f"{method}\n{uri}\n\n{canon_h}\n{signed_keys}\n{payload}"
scope = f"{shortd}/{region}/{service}/request"
sts = f"HMAC-SHA256\n{xdate}\n{scope}\n{hashlib.sha256(canon_req.encode()).hexdigest()}"

def sign(k, m): return hmac.new(k, m.encode(), hashlib.sha256).digest()
k = sign(sign(sign(sign(sk.encode(), shortd), region), service), "request")
signature = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()

headers["Authorization"] = (
    f"HMAC-SHA256 Credential={ak}/{scope}, "
    f"SignedHeaders={signed_keys}, Signature={signature}"
)

req = urllib.request.Request(f"https://{host}{uri}", headers=headers, method="GET")
try:
    with urllib.request.urlopen(req, timeout=25) as r:
        body = r.read().decode("utf-8", "replace")
        buckets = re.findall(r"<Name>([^<]+)</Name>", body)
        print(f"RESULT: TOS_OK  HTTP {r.status}")
        print(f"BUCKET_COUNT: {len(buckets)}")
        for b in buckets[:20]:
            print("  - " + b)
except urllib.error.HTTPError as e:
    body = e.read().decode("utf-8", "replace")[:600]
    # 脱敏：错误体可能回显 AK
    body = body.replace(ak, "<AK_MASKED>") if ak else body
    print(f"RESULT: TOS_HTTP_{e.code}")
    print(body)
except Exception as e:
    print(f"RESULT: ERROR  {type(e).__name__}: {e}")
