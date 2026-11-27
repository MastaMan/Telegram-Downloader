"""Recovery of Telegram connections that Telethon stopped retrying on its own.

Telethon reconnects a dropped connection only a few times (``connection_retries``).
After a longer outage, such as Wi-Fi loss, sleep or a router restart, the main
connection stays closed and every request fails at once with ``ConnectionError``.

Files stored in another Telegram data centre are downloaded through borrowed
senders. When one of them gives up reconnecting, Telethon keeps handing out the
closed sender until no download has used it for a minute, which never happens
while parallel downloads keep the pool busy. Every file from that data centre
then fails immediately.
"""


def reset_closed_file_connections(client):
    """Let closed borrowed senders reconnect on their next use; return how many were closed.

    Telethon reconnects a borrowed sender whose export state is marked
    disconnected (``_ExportState.need_connect``), reusing its imported
    authorization. Only that flag is changed; borrow counts stay intact.
    Other client types and Telethon versions without these internals are left alone.
    """
    borrowed = getattr(client, '_borrowed_senders', None)
    if not isinstance(borrowed, dict):
        return 0
    closed = 0
    for entry in list(borrowed.values()):
        try:
            state, sender = entry
        except (TypeError, ValueError):
            continue
        connected = getattr(sender, 'is_connected', None)
        if getattr(state, '_connected', False) and callable(connected) and not connected():
            state._connected = False
            closed += 1
    return closed
