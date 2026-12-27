"""Comcast/Xfinity mailbox audit (local script only, never on the server).

Reads message HEADERS from every folder over IMAP in read-only mode (nothing is moved, flagged, marked read or
deleted), caches them under DATA_DIR/mail_audit, and produces:
  1. flags: signs of fraud, phishing or account takeover (payments on an account that shouldn't have any,
     password/sign-in alerts, spoofed senders, odd mail in Sent or alerts sitting in Trash);
  2. accounts: the companies that send real (authenticated) mail to this address, ranked by how important it is
     to change your email there before closing the Comcast account, plus the people you correspond with.

Run it with scripts/comcast_mail_audit.py.
"""
