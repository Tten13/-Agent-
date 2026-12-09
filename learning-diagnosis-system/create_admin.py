"""Create the first administrator in an initialized database."""
from getpass import getpass
from werkzeug.security import generate_password_hash
from db import get_db_connection


def main():
    account = input("Admin account: ").strip()
    if not 3 <= len(account) <= 30 or any(c.isspace() for c in account):
        raise SystemExit("Use 3 to 30 characters with no whitespace.")
    password = getpass("Admin password: ")
    if not 12 <= len(password) <= 50 or password != getpass("Confirm password: "):
        raise SystemExit("Use 12 to 50 characters and enter the same password twice.")
    with get_db_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM admin LIMIT 1")
            if cursor.fetchone():
                raise SystemExit("An administrator already exists.")
            cursor.execute(
                "INSERT INTO admin (id, name, account, password) VALUES (%s, %s, %s, %s)",
                (1, "Administrator", account, generate_password_hash(password)),
            )
        conn.commit()
    print("Administrator created.")


if __name__ == "__main__":
    main()
