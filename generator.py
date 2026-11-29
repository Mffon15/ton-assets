#!/bin/env python3
"""مولّد ملفات ton-assets — نسخة محصّنة:
- لا يُفرّغ ملفات API عند فشل الشبكة (يحتفظ بالبيانات الموجودة)
- TON_ASSETS_OFFLINE=1 يتخطى كل الاستدعاءات الخارجية
- يمنع تكرار عناوين الحسابات
- لا ينهار السحب بسبب ملف yaml فارغ/مفقود أو استجابة API مشوّهة
- الكتابة ذرّية (ملف مؤقت + استبدال) حتى لا يتلف JSON عند انقطاع السحب
"""
import json
import os
import glob
import logging
import tempfile
import yaml

from dexes import (__get_stonfi_assets, __get_dedust_assets, __get_backed_assets,
                   update_stonfi_routers)
from utlis import normalize_address

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")


def _offline() -> bool:
    """قراءة البيئة عند كل استدعاء — لا عند الاستيراد فقط."""
    return os.environ.get("TON_ASSETS_OFFLINE") == "1"


# توافق خلفي: كان يُقرأ عند الاستيراد. الدوال الآن تقرأه ديناميكياً.
OFFLINE = _offline()
# لا تُعد كتابة ملف مُولّد من API إذا قلت عناصره عن هذه النسبة من الموجود
MIN_KEEP_RATIO = 0.5

EXPLORER_JETTONS = "https://tonviewer.com/"
EXPLORER_ACCOUNTS = "https://tonviewer.com/"
EXPLORER_COLLECTIONS = "https://tonviewer.com/"

DEXES_FILE_NAME = "imported_from_dex.yaml"
BACKED_FILE_NAME = "backed.yaml"


def _load_yaml_file(path):
    """تحميل yaml واحد. يرجع None للملف الفارغ، ويرفع خطأً واضحاً للملف التالف."""
    with open(path, encoding="utf-8") as f:
        try:
            return yaml.safe_load(f)
        except yaml.YAMLError as exc:
            raise ValueError(f"{path}: invalid YAML — {exc}") from exc


def _atomic_write_text(path, text):
    """كتابة ذرّية: ملف مؤقت في نفس المجلد ثم استبدال — لا ملف مقطوع عند انقطاع السحب."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _atomic_write_json(path, data):
    _atomic_write_text(path, json.dumps(data, indent=" ", sort_keys=True, ensure_ascii=False))


def _atomic_write_yaml(path, data):
    _atomic_write_text(path, yaml.safe_dump(data, sort_keys=True, allow_unicode=True))


def _safe_write_yaml(path, new_items, label):
    """يكتب فقط إذا كانت البيانات الجديدة موثوقة — يحمي من فقدان الأصول عند 403/انقطاع الشبكة."""
    old_items = []
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                doc = yaml.safe_load(f)
            old_items = doc if isinstance(doc, list) else ([doc] if doc else [])
        except Exception:
            old_items = []
    if not new_items:
        logging.warning("%s: النتيجة 0 عنصر — الاحتفاظ بالملف الموجود (%d عنصر)", label, len(old_items))
        return False
    if old_items and len(new_items) < len(old_items) * MIN_KEEP_RATIO:
        logging.warning("%s: %d عنصر جديد < %.0f%% من الموجود (%d) — الاحتفاظ بالملف",
                        label, len(new_items), MIN_KEEP_RATIO * 100, len(old_items))
        return False
    _atomic_write_yaml(path, new_items)
    logging.info("%s: كُتب %d عنصراً", label, len(new_items))
    return True


def collect_all_dexes():
    if _offline():
        logging.warning("وضع OFFLINE — تخطّي تحديث DEX")
        return
    temp, jettons = list(), list()
    for file in sorted(glob.glob("jettons/*.yaml")):
        if file.endswith(DEXES_FILE_NAME):
            continue
        doc = _load_yaml_file(file)
        if doc is None:
            logging.warning("%s: ملف فارغ — تخطّيه", file)
            continue
        temp.append(doc)
    for item in temp:
        if isinstance(item, list):
            jettons.extend(item)
        else:
            jettons.append(item)

    already_exist_address = dict()
    for jetton in jettons:
        if not isinstance(jetton, dict) or "address" not in jetton:
            continue
        try:
            already_exist_address[normalize_address(jetton["address"], True)] = True
        except (TypeError, ValueError) as exc:
            logging.warning("عنوان موجود غير صالح — تخطّيه: %s (%s)", jetton.get("name"), exc)
            continue

    assets = __get_dedust_assets() + __get_stonfi_assets()
    assets_for_save = dict()
    for asset in assets:
        try:
            asset.address = normalize_address(asset.address, True)
        except (TypeError, ValueError) as exc:
            logging.warning("أصل من API بعنوان غير صالح — تخطّيه: %s (%s)", asset.name, exc)
            continue
        if already_exist_address.get(asset.address, None):
            continue
        assets_for_save[asset.address] = {
            "name": asset.name, "address": asset.address, "symbol": asset.symbol
        }
    _safe_write_yaml(f"jettons/{DEXES_FILE_NAME}",
                     list(sorted(assets_for_save.values(), key=lambda x: x["symbol"])), "DEX")


def collect_all_backed():
    if _offline():
        logging.warning("وضع OFFLINE — تخطّي تحديث backed")
        return
    assets = __get_backed_assets()
    assets_for_save = dict()
    for asset in assets:
        try:
            asset.address = normalize_address(asset.address, True)
        except (TypeError, ValueError) as exc:
            logging.warning("أصل backed بعنوان غير صالح — تخطّيه: %s (%s)", asset.name, exc)
            continue
        assets_for_save[asset.address] = {
            "name": asset.name, "address": asset.address, "symbol": asset.symbol
        }
    _safe_write_yaml(f"jettons/{BACKED_FILE_NAME}",
                     list(sorted(assets_for_save.values(), key=lambda x: x["symbol"])), "backed")


ALLOWED_KEYS = {"symbol", "name", "address", "description", "image", "social",
                "websites", "decimals", "coinmarketcap", "coingecko"}


def merge_jettons():
    jettons = []
    for file in sorted(glob.glob("jettons/*.yaml")):
        doc = _load_yaml_file(file)
        if doc is None:
            logging.warning("%s: ملف فارغ — تخطّيه", file)
            continue
        if isinstance(doc, list):
            jettons.extend(doc)
        else:
            jettons.append(doc)

    already_exist_address = dict()
    for j in jettons:
        if not isinstance(j, dict):
            raise Exception("invalid jetton entry (not a mapping)")
        extra = set(j.keys()) - ALLOWED_KEYS
        if extra:
            raise Exception(f"invalid keys {extra} in {j.get('name')}")
        if len(set(j.keys()) & {"name", "symbol", "address"}) < 3:
            raise Exception(f"name, symbol, and address are required in {j.get('name')}")
        for field in ["symbol", "name", "address", "description", "image", "coinmarketcap", "coingecko"]:
            if not isinstance(j.get(field, ""), str):
                raise Exception(f"invalid field type for {field} in {j.get('name')}")
        if "image" in j and j["image"].startswith("https://cache.tonapi.io"):
            raise Exception(f"don't use cache.tonapi.io as image source in {j.get('name')}")
        try:
            normalized = normalize_address(j["address"], True)
        except (TypeError, ValueError) as exc:
            raise Exception(f"invalid address for {j.get('name')}: {exc}") from exc
        if normalized in already_exist_address:
            raise Exception(f"duplicate address for {j['name']} and {already_exist_address[normalized]}")
        already_exist_address[normalized] = j["name"]
        j["address"] = normalized
        for field in ["social", "websites"]:
            if field in j and (not isinstance(j[field], list) or any(not isinstance(x, str) for x in j[field])):
                raise Exception(f"invalid list field type for {field} in {j.get('name')}")
        if "decimals" in j:
            try:
                j["decimals"] = int(j["decimals"])
            except (TypeError, ValueError) as exc:
                raise Exception(f"invalid decimals for {j.get('name')}: {j['decimals']!r}") from exc

    _atomic_write_json("jettons.json", jettons)
    return sorted([(j.get("name", "unknown"), j.get("address", "unknown")) for j in jettons])


def merge_accounts(accounts):
    """مثل الأصل + منع التكرار (كان التكرار يمرّ بصمت)."""
    main_page = list()
    collected = list()

    def extend(items, to_main=False, source=""):
        # ملف yaml قد يحوي كائناً واحداً بدل قائمة — طبّعه بدل تجاهله بصمت.
        if isinstance(items, dict):
            items = [items]
        for x in items or []:
            if not isinstance(x, dict) or "address" not in x:
                continue
            try:
                addr = normalize_address(x["address"], True)
            except (TypeError, ValueError) as exc:
                raise Exception(f"invalid address in {source} for {x.get('name')}: {exc}") from exc
            x["address"] = addr
            collected.append(x)
            if to_main:
                main_page.append((x.get("name", ""), addr))

    main_files = ("accounts/infrastructure.yaml", "accounts/defi.yaml", "accounts/celebrities.yaml")
    other_files = ("accounts/givers.yaml", "accounts/custodians.yaml", "accounts/bridges.yaml",
                   "accounts/validators.yaml", "accounts/scammers.yaml", "accounts/notcoin.yaml",
                   "accounts/dapps.yaml", "accounts/ston.yaml")
    for file in main_files:
        if not os.path.isfile(file):
            logging.warning("%s: ملف مفقود — تخطّيه", file)
            continue
        extend(_load_yaml_file(file), to_main=True, source=file)
    for file in other_files:
        if not os.path.isfile(file):
            logging.warning("%s: ملف مفقود — تخطّيه", file)
            continue
        extend(_load_yaml_file(file), source=file)
    # ملفات جديدة ظهرت في السحب (upstream) ولم تُدرج في القائمة أعلاه — اسحبها أيضاً.
    known = set(main_files) | set(other_files)
    for file in sorted(glob.glob("accounts/*.yaml")):
        if file in known:
            continue
        logging.info("%s: ملف حسابات جديد من السحب — إدراجه", file)
        extend(_load_yaml_file(file), source=file)

    seen, deduped = set(), []
    for x in collected:
        if x["address"] in seen:
            logging.warning("duplicate account %s (%s) — skipped", x["address"], x.get("name"))
            continue
        seen.add(x["address"])
        deduped.append(x)

    accounts.extend(deduped)
    _atomic_write_json("accounts.json", accounts)

    seen_main, mp = set(), []
    for name, addr in main_page:
        if addr in seen_main:
            continue
        seen_main.add(addr)
        mp.append((name, addr))
    return mp


def merge_collections():
    collections = list()
    for file in sorted(glob.glob("collections/*.yaml")):
        doc = _load_yaml_file(file)
        if doc is None:
            logging.warning("%s: ملف فارغ — تخطّيه", file)
            continue
        if isinstance(doc, list):
            collections.extend(doc)
        else:
            collections.append(doc)
    for collection in collections:
        if not isinstance(collection, dict) or "address" not in collection:
            raise Exception(f"invalid collection entry (address required): {collection!r}")
        try:
            collection["address"] = normalize_address(collection["address"], True)
        except (TypeError, ValueError) as exc:
            raise Exception(f"invalid address for {collection.get('name')}: {exc}") from exc
    _atomic_write_json("collections.json", collections)
    return sorted([(c.get("name", "unknown"), c.get("address", "unknown")) for c in collections])


def main():
    if len([x for x in glob.glob("*.yaml")]) > 0:
        raise Exception("please don't add yaml files to root directory. use jettons/ or collections/")
    update_stonfi_routers()
    collect_all_dexes()
    collect_all_backed()
    merge_jettons()
    collections = merge_collections()
    accounts = merge_accounts([])
    accounts_md = "\n".join(
        "[%s](%s%s) | %s" % (n, EXPLORER_ACCOUNTS, a, normalize_address(a, False))
        for n, a in accounts)
    collections_md = "\n".join(
        "[%s](%s%s) | %s" % (n, EXPLORER_COLLECTIONS, a, normalize_address(a, False))
        for n, a in collections)
    # القالب يحوي معاملين فقط (حسابات + مجموعات)
    with open("readme.md.template", encoding="utf-8") as f:
        template = f.read()
    _atomic_write_text("README.md", template % (accounts_md, collections_md))


if __name__ == "__main__":
    main()
