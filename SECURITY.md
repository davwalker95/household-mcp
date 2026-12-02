# Security policy

This is a personal project, but it handles access to a real grocery account, so security reports are welcome.

## Reporting a vulnerability
Please **do not open a public issue**. Use GitHub's private reporting instead: the **Security** tab of this repository,
then **Report a vulnerability**. Include what you found, how to reproduce it, and the impact you expect.

## Scope
In scope: the code in this repository, for example the OAuth endpoint auth (`auth_provider.py`), token storage, the cart
safety rails, or anything that could let someone other than the owner use a deployed server.

Out of scope: King Soopers / Kroger, ESPN, Garmin, Fly.io or Anthropic services themselves; please report those to the
vendor. Deployed instances belong to whoever runs them; please don't test against servers you don't own.

## If you find a leaked credential
If you spot anything in this repository or its history that looks like a real secret, report it privately as above so
it can be rotated.
