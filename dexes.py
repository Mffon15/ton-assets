import logging
import os
import yaml
from typing import List

import requests
from pydantic import BaseModel

TIMEOUT = 30   # يمنع تعليق الـ job إلى الأبد


def _offline() -> bool:
    """قراءة البيئة عند كل استدعاء — لا عند الاستيراد فقط."""
    return os.environ.get("TON_ASSETS_OFFLINE") == "1"


# توافق خلفي: كان يُقرأ عند الاستيراد. الدوال الآن تقرأه ديناميكياً.
OFFLINE = _offline()


class Asset(BaseModel):
    name: str
    address: str
    symbol: str


class MegatonAsset(Asset):
    type: int
    isVisible: int


class StonfiAsset(BaseModel):
    contract_address: str
    display_name: str
    symbol: str
    kind: str
    decimals: int
    community: bool
    blacklisted: bool
    deprecated: bool


def __get_stonfi_assets() -> List[Asset]:
    if _offline():
        return list()
    try:
        response = requests.get("https://api.ston.fi/v1/assets", timeout=TIMEOUT)
        if response.status_code != 200:
            logging.error("failed to get stonfi assets (%s)", response.status_code)
            return list()
        data = response.json()
    except Exception as e:
        logging.error("stonfi request failed: %s", e)
        return list()
    if not isinstance(data, dict):
        logging.error("stonfi: unexpected payload type %s — ignoring", type(data).__name__)
        return list()
    asset_list = data.get("asset_list", [])
    if not isinstance(asset_list, list):
        logging.error("stonfi: asset_list is not a list — ignoring")
        return list()
    assets = list()
    for item in asset_list:
        if not isinstance(item, dict):
            continue
        try:
            a = StonfiAsset(**item)
            if a.community or a.blacklisted or a.deprecated or a.kind != "Jetton":
                continue
            assets.append(Asset(name=a.display_name, address=a.contract_address, symbol=a.symbol))
        except Exception:
            continue
    return assets


# كود upstream ميت: لا يستدعيه generator.py ولا أي مسار آخر (Megaton واجهات API قديمة).
# مُبقى عمداً لتقليل الاحتكاك مع upstream — لا تربطه بدون قرار صريح بإعادة تفعيل المصدر.
def __get_megaton_assets() -> List[Asset]:
    if _offline():
        return list()
    try:
        response = requests.get("https://megaton.fi/api/token/infoList", timeout=TIMEOUT)
        if response.status_code != 200:
            return list()
        data = response.json()
    except Exception as e:
        logging.error("megaton request failed: %s", e)
        return list()
    if not isinstance(data, list):
        logging.error("megaton: unexpected payload type %s — ignoring", type(data).__name__)
        return list()
    assets = list()
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            a = MegatonAsset(**item)
            if a.isVisible == 1 and a.type == 2:
                assets.append(Asset(name=a.name, address=a.address, symbol=a.symbol))
        except Exception:
            continue
    return assets


def __get_dedust_assets() -> List[Asset]:
    if _offline():
        return list()
    try:
        response = requests.get("https://assets.dedust.io/list.json", timeout=TIMEOUT)
        if response.status_code != 200:
            logging.error("failed to get dedust assets (%s)", response.status_code)
            return list()
        data = response.json()
    except Exception as e:
        logging.error("dedust request failed: %s", e)
        return list()
    if not isinstance(data, list):
        logging.error("dedust: unexpected payload type %s — ignoring", type(data).__name__)
        return list()
    # عناوين غير موثوقة — لا تُدرج في القائمة أبداً
    b_addrs = {
        "EQBiyZMUXvdnRYFUk3_R5uPdsR2ROI9mes_1S-jL1tIQDhDK",
        "EQB22u_EPF5DyqtZRhjJ2YiZliN-w5ZCq6F_PY6Ia6bvi3Et",  # DUROV, untrusted (#6312)
    }
    assets = list()
    for item in data:
        if not isinstance(item, dict):
            continue
        addr = item.get("address")
        if not addr or addr in b_addrs:
            continue
        try:
            assets.append(Asset(**item))
        except Exception:
            continue
    return assets


def __get_backed_assets() -> List[Asset]:
    if _offline():
        return list()
    try:
        response = requests.get("https://api.backed.fi/api/v1/token", timeout=TIMEOUT)
        if response.status_code != 200:
            logging.error("failed to get backed assets (%s)", response.status_code)
            return list()
        data = response.json()
    except Exception as e:
        logging.error("backed request failed: %s", e)
        return list()
    if not isinstance(data, dict):
        logging.error("backed: unexpected payload type %s — ignoring", type(data).__name__)
        return list()
    nodes = data.get("nodes", [])
    if not isinstance(nodes, list):
        logging.error("backed: nodes is not a list — ignoring")
        return list()
    assets = list()
    for item in nodes:
        if not isinstance(item, dict):
            continue
        ton_addr = ""
        deployments = item.get("deployments", [])
        if not isinstance(deployments, list):
            continue
        for d in deployments:
            if not isinstance(d, dict):
                continue
            if str(d.get("network", "")).lower() == "ton":
                raw_addr = d.get("address", "")
                if isinstance(raw_addr, str) and raw_addr:
                    ton_addr = raw_addr.removeprefix("ton:")
        if ton_addr == "":
            continue
        try:
            assets.append(Asset(name=item["name"], address=ton_addr, symbol=item["symbol"]))
        except Exception:
            continue
    return assets


def update_stonfi_routers():
    if _offline():
        logging.warning("OFFLINE — تخطّي تحديث راوترات STON.fi")
        return
    try:
        response = requests.get("https://api.ston.fi/v1/routers", timeout=TIMEOUT)
        if response.status_code != 200:
            logging.error("failed to update stonfi routers (%s)", response.status_code)
            return
        data = response.json()
    except Exception as e:
        logging.error("routers request failed: %s", e)
        return
    if not isinstance(data, dict):
        logging.error("routers: unexpected payload type %s — ignoring", type(data).__name__)
        return
    router_list = data.get("router_list", [])
    if not isinstance(router_list, list):
        logging.error("routers: router_list is not a list — ignoring")
        return
    routers = [{"address": item["address"], "name": "STON.fi DEX"}
               for item in router_list
               if isinstance(item, dict) and isinstance(item.get("address"), str) and item.get("address")]
    if len(routers) == 0:
        logging.warning("0 راوتر — الاحتفاظ بـ accounts/ston.yaml الموجود")
        return
    path = "accounts/ston.yaml"
    try:
        with open(path, encoding="utf-8") as f:
            old = yaml.safe_load(f) or []
        if isinstance(old, dict):
            old = [old]
    except Exception:
        old = []
    if old and len(routers) < len(old) * 0.5:
        logging.warning("الراوترات الجديدة (%d) أقل من نصف الموجودة (%d) — الاحتفاظ", len(routers), len(old))
        return
    routers.sort(key=lambda x: x["address"])
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(routers, f, sort_keys=True, allow_unicode=True)
