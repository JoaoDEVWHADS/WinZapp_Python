"""Expired stories must leave the local cache when the status list loads.

Regression: pruning ran only once at startup (with 26h of slack), so a
WinZapp left open or in the tray for days kept expired statuses in the
local database and in the status list indefinitely.
"""

import time

from main_window.chats_store import ChatsStoreMixin
from status_tab import status_loading
from status_tab.status_loading import StatusLoadingMixin


NOW = 1_800_000_000
DAY = 24 * 3600


def _status(msg_id, ts, participant="a@s.whatsapp.net", from_me=False):
    item = {
        "key": {"id": msg_id, "fromMe": from_me, "participant": participant,
                "remoteJid": "status@broadcast"},
        "messageType": "conversation",
        "message": {"conversation": "oi"},
    }
    if ts is not None:
        item["messageTimestamp"] = ts
    return item


class _I18n:
    def t(self, key, **kw):
        return key


class _PanelStub:
    _load_statuses = StatusLoadingMixin._load_statuses
    _parse_statuses = StatusLoadingMixin._parse_statuses
    _merge_status_lists = staticmethod(StatusLoadingMixin._merge_status_lists)
    _merge_status_contacts = staticmethod(
        StatusLoadingMixin._merge_status_contacts)

    def __init__(self, mw):
        self.main_window = mw
        self.populated = None

    def _set_list_loading(self):
        pass

    def _fetch_statuses_from_api(self, *, drop_expired=False):
        self.fetch_drop_expired = drop_expired
        return [], []

    def _reconcile_my_status_cache(self, *a, **kw):
        pass

    def _resolve_name(self, jid):
        return ""

    def _populate_list(self, my_statuses, contacts):
        self.populated = (my_statuses, contacts)


class _MWStub:
    def __init__(self):
        self.i18n = _I18n()
        self.settings = {"status_panel": {"viewed_status_ids": []}}
        self._status_updates = {
            "a@s.whatsapp.net": [
                _status("old", NOW - DAY - 60),
                _status("fresh", NOW - 60),
            ]
        }
        self.prune_calls = []

    def _is_self_jid(self, jid):
        return False

    def _prune_expired_status_updates(self, *, refresh_panel=True):
        self.prune_calls.append(refresh_panel)
        # Mirror the real prune's memory effect for the load under test.
        self._status_updates = {
            "a@s.whatsapp.net": [_status("fresh", NOW - 60)]
        }


def test_loading_the_status_list_prunes_expired_local_statuses(monkeypatch):
    monkeypatch.setattr(status_loading.wx, "CallAfter",
                        lambda fn, *a, **kw: fn(*a, **kw))
    mw = _MWStub()
    panel = _PanelStub(mw)

    panel._load_statuses()

    # Pruned once, without scheduling another load (no recursion), and the
    # expired story is gone from what the list shows.
    assert mw.prune_calls == [False]
    assert panel.fetch_drop_expired is True
    my_statuses, contacts = panel.populated
    assert my_statuses == []
    assert [s["key"]["id"] for s in contacts[0]["statuses"]] == ["fresh"]


def test_parse_drops_expired_only_when_asked_and_keeps_missing_timestamp():
    panel = _PanelStub(_MWStub())
    items = [
        _status("old", NOW - DAY - 1),
        _status("edge", NOW - DAY),
        _status("fresh", NOW - 60),
        _status("no-ts", None),
        _status("old-ms", (NOW - DAY - 1) * 1000),
    ]

    _, contacts = panel._parse_statuses(
        items, _I18n(), drop_expired=True, now=NOW)
    assert [s["key"]["id"] for s in contacts[0]["statuses"]] == [
        "edge", "fresh", "no-ts"]

    # Default parse (reconciliation, quoted-status lookup) keeps everything.
    _, contacts = panel._parse_statuses(items, _I18n())
    assert len(contacts[0]["statuses"]) == len(items)


class _PruneStub:
    _STATUS_UPDATE_MAX_AGE_SECONDS = (
        ChatsStoreMixin._STATUS_UPDATE_MAX_AGE_SECONDS)
    _prune_expired_status_updates = (
        ChatsStoreMixin._prune_expired_status_updates)

    def __init__(self):
        now = int(time.time())
        self._status_updates = {
            "a@s.whatsapp.net": [
                _status("old", now - DAY - 60),
                _status("fresh", now - 60),
            ]
        }
        self.cutoffs = []

        class _DB:
            def delete_expired_status_updates(db_self, cutoff):
                self.cutoffs.append(cutoff)
                return 1

        self.db = _DB()


def test_prune_uses_24h_cutoff_for_db_and_memory():
    stub = _PruneStub()
    before = int(time.time())

    stub._prune_expired_status_updates(refresh_panel=False)

    assert stub._STATUS_UPDATE_MAX_AGE_SECONDS == DAY
    assert before - DAY <= stub.cutoffs[0] <= int(time.time()) - DAY
    assert [s["key"]["id"]
            for s in stub._status_updates["a@s.whatsapp.net"]] == ["fresh"]


def test_status_without_timestamp_expires_after_being_seen_for_24h():
    stub = _PruneStub()
    stub._status_updates = {"a@s.whatsapp.net": [_status("no-ts", None)]}
    deleted = []
    stub.db.delete_status_update = deleted.append

    # First prune only records it: a valid just-arrived status stays.
    stub._prune_expired_status_updates(refresh_panel=False)
    assert [s["key"]["id"]
            for s in stub._status_updates["a@s.whatsapp.net"]] == ["no-ts"]
    assert deleted == []

    # Seen for over 24h: it leaves memory and the database.
    stub._status_no_ts_first_seen["no-ts"] -= DAY + 60
    stub._prune_expired_status_updates(refresh_panel=False)
    assert stub._status_updates == {}
    assert deleted == ["no-ts"]
