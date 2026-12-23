from flask import Flask, request, jsonify
import asyncio
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
from google.protobuf.json_format import MessageToJson
import binascii
import aiohttp
import requests
import json
import like_pb2
import like_count_pb2
import uid_generator_pb2
from google.protobuf.message import DecodeError
import os
import time
import base64
import urllib.parse

app = Flask(__name__)

API_KEY = os.environ.get("API_KEY", "YASIN")

# ============================================================
# JWT CONFIG
# ============================================================
OB_VERSION = "OB56"
APP_VERSION = "1.132.12"
JWT_TIMEOUT = 8
TOKEN_MAX_AGE = 86400  # 24 ঘণ্টা

JWT_API_URLS = [
    "https://all-in-one-jwt.vercel.app/api/token",
]

REGION_TO_SERVER = {
    "BD":  "https://clientbp.ppmainecoonghj.com",
    "IND": "https://clientbp.freefireind.in",
    "ID":  "https://clientbp.ppmainecoonghj.com",
    "ME":  "https://clientbp.ppmainecoonghj.com",
    "PK":  "https://clientbp.ppmainecoonghj.com",
    "RU":  "https://clientbp.ppmainecoonghj.com",
    "BR":  "https://client.us.freefiremobile.com",
    "US":  "https://client.us.freefiremobile.com",
    "SAC": "https://client.us.freefiremobile.com",
    "NA":  "https://client.us.freefiremobile.com",
}

token_cache = {}
failed_accounts = {}

# ============================================================
# JWT HELPERS
# ============================================================
def xpopu_extract_jwt_claim(token, claim):
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        p = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(p).decode("utf-8", errors="ignore"))
        return payload.get(claim)
    except Exception:
        return None

def xpopu_pick_token(data):
    """API response থেকে যেকোনো সম্ভাব্য token ফিল্ড বের করে।"""
    if not isinstance(data, dict):
        return None
    for key in ("token", "access_token", "jwt", "id_token", "auth_token"):
        v = data.get(key)
        if v and isinstance(v, str) and len(v) > 20:
            return v
    # nested data
    nested = data.get("data")
    if isinstance(nested, dict):
        for key in ("token", "access_token", "jwt"):
            v = nested.get(key)
            if v and isinstance(v, str) and len(v) > 20:
                return v
    return None

async def xpopu_generate_jwt_token(uid, password, region="BD"):
    """
    একবারই চেষ্টা — retry নেই। fail হলে সাথে সাথে None।
    API response-এ token যেকোনো ফিল্ডে থাকতে পারে।
    """
    try:
        encoded_password = urllib.parse.quote(str(password))
        url = f"{JWT_API_URLS[0]}?uid={uid}&password={encoded_password}&region={region}"
        timeout = aiohttp.ClientTimeout(total=JWT_TIMEOUT)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    app.logger.error(f"JWT HTTP {response.status} for {uid}")
                    return None
                data = await response.json()

        tok = xpopu_pick_token(data)
        if not tok:
            app.logger.error(
                f"JWT no token for {uid}: keys={list(data.keys()) if isinstance(data, dict) else type(data)}"
            )
            return None

        lock_region = (
            data.get("lock_region")
            or xpopu_extract_jwt_claim(tok, "lock_region")
            or xpopu_extract_jwt_claim(tok, "region")
            or xpopu_extract_jwt_claim(tok, "lockRegion")
            or region
        )
        lock_region = str(lock_region).upper()

        version = (
            data.get("version")
            or xpopu_extract_jwt_claim(tok, "release_version")
            or xpopu_extract_jwt_claim(tok, "releaseVersion")
            or f"{APP_VERSION} ({OB_VERSION})"
        )

        server_url = data.get("server_url") or REGION_TO_SERVER.get(
            lock_region, REGION_TO_SERVER.get(region.upper(), REGION_TO_SERVER["BD"])
        )

        return {
            "token": tok,
            "server_url": server_url,
            "lock_region": lock_region,
            "version": str(version),
            "real_uid": str(data.get("real_uid") or data.get("account_id") or ""),
        }
    except asyncio.TimeoutError:
        app.logger.error(f"JWT timeout for {uid}")
        return None
    except Exception as e:
        app.logger.error(f"JWT exc {uid}: {e}")
        return None

async def xpopu_get_valid_token_info(uid, password, region="BD"):
    now = time.time()
    if uid in token_cache:
        info, cached_at = token_cache[uid]
        if now - cached_at < TOKEN_MAX_AGE:
            return info
    fresh = await xpopu_generate_jwt_token(uid, password, region)
    if fresh:
        token_cache[uid] = (fresh, now)
        failed_accounts.pop(uid, None)
        return fresh
    failed_accounts[uid] = now
    if uid in token_cache:
        return token_cache[uid][0]
    return None

async def xpopu_resolve_token(accounts, server_name, parallel=10, timeout=25):
    """Parallel-এ account try করে প্রথম working token নেয়।"""
    # 1) cached/file token আগে
    for acc in accounts[:80]:
        if acc.get("token"):
            return {
                "token": acc["token"],
                "server_url": REGION_TO_SERVER.get(server_name.upper(), REGION_TO_SERVER["BD"]),
                "lock_region": server_name.upper(),
                "version": f"{APP_VERSION} ({OB_VERSION})",
            }

    # 2) token_cache-এ থাকা account আগে
    for acc in accounts[:80]:
        if acc["uid"] in token_cache:
            info, cached_at = token_cache[acc["uid"]]
            if time.time() - cached_at < TOKEN_MAX_AGE:
                return info

    # 3) parallel generate
    sem = asyncio.Semaphore(parallel)
    found = {"info": None}
    event = asyncio.Event()

    async def worker(acc):
        async with sem:
            if event.is_set():
                return
            info = await xpopu_get_valid_token_info(acc["uid"], acc["password"], server_name)
            if info and info.get("token") and not event.is_set():
                found["info"] = info
                event.set()

    tasks = [asyncio.create_task(worker(acc)) for acc in accounts[:40]]
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    return found["info"]

# ============================================================
# ACCOUNTS LOADER
# ============================================================
def xpopu_load_accounts(server_name):
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        json_filename = os.path.join(base_dir, f"accounts-{server_name.upper()}.json")
        if os.path.exists(json_filename):
            with open(json_filename, "r", encoding="utf-8") as f:
                data = json.load(f)
                accounts = []
                for item in data:
                    accounts.append({
                        "uid": str(item["uid"]),
                        "password": item.get("password", ""),
                        "token": item.get("jwt_token"),
                    })
                app.logger.info(f"Loaded {len(accounts)} accounts from JSON for {server_name}")
                return accounts

        if server_name == "IND":
            filename = "account_ind.txt"
        elif server_name in {"BR", "US", "SAC", "NA"}:
            filename = "account_br.txt"
        else:
            filename = "account_bd.txt"

        filepath = os.path.join(base_dir, filename)
        if not os.path.exists(filepath):
            app.logger.error(f"No account file found for {server_name}")
            return []

        accounts = []
        with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if ':' in line:
                    parts = line.split(':', 1)
                    uid = parts[0].strip()
                    password = parts[1].strip()
                    if uid and password:
                        accounts.append({"uid": uid, "password": password, "token": None})
        app.logger.info(f"Loaded {len(accounts)} accounts from txt for {server_name}")
        return accounts
    except Exception as e:
        app.logger.error(f"Error loading accounts for server {server_name}: {e}")
        return []

# ============================================================
# URL / VERSION HELPERS
# ============================================================
def xpopu_server_url_for(server_name, token_info=None):
    if token_info and token_info.get("server_url"):
        return token_info["server_url"].rstrip("/")
    return REGION_TO_SERVER.get(server_name.upper(), REGION_TO_SERVER["BD"]).rstrip("/")

def xpopu_release_version(token_info=None):
    if token_info and token_info.get("version"):
        return token_info["version"]
    return OB_VERSION

# ============================================================
# ORIGINAL HELPERS
# ============================================================
def xpopu_encrypt_message(plaintext):
    try:
        key = b"4>!?DMF*4U+:T$.4"
        iv = b"tru1*eN!tIC.b}j~"
        cipher = AES.new(key, AES.MODE_CBC, iv)
        padded_message = pad(plaintext, AES.block_size)
        encrypted_message = cipher.encrypt(padded_message)
        return binascii.hexlify(encrypted_message).decode('utf-8')
    except Exception as e:
        app.logger.error(f"Error encrypting message: {e}")
        return None

def xpopu_create_protobuf_message(user_id, region):
    try:
        message = like_pb2.like()
        message.uid = int(user_id)
        message.region = region
        return message.SerializeToString()
    except Exception as e:
        app.logger.error(f"Error creating protobuf message: {e}")
        return None

async def xpopu_send_request(encrypted_uid, token, url, release_version="OB56"):
    try:
        edata = bytes.fromhex(encrypted_uid)
        headers = {
            'User-Agent': "Dalvik/2.1.0 (Linux; U; Android 9; ASUS_Z01QD Build/PI)",
            'Connection': "Keep-Alive",
            'Accept-Encoding': "gzip",
            'Authorization': f"Bearer {token}",
            'Content-Type': "application/x-www-form-urlencoded",
            'Expect': "100-continue",
            'X-Unity-Version': "2018.4.11f1",
            'X-GA': "v1 1",
            'ReleaseVersion': release_version
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(url, data=edata, headers=headers, timeout=8, ssl=False) as response:
                if response.status != 200:
                    return response.status
                return await response.text()
    except Exception as e:
        app.logger.error(f"Exception in send_request: {e}")
        return None

async def xpopu_send_multiple_requests(uid, server_name, url, release_version="OB56"):
    try:
        protobuf_message = xpopu_create_protobuf_message(uid, server_name)
        if protobuf_message is None:
            app.logger.error("Failed to create protobuf message.")
            return None
        encrypted_uid = xpopu_encrypt_message(protobuf_message)
        if encrypted_uid is None:
            app.logger.error("Encryption failed.")
            return None

        accounts = xpopu_load_accounts(server_name)
        if not accounts:
            app.logger.error("Failed to load accounts.")
            return None

        # parallel token resolve (batch 15) — একবারেই সব token
        sem = asyncio.Semaphore(15)
        token_results = {}

        async def fetch_token(acc):
            async with sem:
                if acc.get("token"):
                    token_results[acc["uid"]] = acc["token"]
                    return
                info = await xpopu_get_valid_token_info(acc["uid"], acc["password"], server_name)
                if info and info.get("token"):
                    token_results[acc["uid"]] = info["token"]

        await asyncio.gather(*[fetch_token(acc) for acc in accounts], return_exceptions=True)

        # টোকেন যতগুলো পেয়েছি সেগুলো দিয়ে like পাঠাই
        tokens = [t for t in token_results.values() if t]
        if not tokens:
            app.logger.error("No valid tokens generated.")
            return None

        app.logger.info(f"Got {len(tokens)} valid tokens, sending likes...")

        tasks = []
        for i in range(220):
            tok = tokens[i % len(tokens)]
            tasks.append(xpopu_send_request(encrypted_uid, tok, url, release_version))

        results = await asyncio.gather(*tasks, return_exceptions=True)
        return results
    except Exception as e:
        app.logger.error(f"Exception in send_multiple_requests: {e}")
        return None

def xpopu_create_protobuf(uid):
    try:
        message = uid_generator_pb2.uid_generator()
        message.saturn_ = int(uid)
        message.garena = 1
        return message.SerializeToString()
    except Exception as e:
        app.logger.error(f"Error creating uid protobuf: {e}")
        return None

def xpopu_enc(uid):
    protobuf_data = xpopu_create_protobuf(uid)
    if protobuf_data is None:
        return None
    return xpopu_encrypt_message(protobuf_data)

def xpopu_make_request(encrypt, server_name, token, server_url=None, release_version="OB56"):
    try:
        base = server_url.rstrip("/") if server_url else xpopu_server_url_for(server_name)
        url = f"{base}/GetPlayerPersonalShow"
        edata = bytes.fromhex(encrypt)
        headers = {
            'User-Agent': "Dalvik/2.1.0 (Linux; U; Android 9; ASUS_Z01QD Build/PI)",
            'Connection': "Keep-Alive",
            'Accept-Encoding': "gzip",
            'Authorization': f"Bearer {token}",
            'Content-Type': "application/x-www-form-urlencoded",
            'Expect': "100-continue",
            'X-Unity-Version': "2018.4.11f1",
            'X-GA': "v1 1",
            'ReleaseVersion': release_version
        }
        response = requests.post(url, data=edata, headers=headers, verify=False, timeout=10)
        return xpopu_decode_protobuf(response.content)
    except Exception as e:
        app.logger.error(f"Error in make_request: {e}")
        return None

def xpopu_decode_protobuf(binary):
    try:
        items = like_count_pb2.Info()
        items.ParseFromString(binary)
        return items
    except DecodeError as e:
        app.logger.error(f"Error decoding Protobuf data: {e}")
        return None
    except Exception as e:
        app.logger.error(f"Unexpected error during protobuf decoding: {e}")
        return None

# ============================================================
# ROUTE — /like
# ============================================================
@app.route('/like', methods=['GET'])
def xpopu_handle_requests():
    api_key = request.args.get("key", "")
    if api_key != API_KEY:
        return jsonify({"error": "Invalid or missing API key"}), 401

    uid = request.args.get("uid")
    server_name = request.args.get("server_name", "").upper()
    if not uid or not server_name:
        return jsonify({"error": "UID and server_name are required"}), 400

    started = time.time()

    try:
        async def xpopu_process_request():
            accounts = xpopu_load_accounts(server_name)
            if not accounts:
                raise Exception(f"No accounts found for {server_name}.")

            token_info = await xpopu_resolve_token(accounts, server_name)
            if not token_info:
                raise Exception("No working JWT token found for this region.")
            token = token_info["token"]

            encrypted_uid = xpopu_enc(uid)
            if encrypted_uid is None:
                raise Exception("Encryption of UID failed.")

            server_url = xpopu_server_url_for(server_name, token_info)
            release_version = xpopu_release_version(token_info)

            before = xpopu_make_request(
                encrypted_uid, server_name, token,
                server_url=server_url, release_version=release_version
            )
            if before is None:
                raise Exception("Failed to retrieve initial player info.")
            before_data = json.loads(MessageToJson(before))
            before_like = int(before_data.get('AccountInfo', {}).get('Likes', 0))
            app.logger.info(f"Likes before command: {before_like}")

            like_url = f"{server_url}/LikeProfile"
            await xpopu_send_multiple_requests(uid, server_name, like_url, release_version)

            after = xpopu_make_request(
                encrypted_uid, server_name, token,
                server_url=server_url, release_version=release_version
            )
            if after is None:
                raise Exception("Failed to retrieve player info after like requests.")
            after_data = json.loads(MessageToJson(after))
            after_like = int(after_data['AccountInfo'].get('Likes', 0))
            player_id = int(after_data['AccountInfo']['UID'])
            player_name = str(after_data['AccountInfo']['PlayerNickname'])
        # proto3: Level 0 হলে JSON-এ আসে না, তাই .get() ব্যবহার
            player_level = int(after_data['AccountInfo'].get('Level', 0))
            like_given = after_like - before_like
            current_time_text = f"{round(time.time() - started, 2)}s"
            status = 1 if like_given != 0 else 2
            return {
            "LikesGivenByAPI": like_given,
            "LikesafterCommand": after_like,
            "LikesbeforeCommand": before_like,
            "PlayerNickname": player_name,
            "PlayerLevel": player_level,
            "UID": player_id,
            "Server": server_name,
            "ResetTime": "4:00 AM",
            "Message": f"After 4 AM use /like {uid} again to get likes.",
            "RunningTime": current_time_text,
            "UseOnlyOne": True,
            "status": status,
        }

        result = asyncio.run(xpopu_process_request())
        return jsonify(result)
    except Exception as e:
        app.logger.error(f"Error processing request: {e}")
        return jsonify({"error": str(e), "status": 0}), 500

# ============================================================
# ROUTE — /gen-tokens
# ============================================================
@app.route('/gen-tokens', methods=['GET'])
def xpopu_gen_tokens():
    key = request.args.get("key", "")
    if key != API_KEY:
        return jsonify({"error": "Invalid key"}), 403

    server_name = request.args.get("server", "IND").upper()
    parallel = int(request.args.get("parallel", 15))
    save = request.args.get("save", "0") == "1"
    force = request.args.get("force", "0") == "1"

    accounts = xpopu_load_accounts(server_name)
    if not accounts:
        return jsonify({"error": f"No accounts found for {server_name}"}), 404

    base_dir = os.path.dirname(os.path.abspath(__file__))
    json_filename = os.path.join(base_dir, f"accounts-{server_name}.json")

    existing = {}
    if not force and os.path.exists(json_filename):
        try:
            with open(json_filename, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    if item.get("jwt_token"):
                        existing[str(item["uid"])] = item["jwt_token"]
        except Exception as e:
            app.logger.warning(f"existing read: {e}")

    async def generate_all():
        sem = asyncio.Semaphore(parallel)

        async def worker(acc):
            async with sem:
                if not force and acc["uid"] in existing:
                    return {
                        "uid": acc["uid"], "password": acc["password"],
                        "jwt_token": existing[acc["uid"]],
                        "status": "already_have"
                    }
                info = await xpopu_generate_jwt_token(acc["uid"], acc["password"], server_name)
                if info:
                    token_cache[acc["uid"]] = (info, time.time())
                    return {
                        "uid": acc["uid"], "password": acc["password"],
                        "jwt_token": info["token"],
                        "status": "ok"
                    }
                return {
                    "uid": acc["uid"], "password": acc["password"],
                    "jwt_token": None, "status": "failed"
                }

        return await asyncio.gather(*[worker(acc) for acc in accounts])

    started = time.time()
    result = asyncio.run(generate_all())
    elapsed = round(time.time() - started, 2)

    ok = [r for r in result if r["status"] == "ok"]
    already = [r for r in result if r["status"] == "already_have"]
    failed = [r for r in result if r["status"] == "failed"]

    saved = False
    saved_count = 0
    if save:
        out = [
            {"uid": r["uid"], "password": r["password"], "jwt_token": r["jwt_token"]}
            for r in result if r["jwt_token"]
        ]
        try:
            with open(json_filename, "w", encoding="utf-8") as f:
                json.dump(out, f, indent=2)
            saved = True
            saved_count = len(out)
        except Exception as e:
            app.logger.error(f"Save failed: {e}")

    return jsonify({
        "total": len(result),
        "success_new": len(ok),
        "already_had": len(already),
        "failed": len(failed),
        "time": f"{elapsed}s",
        "saved_to_file": saved,
        "saved_count": saved_count,
        "accounts": result
    })

# ============================================================
# ROUTE — /reset-cache
# ============================================================
@app.route('/reset-cache', methods=['GET'])
def xpopu_reset_cache():
    key = request.args.get("key", "")
    if key != API_KEY:
        return jsonify({"error": "Invalid key"}), 403
    token_cache.clear()
    failed_accounts.clear()
    return jsonify({"message": "Cache cleared"})

@app.route('/', methods=['GET'])
def xpopu_root():
    return jsonify({
        "status": "online",
        "version": OB_VERSION,
        "app_version": APP_VERSION,
        "cached_tokens": len(token_cache),
        "failed_accounts": len(failed_accounts),
    })

if __name__ == '__main__':
    app.run(debug=True, use_reloader=False)