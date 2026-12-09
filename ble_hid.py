"""Bluetooth LE HID (HID over GATT): the laptop advertises itself as a BLE
keyboard + mouse. Any Android, iPad or PC pairs with it once from its normal
Bluetooth settings; nothing to install on the other side.

Runs on BlueZ through D-Bus (GattManager1 + LEAdvertisingManager1), so it does
not interfere with Bluetooth mice/keyboards already connected to the laptop.

Safety: reports need an encrypted (bonded) link, and new pairings are accepted
only while pairing mode is on (started from the settings app, 2 minutes).
"""
import json
import os
import re
import socket
import struct
import threading
import time

import dbus
import dbus.exceptions
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

BLUEZ = "org.bluez"
GATT_MANAGER = "org.bluez.GattManager1"
ADV_MANAGER = "org.bluez.LEAdvertisingManager1"
AGENT_MANAGER = "org.bluez.AgentManager1"
OM_IFACE = "org.freedesktop.DBus.ObjectManager"
PROP_IFACE = "org.freedesktop.DBus.Properties"
SVC_IFACE = "org.bluez.GattService1"
CHRC_IFACE = "org.bluez.GattCharacteristic1"
DESC_IFACE = "org.bluez.GattDescriptor1"
ADV_IFACE = "org.bluez.LEAdvertisement1"
AGENT_IFACE = "org.bluez.Agent1"

BASE = "/io/github/galaxy_multicontrol"
KEYBOARD_ID, MOUSE_ID, CONSUMER_ID = 1, 2, 3

REPORT_MAP = bytes([
    # keyboard, report 1 (+ LED output report)
    0x05, 0x01, 0x09, 0x06, 0xA1, 0x01, 0x85, KEYBOARD_ID,
    0x05, 0x07, 0x19, 0xE0, 0x29, 0xE7, 0x15, 0x00, 0x25, 0x01, 0x75, 0x01, 0x95, 0x08, 0x81, 0x02,
    0x95, 0x01, 0x75, 0x08, 0x81, 0x01,
    0x95, 0x05, 0x75, 0x01, 0x05, 0x08, 0x19, 0x01, 0x29, 0x05, 0x91, 0x02,
    0x95, 0x01, 0x75, 0x03, 0x91, 0x01,
    0x95, 0x06, 0x75, 0x08, 0x15, 0x00, 0x26, 0xFF, 0x00, 0x05, 0x07, 0x19, 0x00, 0x2A, 0xFF, 0x00,
    0x81, 0x00,
    0xC0,
    # mouse, report 2: 5 buttons, X/Y 16-bit, wheel, AC pan
    0x05, 0x01, 0x09, 0x02, 0xA1, 0x01, 0x85, MOUSE_ID, 0x09, 0x01, 0xA1, 0x00,
    0x05, 0x09, 0x19, 0x01, 0x29, 0x05, 0x15, 0x00, 0x25, 0x01, 0x95, 0x05, 0x75, 0x01, 0x81, 0x02,
    0x95, 0x01, 0x75, 0x03, 0x81, 0x01,
    0x05, 0x01, 0x09, 0x30, 0x09, 0x31, 0x16, 0x01, 0x80, 0x26, 0xFF, 0x7F, 0x75, 0x10, 0x95, 0x02,
    0x81, 0x06,
    0x09, 0x38, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06,
    0x05, 0x0C, 0x0A, 0x38, 0x02, 0x15, 0x81, 0x25, 0x7F, 0x75, 0x08, 0x95, 0x01, 0x81, 0x06,
    0xC0, 0xC0,
    # consumer control, report 3
    0x05, 0x0C, 0x09, 0x01, 0xA1, 0x01, 0x85, CONSUMER_ID,
    0x15, 0x00, 0x26, 0xFF, 0x03, 0x19, 0x00, 0x2A, 0xFF, 0x03, 0x75, 0x10, 0x95, 0x01, 0x81, 0x00,
    0xC0,
])

SECURE_READ = ["read", "encrypt-read"]
SECURE_NOTIFY = ["read", "encrypt-read", "notify", "encrypt-notify"]


def _bytes(b):
    return dbus.Array([dbus.Byte(x) for x in b], signature="y")


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


class Failed(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Failed"


class NotPermitted(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.NotPermitted"


class Rejected(dbus.exceptions.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"


# ---------------------------------------------------------------- GATT object tree
class Application(dbus.service.Object):
    def __init__(self, bus):
        self.path = BASE
        self.services = []
        super().__init__(bus, self.path)

    @dbus.service.method(OM_IFACE, out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self):
        out = {}
        for s in self.services:
            out[s.get_path()] = s.get_properties()
            for c in s.chars:
                out[c.get_path()] = c.get_properties()
                for d in c.descs:
                    out[d.get_path()] = d.get_properties()
        return out


class Service(dbus.service.Object):
    def __init__(self, bus, index, uuid):
        self.path = f"{BASE}/service{index}"
        self.uuid = uuid
        self.chars = []
        super().__init__(bus, self.path)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {SVC_IFACE: {"UUID": self.uuid, "Primary": True,
                            "Characteristics": dbus.Array([c.get_path() for c in self.chars],
                                                          signature="o")}}

    def add(self, chrc):
        self.chars.append(chrc)
        return chrc


class Characteristic(dbus.service.Object):
    def __init__(self, bus, service, uuid, flags, value=b"", on_write=None, on_notify=None):
        self.path = f"{service.path}/char{len(service.chars)}"
        self.service, self.uuid, self.flags = service, uuid, flags
        self.value = bytes(value)
        self.descs = []
        self.notifying = False
        self.on_write, self.on_notify = on_write, on_notify
        super().__init__(bus, self.path)
        service.add(self)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {CHRC_IFACE: {"Service": self.service.get_path(), "UUID": self.uuid,
                             "Flags": self.flags,
                             "Descriptors": dbus.Array([d.get_path() for d in self.descs],
                                                       signature="o")}}

    @dbus.service.method(PROP_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        return self.get_properties()[CHRC_IFACE]

    @dbus.service.method(CHRC_IFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return _bytes(self.value)

    @dbus.service.method(CHRC_IFACE, in_signature="aya{sv}")
    def WriteValue(self, value, options):
        self.value = bytes(value)
        if self.on_write:
            self.on_write(self.value)

    @dbus.service.method(CHRC_IFACE)
    def StartNotify(self):
        if not self.notifying:
            self.notifying = True
            if self.on_notify:
                self.on_notify(self, True)

    @dbus.service.method(CHRC_IFACE)
    def StopNotify(self):
        if self.notifying:
            self.notifying = False
            if self.on_notify:
                self.on_notify(self, False)

    @dbus.service.signal(PROP_IFACE, signature="sa{sv}as")
    def PropertiesChanged(self, interface, changed, invalidated):
        pass

    def notify(self, value):
        self.value = bytes(value)
        self.PropertiesChanged(CHRC_IFACE, {"Value": _bytes(self.value)}, [])


class Descriptor(dbus.service.Object):
    def __init__(self, bus, chrc, uuid, flags, value):
        self.path = f"{chrc.path}/desc{len(chrc.descs)}"
        self.chrc, self.uuid, self.flags, self.value = chrc, uuid, flags, bytes(value)
        super().__init__(bus, self.path)
        chrc.descs.append(self)

    def get_path(self):
        return dbus.ObjectPath(self.path)

    def get_properties(self):
        return {DESC_IFACE: {"Characteristic": self.chrc.get_path(), "UUID": self.uuid,
                             "Flags": self.flags}}

    @dbus.service.method(PROP_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        return self.get_properties()[DESC_IFACE]

    @dbus.service.method(DESC_IFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, options):
        return _bytes(self.value)


class Advertisement(dbus.service.Object):
    def __init__(self, bus, name):
        self.path = f"{BASE}/adv0"
        self.name = name
        self.discoverable = True
        super().__init__(bus, self.path)

    def props(self):
        return {"Type": "peripheral",
                "ServiceUUIDs": dbus.Array(["1812"], signature="s"),
                "Appearance": dbus.UInt16(0x03C0),
                "LocalName": dbus.String(self.name),
                "Discoverable": dbus.Boolean(self.discoverable)}

    @dbus.service.method(PROP_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, iface):
        return self.props()

    @dbus.service.method(ADV_IFACE)
    def Release(self):
        pass


class Agent(dbus.service.Object):
    """Just-Works pairing agent, accepting only while pairing mode is on."""

    def __init__(self, bus, owner):
        self.owner = owner
        super().__init__(bus, f"{BASE}/agent")

    def _check(self, what, device):
        if not self.owner.pairing:
            self.owner.log(f"페어링 거절 ({what}, 페어링 모드 아님): {device}")
            raise Rejected("pairing mode off")
        self.owner.log(f"페어링 수락 ({what}): {device}")

    @dbus.service.method(AGENT_IFACE)
    def Release(self):
        pass

    @dbus.service.method(AGENT_IFACE, in_signature="o")
    def RequestAuthorization(self, device):
        self._check("authorization", device)

    @dbus.service.method(AGENT_IFACE, in_signature="ou")
    def RequestConfirmation(self, device, passkey):
        self._check(f"confirm {passkey:06d}", device)

    @dbus.service.method(AGENT_IFACE, in_signature="os")
    def AuthorizeService(self, device, uuid):
        # Only GATT (HID over LE) is wanted; refuse classic profiles such as audio,
        # so the tablet does not start routing sound to the laptop.
        self.owner.log(f"클래식 프로필 거절: {uuid}")
        raise Rejected("only HID over GATT")

    @dbus.service.method(AGENT_IFACE)
    def Cancel(self):
        pass


# ---------------------------------------------------------------- transport
class BleHid:
    """Same send API as aoa.AoaHid; reports are queued to the BlueZ thread."""

    def __init__(self, log=print, name=None):
        self.log = log
        self.name = name or socket.gethostname()[:20]
        self.buttons = 0
        self.ready = False          # GATT app + advertising registered
        self.error = None
        self.pairing = False
        self.pair_until = 0.0
        self.subscribed = set()
        self.peer = None            # connected central alias
        self.hosts_path = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                                       "galaxy-multicontrol", "ble_hosts.json")
        try:
            with open(self.hosts_path) as f:
                self.hosts = set(json.load(f))      # addresses of tablets that used our HID
        except (OSError, ValueError):
            self.hosts = set()
        self.connected_hosts = set()   # device paths of hosts connected right now
        self._mouse_chr = self._kb_chr = self._cc_chr = None
        self._lock = threading.Lock()
        self._pending_mouse = None
        threading.Thread(target=self._run, daemon=True).start()

    # ---- public state
    @property
    def connected(self):
        return MOUSE_ID in self.subscribed or bool(self.connected_hosts)

    def start_pairing(self, seconds=120):
        GLib.idle_add(self._start_pairing, seconds)

    # ---- BlueZ thread
    def _run(self):
        dbus.mainloop.glib.threads_init()
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        try:
            self.bus = dbus.SystemBus()
            self.adapter_path = self._find_adapter()
            if not self.adapter_path:
                raise RuntimeError("BLE 광고를 지원하는 블루투스 어댑터 없음")
            self.address = str(dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path), PROP_IFACE)
                               .Get("org.bluez.Adapter1", "Address"))
            self._build()
            self._register()
        except Exception as ex:      # noqa: BLE001 - report any BlueZ problem in the UI
            self.error = str(ex)
            self.log("무선(BLE) 사용 불가:", ex)
            return
        self._fix_alias()
        self._scan_connected()
        self.bus.add_signal_receiver(self._props_changed, dbus_interface=PROP_IFACE,
                                     signal_name="PropertiesChanged", arg0="org.bluez.Device1",
                                     path_keyword="path")
        self.bus.add_signal_receiver(self._bluez_owner, signal_name="NameOwnerChanged",
                                     dbus_interface="org.freedesktop.DBus", arg0=BLUEZ)
        GLib.timeout_add(1000, self._tick)
        GLib.MainLoop().run()

    def _bluez_owner(self, name, old, new):
        """bluetoothd restarted: our GATT app and advertisement are gone; register again."""
        if not new:
            self.ready = False
            self.subscribed.clear()
            self.connected_hosts.clear()
            self.log("bluetoothd 중지됨")
            return
        self.log("bluetoothd 재시작됨 → 무선 다시 등록")

        def again():
            try:
                self.adapter_path = self._find_adapter()
                if not self.adapter_path:
                    return True          # adapter not back yet: retry
                self._register()
                if self.pairing:
                    GLib.timeout_add(1500, lambda: self._start_pairing(
                        max(10, int(self.pair_until - time.time()))) and False)
            except dbus.exceptions.DBusException as ex:
                self.log("무선 재등록 실패:", ex.get_dbus_message())
                return True
            return False
        GLib.timeout_add(1500, again)

    def _find_adapter(self):
        om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
        for path, ifaces in om.GetManagedObjects().items():
            if GATT_MANAGER in ifaces and ADV_MANAGER in ifaces:
                return path
        return None

    def _build(self):
        bus = self.bus
        self.app = Application(bus)
        notify = self._on_notify

        hid = Service(bus, 0, "1812")
        Characteristic(bus, hid, "2a4a", ["read"], [0x11, 0x01, 0x00, 0x02])          # HID Information
        Characteristic(bus, hid, "2a4b", SECURE_READ, REPORT_MAP)                       # Report Map
        Characteristic(bus, hid, "2a4c", ["write-without-response"], [0])               # Control Point
        Characteristic(bus, hid, "2a4e", ["read", "write-without-response"], [1])       # Protocol Mode
        self._kb_chr = Characteristic(bus, hid, "2a4d", SECURE_NOTIFY, bytes(8), on_notify=notify)
        Descriptor(bus, self._kb_chr, "2908", ["read"], [KEYBOARD_ID, 1])
        kb_out = Characteristic(bus, hid, "2a4d",
                                ["read", "encrypt-read", "write", "encrypt-write",
                                 "write-without-response"], [0])
        Descriptor(bus, kb_out, "2908", ["read"], [KEYBOARD_ID, 2])
        self._mouse_chr = Characteristic(bus, hid, "2a4d", SECURE_NOTIFY, bytes(7), on_notify=notify)
        Descriptor(bus, self._mouse_chr, "2908", ["read"], [MOUSE_ID, 1])
        self._cc_chr = Characteristic(bus, hid, "2a4d", SECURE_NOTIFY, bytes(2), on_notify=notify)
        Descriptor(bus, self._cc_chr, "2908", ["read"], [CONSUMER_ID, 1])

        bat = Service(bus, 1, "180f")
        Characteristic(bus, bat, "2a19", ["read", "notify"], [100])

        dis = Service(bus, 2, "180a")
        Characteristic(bus, dis, "2a29", ["read"], b"Galaxy Multi Control")
        Characteristic(bus, dis, "2a50", ["read"], struct.pack("<BHHH", 0x02, 0x1D6B, 0x0246, 0x0100))

        self.app.services = [hid, bat, dis]
        self.adv = Advertisement(bus, self.name)
        self.agent = Agent(bus, self)

    def _register(self):
        adapter = self.bus.get_object(BLUEZ, self.adapter_path)
        props = dbus.Interface(adapter, PROP_IFACE)
        if not props.Get("org.bluez.Adapter1", "Powered"):
            props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
        gatt = dbus.Interface(adapter, GATT_MANAGER)
        self._adv_mgr = dbus.Interface(adapter, ADV_MANAGER)

        def fail(what):
            def h(ex):
                self.error = f"{what}: {ex.get_dbus_message()}"
                self.log("무선(BLE) 등록 실패:", self.error)
            return h

        def adv_ok():
            self.ready = True
            self.log(f"무선(BLE) 준비됨: '{self.name}'")

        def app_ok():
            self._adv_mgr.RegisterAdvertisement(self.adv.path, {}, reply_handler=adv_ok,
                                                error_handler=fail("광고"))
        # async: BlueZ calls back into our objects while registering
        gatt.RegisterApplication(self.app.path, {}, reply_handler=app_ok,
                                 error_handler=fail("GATT"))

    def _readvertise(self):
        try:
            self._adv_mgr.UnregisterAdvertisement(self.adv.path)
        except dbus.exceptions.DBusException:
            pass
        self._adv_mgr.RegisterAdvertisement(
            self.adv.path, {}, reply_handler=lambda: None,
            error_handler=lambda ex: self.log("광고 재등록 실패:", ex.get_dbus_message()))

    def _start_pairing(self, seconds):
        if not self.ready:
            return False
        agents = dbus.Interface(self.bus.get_object(BLUEZ, "/org/bluez"), AGENT_MANAGER)
        try:
            agents.RegisterAgent(self.agent._object_path, "NoInputNoOutput")
        except dbus.exceptions.DBusException:
            pass
        try:
            agents.RequestDefaultAgent(self.agent._object_path)
        except dbus.exceptions.DBusException as ex:
            self.log("기본 에이전트 요청 실패:", ex.get_dbus_message())
        # BlueZ rejects incoming pairing before asking the agent when the adapter is not
        # pairable (desktop settings panels turn it off when they close)
        try:
            props = dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path), PROP_IFACE)
            props.Set("org.bluez.Adapter1", "PairableTimeout", dbus.UInt32(0))
            props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True))
            # The tablet bonds over classic Bluetooth when it knows the laptop as dual-mode;
            # BlueZ refuses classic connections from unknown devices unless discoverable.
            # The bond then also yields LE keys (cross-transport key derivation).
            props.Set("org.bluez.Adapter1", "DiscoverableTimeout", dbus.UInt32(seconds))
            props.Set("org.bluez.Adapter1", "Discoverable", dbus.Boolean(True))
        except dbus.exceptions.DBusException as ex:
            self.log("Pairable 설정 실패:", ex.get_dbus_message())
        self.pairing = True
        self.pair_until = time.time() + seconds
        # advertisement stays as registered (always discoverable): re-registering it
        # while the controller is busy has crashed bluetoothd (BlueZ bug), dropping
        # every Bluetooth device including the mouse. Pairing stays gated by the agent.
        self.log(f"페어링 모드 {seconds}초: 태블릿 블루투스 설정에서 '{self.name}' 선택")
        return False

    def _stop_pairing(self):
        self.pairing = False
        try:
            dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path), PROP_IFACE).Set(
                "org.bluez.Adapter1", "Discoverable", dbus.Boolean(False))
        except dbus.exceptions.DBusException:
            pass
        try:
            agents = dbus.Interface(self.bus.get_object(BLUEZ, "/org/bluez"), AGENT_MANAGER)
            agents.UnregisterAgent(self.agent._object_path)
        except dbus.exceptions.DBusException:
            pass
        self.log("페어링 모드 종료")

    def _tick(self):
        if self.pairing and time.time() > self.pair_until:
            self._stop_pairing()
        return True

    # ---- hosts (tablets) that connect to us
    def _dev(self, path):
        try:
            return dbus.Interface(self.bus.get_object(BLUEZ, path), PROP_IFACE).GetAll("org.bluez.Device1")
        except dbus.exceptions.DBusException:
            return None

    def _is_host(self, d):
        """A central that uses our HID: known tablet, or a paired phone/tablet/computer."""
        if d is None:
            return False
        addr = str(d.get("Address"))
        if addr in self.hosts:
            return True
        # BlueZ may keep a second, unpaired object for the same tablet (connected via its
        # random address, resolved to the identity address): accept it if that address is bonded.
        if not (d.get("Paired") or addr in self._paired_addresses()):
            return False
        uuids = {str(u)[4:8] for u in d.get("UUIDs", [])}
        if uuids & {"1812", "1124"}:          # it is itself a mouse/keyboard
            return False
        return str(d.get("Icon", "")) in ("phone", "computer")

    def _paired_addresses(self):
        om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
        return {str(i["org.bluez.Device1"]["Address"]) for i in om.GetManagedObjects().values()
                if "org.bluez.Device1" in i and i["org.bluez.Device1"].get("Paired")}

    def _save_hosts(self):
        try:
            os.makedirs(os.path.dirname(self.hosts_path), exist_ok=True)
            with open(self.hosts_path, "w") as f:
                json.dump(sorted(self.hosts), f)
        except OSError:
            pass

    def _scan_connected(self):
        om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
        for path, ifaces in om.GetManagedObjects().items():
            d = ifaces.get("org.bluez.Device1")
            if d and d.get("Connected") and self._is_host(d):
                self._host_up(str(path), d)

    def _host_up(self, path, d):
        if path in self.connected_hosts:
            return
        self.connected_hosts.add(path)
        self.peer = str(d.get("Alias"))
        self.log("무선 호스트 연결:", self.peer)
        # If it does not subscribe soon, re-publish the GATT app so BlueZ sends
        # "Service Changed" and the tablet re-reads and re-subscribes our HID.
        GLib.timeout_add(4000, self._check_subscribed, path)

    def _check_subscribed(self, path):
        """Tablet linked but its HID host has not subscribed (yet). Only log it: dropping
        the link from here cut off HID set-ups that were still in progress."""
        if path in self.connected_hosts and MOUSE_ID not in self.subscribed:
            self.log("태블릿 연결됨, HID 구독 대기 중")
        return False

    def _props_changed(self, iface, changed, invalidated, path=None):
        if "Connected" not in changed:
            return
        d = self._dev(path)
        alias = str(d.get("Alias")) if d else path
        if changed["Connected"]:
            if self._is_host(d):
                self._host_up(str(path), d)
        else:
            if str(path) in self.connected_hosts:
                self.connected_hosts.discard(str(path))
                self.subscribed.clear()
                self.log("무선 호스트 연결 해제:", alias)
                if self.peer == alias:
                    self.peer = None

    def _fix_alias(self):
        """Some apps leave a machine-generated Bluetooth name behind; the tablet would show it."""
        try:
            props = dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path), PROP_IFACE)
            alias = str(props.Get("org.bluez.Adapter1", "Alias"))
            name = str(props.Get("org.bluez.Adapter1", "Name"))
            if alias != name and re.fullmatch(r"[A-Za-z0-9+/=_-]{24,}", alias):
                props.Set("org.bluez.Adapter1", "Alias", dbus.String(name))
                self.log(f"블루투스 이름 복구: '{alias[:12]}…' → '{name}'")
        except dbus.exceptions.DBusException as ex:
            self.log("블루투스 이름 확인 실패:", ex.get_dbus_message())

    def _on_notify(self, chrc, on):
        rid = {id(self._kb_chr): KEYBOARD_ID, id(self._mouse_chr): MOUSE_ID,
               id(self._cc_chr): CONSUMER_ID}[id(chrc)]
        if on:
            self.subscribed.add(rid)
        else:
            self.subscribed.discard(rid)
        if rid == MOUSE_ID and on:
            om = dbus.Interface(self.bus.get_object(BLUEZ, "/"), OM_IFACE)
            for path, ifaces in om.GetManagedObjects().items():
                d = ifaces.get("org.bluez.Device1")
                if d and d.get("Connected") and self._is_host(d) and not (
                        {str(u)[4:8] for u in d.get("UUIDs", [])} & {"1812", "1124"}):
                    if str(d["Address"]) not in self.hosts:
                        self.hosts.add(str(d["Address"]))
                        self._save_hosts()
                    self.connected_hosts.add(str(path))
                    self.peer = str(d.get("Alias"))
        if rid == MOUSE_ID:
            self.log("BLE HID 구독" if on else "BLE HID 구독 해제")
            if on and self.pairing:
                self._stop_pairing()

    # ---- sending (any thread)
    def _post(self, chrc, report):
        GLib.idle_add(self._emit, chrc, report)

    @staticmethod
    def _emit(chrc, report):
        chrc.notify(report)
        return False

    def shutdown(self, timeout=3.0):
        """Before exiting: stop advertising and drop tablet links, so the tablet never
        connects to (or re-reads) a GATT database without our HID service. Android drops
        a bonded HID device that it once found without the HID service."""
        if not self.ready:
            return
        done = threading.Event()

        def work():
            try:
                self._adv_mgr.UnregisterAdvertisement(self.adv.path)
            except dbus.exceptions.DBusException:
                pass
            for path in list(self.connected_hosts):
                try:
                    dbus.Interface(self.bus.get_object(BLUEZ, path), "org.bluez.Device1").Disconnect(timeout=2)
                except dbus.exceptions.DBusException:
                    pass
            done.set()
            return False
        GLib.idle_add(work)
        done.wait(timeout)

    def open(self):
        pass

    def close(self):
        pass

    def mouse(self, dx=0, dy=0, wheel=0, pan=0, buttons=None):
        if buttons is not None:
            self.buttons = buttons
        while True:
            sx, sy = _clamp(dx, -32767, 32767), _clamp(dy, -32767, 32767)
            self._post(self._mouse_chr, struct.pack("<BhhbB", self.buttons, sx, sy,
                                                     _clamp(wheel, -127, 127),
                                                     _clamp(pan, -127, 127) & 0xFF))
            dx, dy, wheel, pan = dx - sx, dy - sy, 0, 0
            if dx == 0 and dy == 0:
                break

    def button(self, mask, down):
        b = (self.buttons | mask) if down else (self.buttons & ~mask)
        if b != self.buttons:
            self.mouse(buttons=b)

    def keyboard(self, modifiers, keys):
        keys = list(keys)[:6]
        self._post(self._kb_chr, bytes([modifiers, 0] + keys + [0] * (6 - len(keys))))

    def consumer(self, usage):
        self._post(self._cc_chr, struct.pack("<H", usage))

    def release_all(self):
        self.mouse(buttons=0)
        self.keyboard(0, [])
        self.consumer(0)
