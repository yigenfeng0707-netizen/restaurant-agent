#!/usr/bin/env python3
"""把支付宝小程序开放平台拿到的 APPID / 密钥写入本地 backend/.env。

前置：在支付宝开放平台「开发设置 → 接口加签方式」完成上传应用公钥，并把
「支付宝公钥」保存到 .alipay-keys/alipay_public_b64.txt；应用私钥放在
.alipay-keys/app_private_pkcs8.txt（均已被 .gitignore 忽略）。

用法（在 restaurant-agent 目录执行）：
    python scripts/apply_alipay_env.py [--notify-url https://你的域名/api/v1/pay/alipay/notify]
"""

from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KEY_DIR = ROOT / ".alipay-keys"
ENV_PATH = ROOT / "backend" / ".env"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--notify-url",
        default="https://gsym236998-restaurant-agent.ms.show/api/v1/pay/alipay/notify",
    )
    parser.add_argument("--pay-mode", default="mini", choices=["mini", "precreate", "page"])
    args = parser.parse_args()

    appid = (KEY_DIR / "appid.txt").read_text(encoding="utf-8").strip()
    priv_pem = (KEY_DIR / "app_private_pkcs8.txt").read_text(encoding="utf-8").strip()
    alipay_pub_b64 = (KEY_DIR / "alipay_public_b64.txt").read_text(encoding="utf-8").strip()

    priv_escaped = priv_pem.replace("\n", "\\n")
    pub_pem_escaped = (
        "-----BEGIN PUBLIC KEY-----\\n"
        + "\\n".join(alipay_pub_b64[i : i + 64] for i in range(0, len(alipay_pub_b64), 64))
        + "\\n-----END PUBLIC KEY-----\\n"
    )

    updates = {
        "RA_ALIPAY_APP_ID": appid,
        "RA_ALIPAY_PRIVATE_KEY": f'"{priv_escaped}"',
        "RA_ALIPAY_PUBLIC_KEY": f'"{pub_pem_escaped}"',
        "RA_ALIPAY_PAY_MODE": args.pay_mode,
        "RA_ALIPAY_NOTIFY_URL": args.notify_url,
    }

    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    done: set[str] = set()
    out: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if key in updates:
            out.append(f"{key}={updates[key]}")
            done.add(key)
        else:
            out.append(line)
    for key, value in updates.items():
        if key not in done:
            out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"已写入 {ENV_PATH}（键：{', '.join(sorted(updates))}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
