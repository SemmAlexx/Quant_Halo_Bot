# Credential handling

Use only empty credential fields in distributed configuration examples. Keep real
API secrets, Telegram tokens, account identifiers and private logs outside Git.
The current tree no longer tracks `.env` and ignores `.env` variants other than
the empty `.env.example`.

Deleting a file in a later commit does not remove its earlier Git objects or
invalidate an exposed credential. Revoke and replace credentials that may have
appeared in a previous public commit; do not reuse historical configuration.

This update does not rewrite repository history. Historical exposure status and
credential revocation require separate owner reconciliation. No token was used
to query its service or send messages during this work.

The `--paper` flag is not a blanket network-isolation control: configured Telegram
notifications are separate from the choice of exchange client. The documented
analyzer demo does not use either integration.
