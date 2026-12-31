import requests
import logging
import jsonpickle

class Device:
    def __init__(self, access_token, name, dsn, lan_ip, key, lan_enabled) -> None:
        self.name = name
        self.dsn = dsn
        self.lan_ip = lan_ip
        self.key = key
        self.lan_enabled = lan_enabled
        self.properties = getProperties(access_token, dsn)

        if lan_enabled:
            self.Lanip = getLanip(access_token, key)


USER_URL = "https://user-field.aylanetworks.com/users"
APP_ID = "schneider-5w-id"
APP_SECRET = "schneider-4p5If6sO_QS9F0mQLJmOoCxswng"
REQUEST_TIMEOUT = 15

class AylaAuthError(Exception):
    pass

def _tokens_from(response):
    try:
        respjson = response.json()
    except ValueError:
        respjson = {}
    if response.status_code != 200 or "access_token" not in respjson:
        raise AylaAuthError("status {}: {}".format(response.status_code, respjson.get("error", response.text)))
    return {"auth_token": respjson["access_token"], "refresh_token": respjson.get("refresh_token")}

def requestTokens(email, password, app_id=APP_ID, app_secret=APP_SECRET):
    """Sign in and return {"auth_token", "refresh_token"}. Raises AylaAuthError on failure."""
    data = {"user":{"email":email,"application":{"app_id":app_id,"app_secret":app_secret},"password":password}}
    try:
        response = requests.post(USER_URL + "/sign_in.json", json=data, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise AylaAuthError(str(e))
    return _tokens_from(response)

def refreshTokens(refresh_token):
    """Exchange a refresh token for new tokens. Raises AylaAuthError on failure."""
    try:
        response = requests.post(USER_URL + "/refresh_token.json", json={"user":{"refresh_token":refresh_token}}, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.RequestException as e:
        raise AylaAuthError(str(e))
    return _tokens_from(response)

def login(email, password, app_id=APP_ID, app_secret=APP_SECRET):
    try:
        return requestTokens(email, password, app_id, app_secret)
    except AylaAuthError as e:
        logging.error("Login failed with error: {}".format(e))
        exit(1)

def getDevices(access_token):
    url = "https://ads-field.aylanetworks.com/apiv1/devices.json"
    headers = {"authorization":"auth_token {}".format(access_token)}
    response = requests.request("GET", url, headers=headers)
    respjson = response.json()

    if response.status_code != 200:
        logging.error("Failed to get devices with error: {}".format(respjson["error"]))
        exit(1)

    devices = []
    for device in respjson:
        d = device["device"]
        devices.append(Device(access_token, d['product_name'], d['dsn'], d['lan_ip'], d['key'], d['lan_enabled']))

    return devices

def getLanip(access_token, device_id):
    url = f"https://ads-field.aylanetworks.com/apiv1/devices/{device_id}/lan.json"
    headers = {"authorization":"auth_token {}".format(access_token)}
    response = requests.request("GET", url, headers=headers)
    respjson = response.json()

    if response.status_code != 200:
        logging.error("Failed to get lanip for device {} with error: {}".format(device_id, respjson["error"]))
        exit(1)

    return respjson

def getProperties(access_token, device_serial_number):
    url = f"https://ads-field.aylanetworks.com/apiv1/dsns/{device_serial_number}/properties.json"
    headers = {"authorization":"auth_token {}".format(access_token)}
    response = requests.request("GET", url, headers=headers)
    respjson = response.json()

    if response.status_code != 200:
        logging.error("Failed to get properties for device {} with error: {}".format(device_serial_number, respjson["error"]))
        exit(1)

    return respjson
