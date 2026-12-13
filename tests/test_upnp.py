"""The real UPnP client against a small router speaking real SOAP on this PC."""

import re

import pytest
from aiohttp import web

from mcsc_gui.core import upnp
from mcsc_gui.core.upnp import GatewayError

WAN = "urn:schemas-upnp-org:service:WANIPConnection:1"
DEVICE = f"""<?xml version="1.0"?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor>
</specVersion><device><deviceType>urn:schemas-upnp-org:device:InternetGatewayDevice:1</deviceType>
<friendlyName>Router</friendlyName><manufacturer>Test</manufacturer><modelName>R</modelName>
<UDN>uuid:test-router</UDN><serviceList><service><serviceType>{WAN}</serviceType>
<serviceId>urn:upnp-org:serviceId:WANIPConn1</serviceId><SCPDURL>/scpd.xml</SCPDURL>
<controlURL>/control</controlURL><eventSubURL>/event</eventSubURL></service></serviceList>
</device></root>"""

TYPES = {"NewExternalPort": "ui2", "NewInternalPort": "ui2", "NewLeaseDuration": "ui4",
         "NewEnabled": "boolean"}
ENTRY = ["NewInternalPort", "NewInternalClient", "NewEnabled", "NewPortMappingDescription",
         "NewLeaseDuration"]
KEY = ["NewRemoteHost", "NewExternalPort", "NewProtocol"]
ACTIONS = {
    "GetExternalIPAddress": ([], ["NewExternalIPAddress"]),
    "AddPortMapping": (KEY + ENTRY, []),
    "DeletePortMapping": (KEY, []),
    "GetSpecificPortMappingEntry": (KEY, ENTRY),
}


def scpd(actions):
    names = sorted({n for i, o in ACTIONS.values() for n in i + o})
    listed = "".join(
        f"<action><name>{name}</name><argumentList>" + "".join(
            f"<argument><name>{n}</name><direction>{d}</direction>"
            f"<relatedStateVariable>{n[3:]}</relatedStateVariable></argument>"
            for d, args in (("in", ACTIONS[name][0]), ("out", ACTIONS[name][1])) for n in args)
        + "</argumentList></action>" for name in actions)
    table = "".join(f'<stateVariable sendEvents="no"><name>{n[3:]}</name><dataType>'
                    f'{TYPES.get(n, "string")}</dataType></stateVariable>' for n in names)
    return ('<?xml version="1.0"?><scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion>'
            "<major>1</major><minor>0</minor></specVersion>"
            f"<actionList>{listed}</actionList><serviceStateTable>{table}"
            "</serviceStateTable></scpd>")


class SoapRouter:
    def __init__(self):
        self.entries = {}
        self.actions = list(ACTIONS)
        self.error = None
        self.location = ""

    async def description(self, _request):
        return web.Response(text=DEVICE, content_type="text/xml")

    async def scpd(self, _request):
        return web.Response(text=scpd(self.actions), content_type="text/xml")

    async def control(self, request):
        name = request.headers["SOAPAction"].strip('"').split("#")[1]
        args = dict(re.findall(r"<(New\w+)>([^<]*)</", await request.text()))
        code, answer = self.error, {}
        if code is None:
            key = (args.get("NewExternalPort"), args.get("NewProtocol"), args.get("NewRemoteHost"))
            if name == "GetExternalIPAddress":
                answer = {"NewExternalIPAddress": "93.184.216.34"}
            elif name == "AddPortMapping":
                self.entries[key] = {n: args[n] for n in ENTRY}
            elif key not in self.entries:
                code = 714
            elif name == "DeletePortMapping":
                del self.entries[key]
            else:
                answer = self.entries[key]
        if code is not None:
            body = ("<s:Fault><faultcode>s:Client</faultcode><faultstring>UPnPError</faultstring>"
                    '<detail><UPnPError xmlns="urn:schemas-upnp-org:control-1-0"><errorCode>'
                    f"{code}</errorCode><errorDescription>x</errorDescription></UPnPError>"
                    "</detail></s:Fault>")
        else:
            values = "".join(f"<{k}>{v}</{k}>" for k, v in answer.items())
            body = f'<u:{name}Response xmlns:u="{WAN}">{values}</u:{name}Response>'
        return web.Response(
            status=500 if code is not None else 200, content_type="text/xml",
            text='<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/'
                 'envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
                 f"<s:Body>{body}</s:Body></s:Envelope>")


@pytest.fixture
async def router():
    fake = SoapRouter()
    app = web.Application()
    app.router.add_get("/desc.xml", fake.description)
    app.router.add_get("/scpd.xml", fake.scpd)
    app.router.add_post("/control", fake.control)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    fake.location = f"http://127.0.0.1:{port}/desc.xml"
    yield fake
    await runner.cleanup()


async def test_open_read_and_close(router):
    gateway = await upnp.connect(router.location)
    assert gateway.id == "uuid:test-router"
    assert await gateway.external_ip() == "93.184.216.34"
    assert await gateway.get(25565) is None
    await gateway.add(25565, "192.168.1.10", 25571, "MCSC a1b2c3d4", 300)
    # TCP only, for any remote address
    assert list(router.entries) == [("25565", "TCP", "")]
    assert await gateway.get(25565) == upnp.Mapping("192.168.1.10", 25571, "MCSC a1b2c3d4", 300)
    await gateway.delete(25565)
    assert router.entries == {}
    await gateway.delete(25565)  # already closed: no error


async def test_errors_carry_the_code_and_no_address(router):
    gateway = await upnp.connect(router.location)
    router.error = 725
    with pytest.raises(GatewayError) as error:
        await gateway.add(25565, "192.168.1.10", 25571, "MCSC a1b2c3d4", 300)
    assert error.value.code == upnp.ONLY_PERMANENT_LEASES
    assert "192.168" not in str(error.value)


async def test_router_that_cant_close_ports_is_not_used(router):
    router.actions.remove("DeletePortMapping")
    assert await upnp.connect(router.location) is None


async def test_find_gateway_checks_the_router(router, monkeypatch):
    async def found(_local_ip):
        return ["http://8.8.8.8/desc.xml", router.location]
    monkeypatch.setattr(upnp, "_search", found)
    assert (await upnp.find_gateway("127.0.0.1")).id == "uuid:test-router"
    assert await upnp.find_gateway("127.0.0.1", gateway_id="uuid:other") is None


async def test_only_local_devices():
    assert await upnp.connect("http://93.184.216.34/desc.xml") is None
    assert await upnp.connect("http://example.com/desc.xml") is None


@pytest.mark.parametrize("address, public", [
    ("93.184.216.34", True), ("192.168.1.1", False), ("10.0.0.1", False),
    ("100.64.0.1", False), ("100.127.255.1", False), ("", False), (None, False),
])
def test_is_public(address, public):
    assert upnp.is_public(address) is public
