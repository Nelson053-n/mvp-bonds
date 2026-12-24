"""Mail mixin: письма ящика поддержки (входящие по IMAP и отправленные из админки)."""

_MAX_INBOX_ROWS = 2000
_MAX_ARCHIVE_ROWS = 2000

_COLS = ("id, direction, msg_id, from_addr, to_addr, cc, subject, body, in_reply_to, date, is_read, "
         "answered, mailbox")
_LIST_COLS = ("id, direction, from_addr, to_addr, subject, substr(body, 1, 160), date, is_read, answered, "
              "mailbox")
_LIST_KEYS = ("id", "direction", "from_addr", "to_addr", "subject", "snippet", "date", "is_read",
              "answered", "mailbox")


class MailMixin:
    def mail_capacity(self, include: str | None = None) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute("""SELECT mailbox, COUNT(*)-SUM(archived), SUM(archived)
                                   FROM mail_messages WHERE direction='in' GROUP BY mailbox""").fetchall()
        if include and not any(row[0] == include for row in rows):
            rows.append((include, 0, 0))
        return [dict(mailbox=box, inbox=active, archive=archive,
                     inbox_limit=_MAX_INBOX_ROWS, archive_limit=_MAX_ARCHIVE_ROWS,
                     full=active >= _MAX_INBOX_ROWS and archive >= _MAX_ARCHIVE_ROWS)
                for box, active, archive in rows]

    def add_mail(self, direction: str, msg_id: str | None, from_addr: str, to_addr: str,
                 subject: str, body: str, date: str, cc: str = "",
                 in_reply_to: str | None = None, is_read: bool = False,
                 mailbox: str = "support") -> int | None:
        """Новое письмо; None — такое (direction, msg_id) уже есть.

        mailbox — ящик, на который письмо пришло (support / alert).
        """
        with self._connect() as conn:
            if direction == "in":
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM mail_messages WHERE direction='in' AND msg_id=?",
                                (msg_id,)).fetchone():
                    return None
                total, archived = conn.execute(
                    "SELECT COUNT(*),COALESCE(SUM(archived),0) FROM mail_messages WHERE direction='in' AND mailbox=?",
                    (mailbox,)).fetchone()
                move = total - archived + 1 - _MAX_INBOX_ROWS
                if move > 0:
                    if archived + move > _MAX_ARCHIVE_ROWS:
                        raise OverflowError("Локальная копия ящика заполнена. Письма остаются на сервере.")
                    # Prefer read messages, then the earliest imported. Preserve IDs and reply links.
                    conn.execute("""UPDATE mail_messages SET archived=1 WHERE id IN (
                        SELECT id FROM mail_messages WHERE direction='in' AND mailbox=? AND archived=0
                        ORDER BY is_read DESC, id LIMIT ?)""", (mailbox, move))
                if len(body or "") > 20000:
                    raise ValueError("Invalid mail body length")
                if any(len(field or "") > 4096 for field in (msg_id, from_addr, to_addr, subject, cc, in_reply_to, date)):
                    raise ValueError("Invalid mail header length")
            cur = conn.execute(
                "INSERT OR IGNORE INTO mail_messages "
                "(direction, msg_id, from_addr, to_addr, cc, subject, body, in_reply_to, date, is_read, "
                "mailbox) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (direction, msg_id, from_addr, to_addr, cc, subject, body, in_reply_to, date,
                 int(is_read), mailbox),
            )
            conn.commit()
            return cur.lastrowid if cur.rowcount else None

    def list_mail(self, direction: str, limit: int = 50, offset: int = 0,
                  mailbox: str | None = None, archived: bool = False) -> list[dict]:
        sql = f"SELECT {_LIST_COLS} FROM mail_messages WHERE direction = ? AND archived = ?"
        args: list = [direction, int(archived)]
        if mailbox:
            sql += " AND mailbox = ?"
            args.append(mailbox)
        sql += " ORDER BY date DESC, id DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(zip(_LIST_KEYS, r)) for r in rows]

    def get_mail(self, mail_id: int) -> dict | None:
        with self._connect() as conn:
            r = conn.execute(f"SELECT {_COLS} FROM mail_messages WHERE id = ?", (mail_id,)).fetchone()
        return dict(zip(_COLS.replace(" ", "").split(","), r)) if r else None

    def set_mail_read(self, mail_id: int, read: bool) -> bool:
        with self._connect() as conn:
            cur = conn.execute("UPDATE mail_messages SET is_read = ? WHERE id = ?", (int(read), mail_id))
            conn.commit()
            return cur.rowcount > 0

    def count_unread_mail(self, mailbox: str | None = None) -> int:
        sql = "SELECT COUNT(*) FROM mail_messages WHERE direction = 'in' AND is_read = 0"
        args: list = []
        if mailbox:
            sql += " AND mailbox = ?"
            args.append(mailbox)
        with self._connect() as conn:
            return conn.execute(sql, args).fetchone()[0]

    def set_mail_answered(self, mail_id: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE mail_messages SET answered = 1 WHERE id = ?", (mail_id,))
            conn.commit()

    def delete_mail(self, mail_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM mail_messages WHERE id = ?", (mail_id,))
            conn.commit()
            return cur.rowcount > 0
