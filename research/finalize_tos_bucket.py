#!/usr/bin/env python3
# 补完已创建的中转桶：验证 ACL / 生命周期 / location，并把桶名写回 .env。
# 不重复建桶。输出脱敏，绝不打印任何密钥。
import io
import os
import re
import sys

ENV_PATH = "/Users/juewei/Documents/ClaudeCode/MakePPT/VoiceScribe/.env"
BUCKET = "voicescribe-transit-<random-suffix>"


def load_env(path):
    cfg = {}
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        cfg[k.strip()] = v.strip().strip(chr(34) + chr(39))
    return cfg


def main():
    cfg = load_env(ENV_PATH)
    ak, sk = cfg.get("VS_TOS_AK"), cfg.get("VS_TOS_SK")
    region = cfg.get("VS_TOS_REGION", "cn-beijing")
    endpoint = cfg.get("VS_TOS_ENDPOINT", "tos-cn-beijing.volces.com")
    if not ak or not sk:
        print("ERROR: AK/SK missing in .env")
        return 1

    import tos
    client = tos.TosClientV2(ak=ak, sk=sk, endpoint=endpoint, region=region)

    # 1) 桶必须存在
    out = client.list_buckets()
    names = [b.name for b in (out.buckets or [])]
    print("buckets in account:", names)
    if BUCKET not in names:
        print("ERROR: bucket not found:", BUCKET)
        return 1
    print("bucket exists:", BUCKET)

    # 2) ACL 自检（私有 = 无 public-read 授权）
    acl = client.get_bucket_acl(BUCKET)
    grants = []
    for g in acl.grants:
        canned = getattr(g.grantee, "canned", None)
        grants.append(str(getattr(canned, "value", canned)) + "/" + str(getattr(g.permission, "value", g.permission)))
    print("acl grants:", grants or "(empty)")
    joined = " ".join(grants).lower()
    if "public" in joined or "all_users" in joined:
        print("WARN: bucket ACL may be public! review needed")
    else:
        print("acl check: private OK (no public grant)")

    # 3) 生命周期自检
    lc = client.get_bucket_lifecycle(BUCKET)
    ok_days = False
    for r in lc.rules:
        exp = r.expiration
        days = exp.days if exp else None
        st = r.status.value if getattr(r.status, "value", None) else r.status
        print("lifecycle rule: id=%s prefix=%r status=%s expiration_days=%s" % (r.id, r.prefix, st, days))
        if days == 1:
            ok_days = True
    print("lifecycle check:", "OK (1 day auto-expire)" if ok_days else "MISSING 1-day rule")

    # 4) location 自检
    loc = client.get_bucket_location(BUCKET)
    print("location: region=%s" % loc.region)

    # 5) 桶名写回 .env
    content = io.open(ENV_PATH, encoding="utf-8").read()
    new_content, n = re.subn(r"^\s*VS_TOS_BUCKET\s*=.*$", "VS_TOS_BUCKET=" + BUCKET, content, flags=re.MULTILINE)
    if n != 1:
        print("WARN: VS_TOS_BUCKET replace count=%d, .env NOT modified" % n)
        return 2
    io.open(ENV_PATH, "w", encoding="utf-8").write(new_content)
    os.chmod(ENV_PATH, 0o600)
    print("updated .env VS_TOS_BUCKET =", BUCKET)
    print("mode:", oct(os.stat(ENV_PATH).st_mode & 0o777))
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
