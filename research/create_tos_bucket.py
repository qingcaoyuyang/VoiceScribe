#!/usr/bin/env python3
"""一次性脚本：创建 VoiceScribe TOS 中转桶 + 1 天生命周期。输出不含任何密钥。"""
import os
import random
import re
import string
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

def main():
    cfg = load_env(ENV_PATH)
    ak = cfg.get("VS_TOS_AK")
    sk = cfg.get("VS_TOS_SK")
    region = cfg.get("VS_TOS_REGION", "cn-beijing")
    endpoint = cfg.get("VS_TOS_ENDPOINT", "tos-cn-beijing.volces.com")
    if not ak or not sk:
        print("ERROR: AK/SK missing in .env")
        sys.exit(1)

    import tos

    suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=6))
    bucket = f"voicescribe-transit-{suffix}"

    client = tos.TosClientV2(ak=ak, sk=sk, endpoint=endpoint, region=region)

    # 1) 创建私有标准存储桶
    client.create_bucket(
        bucket,
        acl=tos.ACLType.ACL_Private,
        storage_class=tos.StorageClassType.Storage_Class_Standard,
    )
    print(f"created bucket: {bucket}")

    # 2) 生命周期：所有对象 1 天后自动删除（兜底防遗留）
    rule = tos.models2.BucketLifeCycleRule(
        id="auto-expire-1d",
        prefix="",
        status=tos.StatusType.Status_Enable,
        expiration=tos.models2.BucketLifeCycleExpiration(days=1),
    )
    client.put_bucket_lifecycle(bucket, rules=[rule])
    print("lifecycle set: expire all objects after 1 day")

    # 3) 验证
    acl = client.get_bucket_acl(bucket)
    grants = []
    for g in acl.grants:
        canned = getattr(g.grantee, "canned", None)
        grants.append(f"{getattr(canned, 'value', canned)}/{getattr(g.permission, 'value', g.permission)}")
    print(f"verify acl grants: {grants or '(empty)'}")
    lc = client.get_bucket_lifecycle(bucket)
    for r in lc.rules:
        exp_days = r.expiration.days if r.expiration else None
        print(f"verify lifecycle rule: id={r.id} prefix='{r.prefix}' status={r.status.value} expiration_days={exp_days}")
    loc = client.get_bucket_location(bucket)
    print(f"verify location: region={loc.region}")

    # 4) 桶名写回 .env（保持文件权限不变）
    with open(ENV_PATH, "r", encoding="utf-8") as f:
        content = f.read()
    new_content, n = re.subn(
        r"^\s*VS_TOS_BUCKET\s*=.*$",
        f"VS_TOS_BUCKET={bucket}",
        content,
        flags=re.MULTILINE,
    )
    if n != 1:
        print(f"WARN: VS_TOS_BUCKET line replace count={n}, .env not modified")
        sys.exit(2)
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write(new_content)
    print("updated .env VS_TOS_BUCKET")
    print("OK")

if __name__ == "__main__":
    main()
