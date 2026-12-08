'''
    Per-printer override of PRINTER_CONNECTIONS, set from the fleet page: {"Fuji": true} offers a network printer
    to the OMS even though only USB printers are offered by default; false hides one that would be.  Printers
    without an entry follow the connection rule.
'''
import json
import os
import threading

OFFERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'printer_offers.json')
_lock = threading.Lock()


def load():
    try:
        with open(OFFERS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(offers):
    tmp = OFFERS_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(offers, f, indent=2)
    os.replace(tmp, OFFERS_FILE)


def is_offered(name, connection, connections, offers=None):
    offers = load() if offers is None else offers
    return offers[name] if name in offers else connection in connections


def set_offered(name, offered):
    ''' offered: True/False to override, None to go back to the connection rule '''
    with _lock:
        offers = load()
        if offered is None:
            offers.pop(name, None)
        else:
            offers[name] = bool(offered)
        _save(offers)


def rename(old, new):
    with _lock:
        offers = load()
        if old in offers:
            offers[new] = offers.pop(old)
            _save(offers)


def remove(name):
    with _lock:
        offers = load()
        if offers.pop(name, None) is not None:
            _save(offers)
