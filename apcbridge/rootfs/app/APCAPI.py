from http.server import BaseHTTPRequestHandler, HTTPServer
from APCEncryption import APCEncryption
from base64 import b64encode, b64decode
from typing import Callable
import logging
import json
import time
import threading
import requests
import os
import AylaCloudAPI

PING_TIMEOUT = 10           # seconds to wait for the device on each local request
PING_RETRIES = 3
IP_REFRESH_COOLDOWN = 300   # minimum seconds between cloud lookups of device IPs

api = None

class APCAPIHttpServer(BaseHTTPRequestHandler):
    def _set_response(self):
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.end_headers()

    def do_GET(self):
        if(self.path == "/local_lan/commands.json"):
            host_ip = self.client_address[0]
            device = api.get_device_by_ip(host_ip)

            if device == None:
                logging.error("Device with IP " + host_ip + " not found")
                self.send_response(500)
                self.end_headers()
                return

            # Take the queued commands atomically so one arriving right now is not lost.
            dataPendJsonStr = json.dumps(device.take_pending()).replace(" ", "")
            data = b'{"seq_no":' + str(device.seq_no).encode('utf-8') + b',"data":' + dataPendJsonStr.encode('utf-8') + b'}'
            device.seq_no += 1

            (enc, sign) = device.crypt_config.encryptAndSign(data)

            resp = f'{{"enc":"{b64encode(enc).decode()}","sign":"{b64encode(sign).decode()}"}}'

            self._set_response()
            self.wfile.write(resp.encode('utf-8'))

            logging.info(f"GET request\nHost: {host_ip}\nPath: {self.path}\nPlaintext Response: {data}\nEncrypted Response: {resp}\n")

        else:
            self.send_response(400)
            self.end_headers()

    def do_POST(self):
        if(self.path == "/local_lan/key_exchange.json"):
            content_length = int(self.headers['Content-Length']) # <--- Gets the size of data
            post_data = self.rfile.read(content_length) # <--- Gets the data itself
            body_json = json.loads(post_data.decode('utf-8'))

            device = api.get_device_by_key_id(body_json["key_exchange"]["key_id"])

            if device == None:
                logging.error("Device with key_id " + body_json["key_exchange"]["key_id"] + " not found")
                self.send_response(500)
                self.end_headers()
                return

            config = APCEncryption(
                body_json["key_exchange"]["random_1"],
                APCEncryption.random_token(16),
                body_json["key_exchange"]["time_1"],
                int(time.time() * 1000000),
                device.Lanip["lanip"]["lanip_key"]
                )

            device.crypt_config = config

            resp = f'{{"random_2": "{config.SRnd2}", "time_2": {config.NTime2}}}'

            self._set_response()
            self.wfile.write(resp.encode('utf-8'))

            logging.info(f"POST request\nHost: {device.lan_ip}\nPath: {self.path}\nBody: {post_data.decode('utf-8')}\nResponse: {resp}\n")
            logging.debug(f"Encryption Paramters\nAppSignKey: {config.app_sign_key().hex()}\nAppCryptoKey: {config.app_crypto_key().hex()}\nAppIvSeed: {config.app_iv_seed().hex()}\nDevSignKey: {config.dev_sign_key().hex()}\n")

        elif(self.path.startswith("/local_lan/property/datapoint.json")):
            host_ip = self.client_address[0]
            content_length = int(self.headers['Content-Length'])
            post_data = self.rfile.read(content_length)
            body_json = json.loads(post_data.decode('utf-8'))

            device = api.get_device_by_ip(host_ip)

            if device == None:
                logging.error("Device with IP " + host_ip + " not found")
                self.send_response(500)
                self.end_headers()
                return

            enc = b64decode(body_json["enc"])
            sign = b64decode(body_json["sign"])
            dec = device.crypt_config.decryptAndVerify(enc, sign)

            self._set_response()
            self.wfile.write(post_data)
            logging.info(f"POST request\nHost: {host_ip}\nPath: {self.path}\nBody: {post_data.decode('utf-8')}\nDecrypted Body: {dec.decode('utf-8')}\n")

            if api.on_device_update:
                api.on_device_update(device, json.loads(dec.decode('utf-8')))

        # temporary endpoint to set setting values on the device
        # elif(self.path == "/set_device_property"):
        #     content_length = int(self.headers['Content-Length'])
        #     post_data = self.rfile.read(content_length)
        #     body_json = json.loads(post_data.decode('utf-8'))
        #     logging.info(f"POST request\nPath: {self.path}\nBody: {post_data.decode('utf-8')}\n")

        #     device = api.get_device_by_ip(body_json["device_ip"])

        #     if device == None:
        #         logging.error("Device with IP " + body_json["device_ip"] + " not found")
        #         self.send_response(500)
        #         self.end_headers()
        #         return

        #     device.set_property(body_json["property_name"], body_json["value"])
        #     device.notify()

        #     self._set_response()
        #     self.wfile.write('{"success": true}'.encode('utf-8'))
        # else:
        #     self.send_response(400)
        #     self.end_headers()

class DeviceProperty:
    def __init__(self, property):
        self.property = property

    def set_value(self, value):
        self.property["value"] = value

    def toJSON(self):
        return {"property": {"base_type":self.property["base_type"],"value":self.property["value"],"metadata":None,"name":self.property["name"]}}

class Device:
    def __init__(self, name, dsn, lan_ip, key, lan_enabled, properties, Lanip):
        self.name = name
        self.dsn = dsn
        self.lan_ip = lan_ip
        self.key = key
        self.lan_enabled = lan_enabled
        self.Lanip = Lanip

        self.crypt_config: APCEncryption = None
        self.seq_no = 1
        self.data_pending = {}
        self._pending_lock = threading.Lock()
        # Set when a command is queued, so the ping loop notifies the device right away.
        self.wake = threading.Event()

        self.properties = []
        for prop in properties:
            self.properties.append(DeviceProperty(prop["property"]))

    def _local_reg(self, notify):
        return requests.post(
            'http://' + self.lan_ip + '/local_reg.json',
            json = {"local_reg":{"uri":"/local_lan","notify":notify,"ip":api.ip,"port":api.port}},
            timeout = PING_TIMEOUT,
        )

    def ping(self, notify=0):
        kind = "notify" if notify == 1 else "ping"
        tried_ip = self.lan_ip
        for attempt in range(1, PING_RETRIES + 1):
            try:
                logging.info("Sending {} to {} (attempt {}/{})\n".format(kind, tried_ip, attempt, PING_RETRIES))
                r = self._local_reg(notify)
                logging.info(f"{r.request.body}")
                if r.status_code != 202:
                    logging.info("Request failed with status code {}".format(r.status_code))
                return
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                logging.info("Request failed with connection error (attempt {}/{}): {}".format(attempt, PING_RETRIES, str(e)))
            except Exception as e:
                logging.info("Request failed with exception {}".format(str(e)))
                return

        # Unreachable: the device may have a new IP. Another thread may already have refreshed it.
        api.refresh_device_ips()
        if self.lan_ip == tried_ip:
            return
        try:
            logging.info("Retrying {} with refreshed IP {}".format(kind, self.lan_ip))
            r = self._local_reg(notify)
            if r.status_code != 202:
                logging.info("Retry with new IP failed with status code {}".format(r.status_code))
        except Exception as e:
            logging.info("Retry with new IP failed with exception {}".format(str(e)))

    def get_writeable_property_names(self):
        names = []
        for dp in self.properties:
            if dp.property["read_only"] == False:
                names.append(dp.property["name"])
        return names

    def get_property(self, name) -> DeviceProperty:
        for dp in self.properties:
            if(dp.property["name"] == name):
                return dp
        return None

    def set_property(self, name, value):
        """Queue a new value for the device. Returns at once; the ping loop delivers it."""
        prop = self.get_property(name)
        with self._pending_lock:
            prop.set_value(value)
            # Keep only the latest value per property.
            queued = [p for p in self.data_pending.get("properties", []) if p["property"]["name"] != name]
            queued.append(prop.toJSON())
            self.data_pending["properties"] = queued
        self.wake.set()

    def take_pending(self):
        with self._pending_lock:
            pending = self.data_pending
            self.data_pending = {}
        return pending

    def ping_forever(self, interval=30):
        """Ping every `interval` seconds, or notify immediately when a command is queued."""
        self.ping()
        while True:
            notify = self.wake.wait(interval)
            self.wake.clear()
            self.ping(notify=1 if notify else 0)

class APCAPI:
    server: HTTPServer
    devices: list[Device]
    on_device_update: Callable = None

    def __init__(self, ip, port):
        global api

        self.ip = ip
        self.port = port
        self.server = None
        self.devices = []
        self._cloud_lock = threading.Lock()
        self._last_ip_refresh = None

        with open("./config.json", "r") as file:
            config_data = json.loads(file.read())
            self.auth_token = config_data.get("auth_token")
            self.refresh_token = config_data.get("refresh_token")
            devices_list = config_data["devices"]

        for device in devices_list:
            self.devices.append(Device(**device))

        api = self

        threading.Thread(target=self.start).start()

    def get_device_by_sn(self, dsn) -> Device:
        for device in self.devices:
            if(device.dsn == dsn):
                return device
        return None

    def get_device_by_ip(self, ip) -> Device:
        for device in self.devices:
            if(device.lan_ip == ip):
                return device
        return None

    def get_device_by_key_id(self, key_id) -> Device:
        for device in self.devices:
            if(device.Lanip["lanip"]["lanip_key_id"] == key_id):
                return device
        return None

    def start(self):
        try:
            self.server = HTTPServer((self.ip, self.port), APCAPIHttpServer)
        except:
            self.server = HTTPServer(('0.0.0.0', self.port), APCAPIHttpServer)
        logging.info(f"Starting server on {self.server.server_address}")
        self.server.serve_forever()

    def stop(self):
        logging.info("Stopping server")
        self.server.shutdown()
        self.server.server_close()

    def refresh_device_ips(self) -> bool:
        """Ask the Ayla cloud for the devices' current LAN IPs. Returns True if any IP changed."""
        with self._cloud_lock:
            now = time.monotonic()
            if self._last_ip_refresh is not None and now - self._last_ip_refresh < IP_REFRESH_COOLDOWN:
                return False
            self._last_ip_refresh = now
            logging.info("Device unreachable; refreshing device IPs from cloud")

            tokens_changed = False
            response = self._get_cloud_devices()
            if response is not None and response.status_code == 401:
                if not self._renew_tokens():
                    return False
                tokens_changed = True
                response = self._get_cloud_devices()

            updated = False
            if response is None:
                pass
            elif response.status_code != 200:
                logging.error("Ayla cloud returned status {} when refreshing IPs: {}".format(response.status_code, response.text))
            else:
                for entry in response.json():
                    cloud = entry.get("device", {})
                    local_device = self.get_device_by_sn(cloud.get("dsn"))
                    new_ip = cloud.get("lan_ip")
                    if local_device and new_ip and local_device.lan_ip != new_ip:
                        logging.info("Updating IP for {} ({}): {} -> {}".format(local_device.name, local_device.dsn, local_device.lan_ip, new_ip))
                        local_device.lan_ip = new_ip
                        updated = True

            if updated or tokens_changed:
                self._persist_config()
            return updated

    def _get_cloud_devices(self):
        if not self.auth_token:
            # Config written by an older version: behave as an expired token.
            response = requests.Response()
            response.status_code = 401
            return response
        try:
            return requests.get(
                "https://ads-field.aylanetworks.com/apiv1/devices.json",
                headers={"authorization": "auth_token {}".format(self.auth_token)},
                timeout=10,
            )
        except Exception as e:
            logging.error("Failed to query Ayla cloud for device IPs: {}".format(e))
            return None

    def _renew_tokens(self) -> bool:
        tokens = None
        if self.refresh_token:
            try:
                tokens = AylaCloudAPI.refreshTokens(self.refresh_token)
                logging.info("Ayla cloud token refreshed")
            except AylaCloudAPI.AylaAuthError as e:
                logging.error("Failed to refresh Ayla cloud token: {}".format(e))

        email, password = os.environ.get("APC_EMAIL"), os.environ.get("APC_PASSWORD")
        if tokens is None and email and password:
            try:
                tokens = AylaCloudAPI.requestTokens(email, password)
                logging.info("Signed in to Ayla cloud again")
            except AylaCloudAPI.AylaAuthError as e:
                logging.error("Failed to sign in to Ayla cloud: {}".format(e))

        if tokens is None:
            logging.error("Cannot refresh device IPs: cloud token expired and it could not be renewed. Run login.py again.")
            return False

        self.auth_token = tokens["auth_token"]
        self.refresh_token = tokens["refresh_token"] or self.refresh_token
        return True

    def _persist_config(self):
        """Save tokens and device IPs. Caller must hold _cloud_lock."""
        try:
            with open("./config.json", "r") as f:
                config_data = json.loads(f.read())
            config_data["auth_token"] = self.auth_token
            config_data["refresh_token"] = self.refresh_token
            for cfg_dev in config_data.get("devices", []):
                local_device = self.get_device_by_sn(cfg_dev.get("dsn"))
                if local_device:
                    cfg_dev["lan_ip"] = local_device.lan_ip
            # Write to a temp file and swap it in, so a crash never leaves a half-written config.
            with open("./config.json.tmp", "w") as f:
                json.dump(config_data, f, indent=4)
            os.replace("./config.json.tmp", "./config.json")
        except Exception as e:
            logging.error("Failed to persist config.json: {}".format(e))
