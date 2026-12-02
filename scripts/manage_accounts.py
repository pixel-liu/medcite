"""Create a staff/user account or revoke an account from the server console."""

import argparse
from getpass import getpass

from app.accounts import ROLES, get_account_store


def main():
    parser = argparse.ArgumentParser(description="管理 MedCite 账号")
    sub = parser.add_subparsers(dest="action", required=True)
    create = sub.add_parser("create")
    create.add_argument("username")
    create.add_argument("--name", required=True)
    create.add_argument("--role", action="append", choices=sorted(ROLES))
    disable = sub.add_parser("disable")
    disable.add_argument("username")
    args = parser.parse_args()
    store = get_account_store()
    if args.action == "disable":
        try:
            if not store.disable(args.username):
                parser.error("账号不存在")
        except ValueError as exc:
            parser.error(str(exc))
        print("账号已停用，现有登录已撤销。")
        return
    password = getpass("密码（10–128 位，不回显）: ")
    if getpass("再次输入密码: ") != password:
        parser.error("两次密码不一致")
    try:
        account = store.create(args.username, password, args.name, args.role or ["user"])
    except ValueError as exc:
        parser.error(str(exc))
    print(f"已创建账号 {account['username']}，角色：{', '.join(account['roles'])}。")


if __name__ == "__main__":
    main()
