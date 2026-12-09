"""common/privacy_audit.py

Privacy access audit log helpers.

This is a lightweight, explicit logging utility to avoid risky global
middleware changes. Call `audit_access(...)` when an endpoint reads and/or
decrypts sensitive fields.

Table: privacy_audit_log
  - actor_role / actor_ref_id
  - ip / endpoint / action
  - object_type / object_id / fields
  - decision (ALLOW/DENY)
  - created_at
"""

from __future__ import annotations

from flask import request, session


def ensure_privacy_audit_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS privacy_audit_log(
          id INT AUTO_INCREMENT PRIMARY KEY,
          actor_role VARCHAR(20) NOT NULL DEFAULT '',
          actor_ref_id INT NULL DEFAULT NULL,
          ip VARCHAR(64) NOT NULL DEFAULT '',
          endpoint VARCHAR(200) NOT NULL DEFAULT '',
          action VARCHAR(50) NOT NULL DEFAULT '',
          object_type VARCHAR(50) NOT NULL DEFAULT '',
          object_id INT NULL DEFAULT NULL,
          fields VARCHAR(200) NOT NULL DEFAULT '',
          decision VARCHAR(10) NOT NULL DEFAULT 'ALLOW',
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          INDEX idx_actor(actor_role, actor_ref_id),
          INDEX idx_obj(object_type, object_id),
          INDEX idx_time(created_at)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """
    )


def audit_access(
    cur,
    action: str,
    object_type: str,
    object_id: int | None,
    fields: list[str] | None = None,
    decision: str = "ALLOW",
) -> None:
    """Write an access audit log row.

    action examples: VIEW / DECRYPT / EXPORT
    decision: ALLOW / DENY
    """
    try:
        ensure_privacy_audit_table(cur)

        u = session.get("user") or {}
        role = str(u.get("role") or "")
        ref_id = u.get("ref_id")
        try:
            ref_id_int = int(ref_id) if ref_id is not None else None
        except Exception:
            ref_id_int = None

        ip = request.headers.get("X-Forwarded-For") or request.remote_addr or ""
        endpoint = (request.path or "")[:200]
        fields_s = ",".join(fields or [])[:200]

        cur.execute(
            """
            INSERT INTO privacy_audit_log(
              actor_role, actor_ref_id, ip, endpoint, action,
              object_type, object_id, fields, decision
            ) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                role,
                ref_id_int,
                ip,
                endpoint,
                (action or "")[:50],
                (object_type or "")[:50],
                int(object_id) if object_id is not None else None,
                fields_s,
                (decision or "ALLOW")[:10],
            ),
        )
    except Exception:
        # Never break business endpoints due to audit logging.
        return
