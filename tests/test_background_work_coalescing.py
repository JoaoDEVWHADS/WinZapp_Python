"""Slow background passes must coalesce, not stack parallel threads.

Regression: a _do_save or chat-list compute slower than its debounce let
every following event spawn another copy in parallel, all disputing the
same locks — the slower a long-open WinZapp got, the deeper the pile.
"""

import threading

from main_window.chat_list import ChatListMixin
from main_window.chats_store import ChatsStoreMixin


class _SaveStub:
    _do_save = ChatsStoreMixin._do_save

    def __init__(self):
        self.passes = 0
        self.max_concurrent = 0
        self._concurrent = 0
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()

    def _do_save_once(self):
        with self._lock:
            self._concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self._concurrent)
            self.passes += 1
        self.entered.set()
        self.release.wait(timeout=5)
        with self._lock:
            self._concurrent -= 1


def test_overlapping_saves_coalesce_into_one_rerun():
    stub = _SaveStub()
    first = threading.Thread(target=stub._do_save)
    first.start()
    assert stub.entered.wait(timeout=5)
    # Two more calls while the first pass runs: no parallel pass, and the
    # two requests collapse into a single rerun.
    stub._do_save()
    stub._do_save()
    stub.release.set()
    first.join(timeout=5)
    assert stub.max_concurrent == 1
    assert stub.passes == 2


class _ChatListStub:
    _do_scheduled_set_chats = ChatListMixin._do_scheduled_set_chats

    def __init__(self):
        self._chat_list_generation = 0
        self.computes = 0
        self.max_concurrent = 0
        self._concurrent = 0
        self._lock = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.applied = []

    def _compute_chat_lists(self):
        with self._lock:
            self._concurrent += 1
            self.max_concurrent = max(self.max_concurrent, self._concurrent)
            self.computes += 1
        self.entered.set()
        self.release.wait(timeout=5)
        with self._lock:
            self._concurrent -= 1
        return (["chats"],)

    def _apply_chat_lists_if_current(self, generation, *result):
        self.applied.append(generation)


def test_overlapping_chat_list_computes_coalesce(monkeypatch):
    import main_window.chat_list as chat_list

    monkeypatch.setattr(
        chat_list.wx, "CallAfter", lambda fn, *a, **kw: fn(*a, **kw))
    stub = _ChatListStub()
    stub._do_scheduled_set_chats()
    assert stub.entered.wait(timeout=5)
    stub._do_scheduled_set_chats()
    stub._do_scheduled_set_chats()
    stub.release.set()

    deadline = threading.Event()
    for _ in range(100):
        if stub.computes >= 2 and not stub._chat_list_compute_running:
            break
        deadline.wait(0.05)
    assert stub.max_concurrent == 1
    assert stub.computes == 2
