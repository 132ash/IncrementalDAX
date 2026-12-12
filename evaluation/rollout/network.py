"""Apply AgentENV's own outbound policy before bootstrap or replayed commands."""
import http.client
import json
from urllib.parse import urlsplit


def offline(session, sid):
    address = urlsplit(session.url)
    if address.hostname != "127.0.0.1" or address.scheme != "http" or not address.port:
        raise ValueError("sandbox network policy requires the owned loopback service")
    connection = http.client.HTTPConnection(address.hostname, address.port, timeout=10)
    headers = {"X-API-Key": session.env["AENV_API_KEY"], "Content-Type": "application/json"}
    path = "/sandboxes/" + sid
    try:
        connection.request("PUT", path + "/network", b'{"allow_internet_access":false}', headers)
        response = connection.getresponse()
        response.read()
        if response.status != 204:
            raise RuntimeError(f"AgentENV rejected offline policy ({response.status})")
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        detail = json.loads(response.read())
        if response.status != 200 or detail.get("allowInternetAccess") is not False:
            raise RuntimeError("AgentENV did not confirm offline policy")
    finally:
        connection.close()
