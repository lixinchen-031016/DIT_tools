#!/usr/bin/env python3
"""DIT工作站 专业版激活码离线签发工具（仅卖家侧使用，禁止随安装包分发）

依赖：cryptography（pip install cryptography）。
本工具不参与应用运行时，因此不写入 requirements.txt。

密钥管理：
- 私钥只存在于本机或离线介质，默认 ~/.dit-license/license_private.key；
- 公钥 hex 需要内置到应用侧校验模块（App/licensing.py 的 _PUBLIC_KEY_HEX）；
- 私钥一旦泄漏，历史激活码可被伪造，只能换密钥并发布新版本。

激活码格式：DIT1.<base64url(payload)>.<base64url(signature)>
payload: {"v":1,"tier":"pro","serial":"...","machine":"...","iat":"...","exp":"..."}

常用流程：
  python build/make_license.py init                    首次生成密钥对
  python build/make_license.py pubkey                  打印要内置的公钥
  python build/make_license.py issue AB12-CD34-EF56-7890-1234 --serial DIT-0001
  python build/make_license.py issue --any-machine --serial DIT-TEAM-01 --days 365
  python build/make_license.py verify DIT1.xxx.yyy     发送前自检
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
except ImportError:
    sys.exit("缺少依赖：pip install cryptography")

CODE_PREFIX = "DIT1"
DEFAULT_KEY_DIR = Path.home() / ".dit-license"
PRIVATE_KEY_NAME = "license_private.key"
ISSUE_LOG_NAME = "issued.jsonl"


# ===== 编解码 =====


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def normalize_machine(machine: str) -> str:
    """把机器码规范成 AB12-CD34-EF56-7890-1234 形式；"*" 表示不绑定机器。"""
    value = machine.strip().upper()
    if value == "*":
        return "*"
    stripped = value.replace("-", "").replace(" ", "")
    if len(stripped) != 20 or any(c not in "0123456789ABCDEF" for c in stripped):
        raise SystemExit(
            f"机器码格式不正确（应为 20 位十六进制，可带连字符）：{machine}"
        )
    return "-".join(stripped[i : i + 4] for i in range(0, 20, 4))


# ===== 密钥 =====


def _fail(message: str) -> int:
    print(f"错误：{message}", file=sys.stderr)
    return 1


def _load_private(args) -> Ed25519PrivateKey:
    path = args.key_dir / PRIVATE_KEY_NAME
    if not path.exists():
        raise SystemExit(f"私钥不存在：{path}\n先执行 init 生成密钥对")
    return Ed25519PrivateKey.from_private_bytes(path.read_bytes())


def _print_pubkey(public_key: Ed25519PublicKey) -> None:
    raw = public_key.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    print("内置到应用侧的公钥（_PUBLIC_KEY_HEX）：")
    print(raw.hex())


# ===== 子命令 =====


def cmd_init(args) -> int:
    key_path = args.key_dir / PRIVATE_KEY_NAME
    if key_path.exists() and not args.force:
        return _fail(
            f"私钥已存在：{key_path}\n"
            "如确认要更换密钥，加 --force（已签发的激活码将全部失效）"
        )
    key_path.parent.mkdir(parents=True, exist_ok=True)
    private_key = Ed25519PrivateKey.generate()
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    os.chmod(key_path, 0o600)
    _print_pubkey(private_key.public_key())
    print(f"\n私钥已写入：{key_path}（权限 600）")
    print("请离线备份，切勿提交到仓库或放进安装包。")
    return 0


def cmd_pubkey(args) -> int:
    _print_pubkey(_load_private(args).public_key())
    return 0


def _already_issued(args, serial: str) -> bool:
    """检查序号是否已签发过，避免重复发码导致撤销时定位不到。"""
    log_path = args.key_dir / ISSUE_LOG_NAME
    if not log_path.exists():
        return False
    for line in log_path.read_text(encoding="utf-8").splitlines():
        try:
            if json.loads(line).get("serial") == serial:
                return True
        except ValueError:
            continue
    return False


def _append_issue_log(args, payload: dict) -> None:
    """追加签发记录，仅保留撤销所需字段（不记录激活码本身）。"""
    log_path = args.key_dir / ISSUE_LOG_NAME
    record = {
        "iat": payload["iat"],
        "serial": payload["serial"],
        "machine": payload["machine"],
        "exp": payload["exp"],
        "tier": payload["tier"],
    }
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def cmd_issue(args) -> int:
    if args.days < 0:
        return _fail("--days 不能为负数")
    if not args.serial.strip():
        return _fail("--serial 不能为空")

    key = _load_private(args)
    machine = "*" if args.any_machine else normalize_machine(args.machine)
    today = date.today()
    payload = {
        "v": 1,
        "tier": args.tier,
        "serial": args.serial.strip(),
        "machine": machine,
        "iat": today.isoformat(),
        "exp": (today + timedelta(days=args.days)).isoformat() if args.days else None,
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    code = f"{CODE_PREFIX}.{b64e(raw)}.{b64e(key.sign(raw))}"

    if _already_issued(args, payload["serial"]):
        print(
            f"警告：序号 {payload['serial']} 已签发过，请确认不是重复发码。",
            file=sys.stderr,
        )
    _append_issue_log(args, payload)

    print(
        f"序号: {payload['serial']}    机器码: {machine}    到期: {payload['exp'] or '永久'}"
    )
    print("\n激活码（整行复制给客户，注意不要换行）：")
    print(code)
    return 0


def cmd_verify(args) -> int:
    key = _load_private(args)
    parts = "".join(args.code.split()).split(".")
    if len(parts) != 3 or parts[0] != CODE_PREFIX:
        return _fail("激活码格式错误（应形如 DIT1.payload.signature）")

    payload_raw, signature = b64d(parts[1]), b64d(parts[2])
    try:
        key.public_key().verify(signature, payload_raw)
        payload = json.loads(payload_raw)
    except Exception as exc:
        return _fail(f"验签失败：签名不匹配或激活码损坏（{type(exc).__name__}）")

    print("验签通过。payload：")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))

    expired_on = payload.get("exp")
    if expired_on and date.fromisoformat(expired_on) < date.today():
        print(f"警告：该激活码已于 {expired_on} 过期。", file=sys.stderr)
    if payload.get("machine") == "*":
        print("提示：该激活码不绑定机器（浮动授权），可多机使用。", file=sys.stderr)
    return 0


# ===== 入口 =====


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="DIT工作站 专业版激活码离线签发工具（仅卖家侧使用）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--key-dir",
        type=Path,
        default=DEFAULT_KEY_DIR,
        help=f"密钥与签发记录所在目录（默认 {DEFAULT_KEY_DIR}）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="生成密钥对（首次使用）")
    p_init.add_argument(
        "--force", action="store_true", help="覆盖已有私钥（已签发激活码将全部失效）"
    )
    p_init.set_defaults(func=cmd_init)

    p_pub = sub.add_parser("pubkey", help="打印需要内置到程序的公钥")
    p_pub.set_defaults(func=cmd_pubkey)

    p_issue = sub.add_parser("issue", help="为指定机器码签发激活码")
    p_issue.add_argument(
        "machine", nargs="?", default="*", help="客户提供的机器码；* 表示不绑定"
    )
    p_issue.add_argument(
        "--any-machine", action="store_true", help="不绑定机器（浮动授权）"
    )
    p_issue.add_argument("--serial", required=True, help="授权序号，用于记录与撤销")
    p_issue.add_argument("--days", type=int, default=0, help="有效天数；0 表示永久")
    p_issue.add_argument("--tier", choices=("pro", "free"), default="pro")
    p_issue.set_defaults(func=cmd_issue)

    p_verify = sub.add_parser("verify", help="本地自检激活码")
    p_verify.add_argument("code", help="完整激活码")
    p_verify.set_defaults(func=cmd_verify)

    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
