"""Run checked delivery through the local transactional outbox."""

import hashlib
import json
import os

from slmcp.actions import ALERT_DELIVERY, DELIVERY, execute_checked_action

EXTERNAL_CREDENTIALS = {
    "email": ("SLMCP_EMAIL_SMTP_HOST", "SLMCP_EMAIL_SMTP_USERNAME", "SLMCP_EMAIL_SMTP_PASSWORD"),
    "slack": ("SLMCP_SLACK_BOT_TOKEN",),
    "whatsapp": ("SLMCP_WHATSAPP_ACCESS_TOKEN", "SLMCP_WHATSAPP_PHONE_NUMBER_ID"),
}


class DeliveryUnavailable(ValueError):
    """The configured adapter has no active executor."""


class DeliveryConflict(ValueError):
    """An existing outbox item is bound to different content or approval."""


def delivery_adapter(name="outbox", *, env=None):
    if name == "outbox":
        return LocalOutbox()
    if name not in EXTERNAL_CREDENTIALS:
        raise DeliveryUnavailable("Unknown delivery adapter. Use outbox.")
    env = os.environ if env is None else env
    missing = [key for key in EXTERNAL_CREDENTIALS[name] if not env.get(key)]
    reason = f" Missing environment variables: {', '.join(missing)}." if missing else ""
    raise DeliveryUnavailable(f"The {name} delivery adapter is disabled.{reason} Use outbox.")


class LocalOutbox:
    def prepare(self, db):
        """Run under a write transaction, including upgrades from the original alert store."""
        db.execute("""CREATE TABLE IF NOT EXISTS outbox (
            id TEXT PRIMARY KEY, version INTEGER NOT NULL, digest TEXT NOT NULL,
            receipt TEXT NOT NULL, content TEXT
        )""")
        if "content" not in {column[1] for column in db.execute("PRAGMA table_info(outbox)")}:
            db.execute("ALTER TABLE outbox ADD COLUMN content TEXT")

    @staticmethod
    def receipt(db, item, version):
        row = db.execute("SELECT receipt FROM outbox WHERE id=? AND version=?", (item, version)).fetchone()
        return json.loads(row[0]) if row else None

    def dispatch(self, db, item, action, *, content, clock, checks_passed, approved, current, record,
                 artifacts=None):
        """Check the proposed action before storing a message in the caller's transaction."""
        def enqueue(_):
            if action["kind"] not in (ALERT_DELIVERY, DELIVERY):
                raise DeliveryUnavailable("Only checked delivery can enter the outbox.")
            version, digest = action["version"], action["digest"]
            existing = db.execute(
                "SELECT version,digest,receipt,content FROM outbox WHERE id=?", (item,)
            ).fetchone()
            if existing:
                saved_version, saved_digest, saved_receipt, saved_content = existing
                if saved_version != version or saved_digest != digest or saved_content not in (None, content):
                    raise DeliveryConflict("This outbox item already has a different approved message.")
                return json.loads(saved_receipt)

            receipt = {
                "mode": "simulation",
                "target": action["target"],
                "version": version,
                "digest": digest,
                "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "at": clock().isoformat(),
            }
            if artifacts is not None:
                receipt["artifacts"] = artifacts
            db.execute("INSERT INTO outbox (id,version,digest,receipt,content) VALUES (?,?,?,?,?)",
                       (item, version, digest, json.dumps(receipt), content))
            return receipt

        return execute_checked_action(action, checks_passed=checks_passed, approved=approved, current=current,
                                      record=record, simulate=enqueue)
