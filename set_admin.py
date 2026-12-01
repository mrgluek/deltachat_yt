#!/usr/bin/env python3
import sys
import argparse
import database

def main():
    parser = argparse.ArgumentParser(description="Secure Admin Management for Delta Chat YT Bot")
    parser.add_argument("--email", help="Set the administrator's email address")
    parser.add_argument("--fingerprint", help="Set the administrator's cryptographic fingerprint")
    parser.add_argument("--reset", action="store_true", help="Completely clear admin credentials")

    args = parser.parse_args()

    if not any([args.email, args.fingerprint, args.reset]):
        parser.print_help()
        return

    # Initialize database
    database.init_db()

    if args.reset:
        database.set_config("admin_dc_email", "")
        if hasattr(database, 'set_admin_fingerprint'):
            database.set_admin_fingerprint("")
        else:
            database.set_config("admin_dc_fingerprint", "")
        print("✅ Admin credentials have been completely cleared.")
        return

    if args.email:
        # The admin is recognised by key fingerprint only; an address alone would make nobody admin.
        has_fp = bool(args.fingerprint and args.fingerprint.strip()) or bool(database.get_admin_fingerprint())
        if not has_fp:
            print("❌ --email needs a fingerprint: the bot recognises the admin by key, not by address.\n"
                  "   Use --fingerprint <40 hex characters> (or send /initadmin to the bot in a private chat).")
            sys.exit(2)
        database.set_config("admin_dc_email", args.email)
        print(f"✅ Admin email set to: {args.email}")

    if args.fingerprint:
        fp = args.fingerprint.strip().upper()
        if hasattr(database, 'set_admin_fingerprint'):
            database.set_admin_fingerprint(fp)
        else:
            database.set_config("admin_dc_fingerprint", fp)
        print(f"✅ Admin fingerprint set to: {fp}")

if __name__ == "__main__":
    main()
