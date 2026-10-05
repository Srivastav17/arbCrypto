"""The hot EXECUTION key: an encrypted keystore file + a password file, both outside the code.

The key is never printed or logged. It can only call ArbExecutorV2.execute() / pause() - withdrawals are reserved
for the cold owner wallet by the contract itself.

Create one (prints only the address):
    python -m live.wallet new data/executor.keystore.json data/executor.password
"""
import json
import os
import secrets
import sys

from eth_account import Account


def load_executor(keystore_path, password_file):
    with open(password_file, encoding="utf-8") as f:
        password = f.read().strip()
    with open(keystore_path, encoding="utf-8") as f:
        ks = json.load(f)
    return Account.from_key(Account.decrypt(ks, password))


def create(keystore_path, password_file):
    if os.path.exists(keystore_path) or os.path.exists(password_file):
        raise SystemExit("refusing to overwrite an existing keystore or password file")
    password = secrets.token_urlsafe(32)
    acct = Account.create()
    ks = Account.encrypt(acct.key, password)
    for path, content in ((password_file, password), (keystore_path, json.dumps(ks))):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    return acct.address


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "new":
        print("executor address:", create(sys.argv[2], sys.argv[3]))
        print("Keep BOTH files off git and backups you do not control. Fund this address with BNB for gas only.")
    else:
        print(__doc__)
