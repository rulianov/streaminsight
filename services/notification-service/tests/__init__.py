"""Safety net for every test in this package: nothing may reach a host other than loopback (the fake webhook URLs in the tests look real)."""
import urllib.request

_open = urllib.request.OpenerDirector.open


def _guarded(self, fullurl, data=None, timeout=...):
    url = fullurl.full_url if hasattr(fullurl, "full_url") else fullurl
    host = urllib.request.urlparse(url).hostname if hasattr(urllib.request, "urlparse") else __import__("urllib.parse").parse.urlparse(url).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"unit tests must not reach the network: {host}")
    return _open(self, fullurl, data) if timeout is ... else _open(self, fullurl, data, timeout)


urllib.request.OpenerDirector.open = _guarded
