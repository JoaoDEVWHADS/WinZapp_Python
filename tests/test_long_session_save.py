"""The periodic poll must not rewrite every chat/contact row each round.

Regression: the 60s poll marked all chats dirty and _do_save upserted each
one with its own commit, re-encrypting every lastMessage; the 5-minute
cycle rewrote all contacts. A WinZapp left open for hours kept the database
(and the antivirus scanning its WAL) busy the whole session.
"""

from main_window.chats_store import ChatsStoreMixin


class _DB:
    def __init__(self):
        self.chat_batches = []
        self.contact_batches = []

    def upsert_chats_batch(self, chats):
        self.chat_batches.append(dict(chats))

    def upsert_contacts_batch(self, contacts):
        self.contact_batches.append(dict(contacts))


class _Stub:
    _do_save = ChatsStoreMixin._do_save
    _chat_save_fingerprint = staticmethod(
        ChatsStoreMixin._chat_save_fingerprint)
    _contact_save_fingerprint = staticmethod(
        ChatsStoreMixin._contact_save_fingerprint)
    _persisted_fingerprint = staticmethod(
        ChatsStoreMixin._persisted_fingerprint)

    def __init__(self):
        self.db = _DB()
        self.chats = {
            "a@s.whatsapp.net": {
                "remoteJid": "a@s.whatsapp.net", "unreadCount": 1,
                "name": "A", "t": 100,
                "lastMessage": {"id": "M1", "timestamp": 100},
            },
            "b@s.whatsapp.net": {
                "remoteJid": "b@s.whatsapp.net", "unreadCount": 0,
                "name": "B", "t": 90,
            },
        }
        self.contacts = {
            "a@s.whatsapp.net": {
                "remoteJid": "a@s.whatsapp.net", "name": "A",
            },
        }


def _mark_all_dirty(stub):
    stub._dirty_jids_for_save = set(stub.chats)
    stub._contacts_dirty_for_save = True


def test_unchanged_rows_are_not_rewritten_on_the_next_poll():
    stub = _Stub()
    _mark_all_dirty(stub)
    stub._do_save()
    assert [sorted(b) for b in stub.db.chat_batches] == [
        ["a@s.whatsapp.net", "b@s.whatsapp.net"]]
    assert len(stub.db.contact_batches) == 1

    # Next poll round, nothing changed: no writes at all.
    _mark_all_dirty(stub)
    stub._do_save()
    assert len(stub.db.chat_batches) == 1
    assert len(stub.db.contact_batches) == 1


def test_only_the_changed_chat_is_written():
    stub = _Stub()
    _mark_all_dirty(stub)
    stub._do_save()

    stub.chats["a@s.whatsapp.net"]["unreadCount"] = 2
    _mark_all_dirty(stub)
    stub._do_save()
    assert [sorted(b) for b in stub.db.chat_batches[1:]] == [
        ["a@s.whatsapp.net"]]


def test_failed_batch_is_retried_next_round():
    stub = _Stub()

    def boom(chats):
        raise RuntimeError("db busy")

    stub.db.upsert_chats_batch = boom
    _mark_all_dirty(stub)
    stub._do_save()

    stub.db.upsert_chats_batch = _DB.upsert_chats_batch.__get__(stub.db)
    _mark_all_dirty(stub)
    stub._do_save()
    assert len(stub.db.chat_batches) == 1
