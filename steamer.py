#!/usr/bin/env python3
import json
import os
import re
import sys
import time
import requests

CONFIG = "config.json"
VALID = "valid_appids.json"
APPS_MAP = "steam_apps_map.json"
OWNED = "my_owned_ids.json"
FREE = "free_unowned_ids.json"
PHASE4_PROG = "phase4_progress.json"

UNAVAILABLE_PRICE = 1000000
SAVE_HTML_DEBUG = True
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})


def load_json(path, default=None):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default if default is not None else {}


def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def get_valid_appids(api_key):
    all_apps = []
    last_appid = 0
    for _ in range(20):
        params = {"key": api_key, "include_dlc": "true", "max_results": 50000}
        if last_appid:
            params["last_appid"] = last_appid
        r = SESSION.get("https://api.steampowered.com/IStoreService/GetAppList/v1/", params=params, timeout=15)
        r.raise_for_status()
        body = r.json().get("response", {})
        all_apps.extend(body.get("apps", []))
        if not body.get("have_more_results"):
            break
        last_appid = body.get("last_appid")
        time.sleep(0.5)
    return [a["appid"] for a in all_apps if "appid" in a]


def query_app_details(appid):
    url = f"https://store.steampowered.com/api/appdetails?appids={appid}"
    try:
        r = SESSION.get(url, timeout=15)
    except (requests.Timeout, requests.ConnectionError):
        return "empty"
    if r.status_code == 429:
        return "rate_limited"
    try:
        data = r.json()
    except (json.JSONDecodeError, ValueError):
        return "empty"
    if not isinstance(data, dict):
        return "empty"
    entry = data.get(str(appid), {})
    if not entry.get("success"):
        return "unavailable"
    d = entry["data"]
    price = 0
    if not d.get("is_free", False):
        po = d.get("price_overview")
        if po:
            price = po.get("final", 0)
        else:
            return "unavailable"
    packages = d.get("packages", [])
    return {"type": d.get("type"), "price": price, "packageid": packages[0] if packages else None}


def get_owned_games(cookies):
    r = SESSION.get(
        "https://store.steampowered.com/dynamicstore/userdata/",
        cookies=cookies, timeout=15
    )
    if r.status_code != 200:
        return None
    return r.json().get("rgOwnedApps", [])


def add_free_license(subid, appid, sessionid):
    url = f"https://store.steampowered.com/freelicense/addfreelicense/{subid}"
    try:
        r = SESSION.post(
            url,
            data={"sessionid": sessionid, "ajax": "true"},
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": f"https://store.steampowered.com/app/{appid}/",
            },
            timeout=15,
        )
    except (requests.Timeout, requests.ConnectionError):
        return "error"

    try:
        body = r.json()
    except (json.JSONDecodeError, ValueError):
        body = None

    if isinstance(body, dict):
        err = (body.get("error") or body.get("message") or "").lower()
        if "rate limited" in err or "ratelimited" in err:
            return "rate_limited"
        prd = body.get("purchaseresultdetail")
        if prd == 53:
            return "rate_limited"
        if r.status_code == 200:
            if body.get("success"):
                return "added"
            return f"denied: {body.get('error') or body.get('message') or str(body)}"
        msg = body.get('error') or body.get('message') or ''
        return f"HTTP {r.status_code} {msg}"

    if isinstance(body, list):
        return "added"

    if r.status_code == 429:
        return "rate_limited"
    if r.status_code == 403:
        return "denied: AccessDenied"
    if r.status_code != 200:
        return f"HTTP {r.status_code}"
    return f"bad_json"


def extract_subid_from_store_page(appid, cookies):
    try:
        r = SESSION.get(
            f"https://store.steampowered.com/app/{appid}/",
            cookies=cookies,
            timeout=15
        )
    except (requests.Timeout, requests.ConnectionError):
        return None
    text = r.text
    # check rgPackages JS data block
    m = re.search(r'rgPackages\s*:\s*\[([^\]]+)\]', text)
    if m:
        nums = re.findall(r'\d+', m.group(1))
        if nums:
            return int(nums[0])
    # try known HTML/JS patterns
    for p in [r'AddFreeLicense\(\s*(\d+)',
              r'name="subid\[\]"\s+value="(\d+)"',
              r'addfreelicense/(\d+)', r'data-packageid="(\d+)"',
              r'["\']packageid["\']\s*:\s*(\d+)',
              r'packageid[=:]\s*["\']?(\d+)',
              r'data-ds-packageid="(\d+)"',
              r'SubID["\']?\s*[:=]\s*["\']?(\d+)']:
        m = re.search(p, text)
        if m:
            return int(m.group(1))
    if SAVE_HTML_DEBUG:
        os.makedirs("debug_html", exist_ok=True)
        with open(f"debug_html/{appid}.html", "w") as f:
            f.write(text)
    return None


def main():
    cfg = load_json(CONFIG)
    if not cfg or "steam_api_key" not in cfg or "steamid" not in cfg:
        print("Missing config.json. Create it with:")
        print(json.dumps({
            "steam_api_key": "GET_THIS_FROM https://steamcommunity.com/dev/apikey",
            "steamid": "GET_YOUR_STEAMID64_FROM https://steamcommunity.com/dev/apikey",
            "cookies": {
                "steamLoginSecure": "FROM_BROWSER_DEVTOOLS (required for Phase 4)",
                "sessionid": "FROM_BROWSER_DEVTOOLS (required for Phase 4)",
            },
        }, indent=2))
        sys.exit(1)

    api_key = cfg["steam_api_key"]
    steamid = cfg["steamid"]
    cookies = cfg.get("cookies", {})
    sessionid = cookies.get("sessionid", "")

    # seed session CookieJar so auth survives cross-domain redirects
    for domain in ["store.steampowered.com", "checkout.steampowered.com", "steamcommunity.com"]:
        for name, val in cookies.items():
            SESSION.cookies.set(name, val, domain=domain, path="/")

    # ── Phase 1: build appid -> {type, price} map ──────────────────────────
    print("=== Phase 1: Fetching valid AppIDs ===")
    try:
        valid_ids = get_valid_appids(api_key)
    except Exception as e:
        print(f"GetAppList failed: {e}")
        sys.exit(1)
    print(f"  {len(valid_ids)} valid AppIDs")
    save_json(VALID, valid_ids)

    existing = load_json(APPS_MAP)
    existing_nums = set(int(k) for k in existing)
    todo = [a for a in valid_ids if a not in existing_nums]
    if todo:
        print(f"  Querying {len(todo)} unmapped IDs one by one...")
        delay = 1.0
        save_every = 500
        start_time = time.time()

        for idx, appid in enumerate(todo):
            line = f"  [{idx+1}/{len(todo)}] {appid}"

            retry_empty = 3
            retry_429 = 5
            while True:
                result = query_app_details(appid)

                if result == "unavailable":
                    existing[str(appid)] = {"type": None, "price": UNAVAILABLE_PRICE}
                    print(f"{line} → UNAVAILABLE")
                    break

                if result == "empty" and retry_empty > 0:
                    retry_empty -= 1
                    wait = 10 * (3 - retry_empty)
                    print(f"{line} [empty retry {wait}s]", end="", flush=True)
                    time.sleep(wait)
                    continue

                if result == "rate_limited" and retry_429 > 0:
                    retry_429 -= 1
                    delay = min(delay * 2, 10.0)
                    wait = int(min(60 * (5 - retry_429), 300))
                    print(f"{line} [429 wait {wait}s]", end="", flush=True)
                    time.sleep(wait)
                    continue

                if isinstance(result, dict):
                    existing[str(appid)] = result
                    delay = max(delay * 0.9, 0.5)
                    typ = result.get("type", "?")
                    prc = result.get("price", "?")
                    print(f"{line} → {typ} ({prc}¢)")
                    break

                print(f"{line} → SKIP ({result})")
                break

            if idx % save_every == 0 or idx == len(todo) - 1:
                save_json(APPS_MAP, existing)

            if idx % 100 == 0:
                elapsed = time.time() - start_time
                done = idx + 1
                rate = done / elapsed if elapsed > 0 else 0
                remain_h = (len(todo) - done) / rate / 3600 if rate > 0 else 0
                saved_tag = " [saved]" if idx % save_every == 0 and idx > 0 else ""
                print(f"  ETA: {remain_h:.1f}h remaining{saved_tag}")
            time.sleep(delay)
        print("  Phase 1 complete")
    else:
        print("  All valid IDs already mapped")

    # ── Phase 2: owned games ───────────────────────────────────────────────
    print("\n=== Phase 2: Owned games ===")
    owned = get_owned_games(cookies)
    if owned is None:
        print("  Failed. Need fresh cookies in config.json (steamLoginSecure, sessionid)")
        sys.exit(1)
    print(f"  {len(owned)} games owned")
    save_json(OWNED, owned)

    # ── Phase 3: free unowned non-DLC ─────────────────────────────────────
    print("\n=== Phase 3: Free unowned apps ===")
    owned_set = set(owned)
    free_ids = []
    for sid, info in existing.items():
        if info is None or info.get("type") == "dlc" or info.get("price", -1) != 0:
            continue
        if int(sid) not in owned_set:
            free_ids.append(int(sid))
    free_ids.sort()
    print(f"  {len(free_ids)} free unowned apps")
    save_json(FREE, free_ids)

    # ── Phase 4: add free licenses ─────────────────────────────────────────
    print("\n=== Phase 4: Adding free licenses ===")
    if not free_ids:
        print("  Nothing to add")
        sys.exit(0)

    prog = load_json(PHASE4_PROG)
    last = prog.get("last_appid")
    start = 0
    if last is not None:
        try:
            start = free_ids.index(last)
            start += 1  # resume AFTER last success
            print(f"  Resuming from after AppID {last} (index {start}/{len(free_ids)})")
        except ValueError:
            print(f"  last_appid {last} not in free list (already owned?), starting fresh")
            start = 0

    added = 0
    skipped = 0
    failed = 0

    rate_limit_wait = 300  # 5 min

    idx = start
    while idx < len(free_ids):
        appid = free_ids[idx]
        info = existing.get(str(appid))
        pid = info.get("packageid") if info else None

        if not pid:
            result = query_app_details(appid)
            if isinstance(result, dict) and result.get("packageid"):
                pid = result["packageid"]
                existing[str(appid)] = result

        if not pid:
            pid = extract_subid_from_store_page(appid, cookies)
            if pid:
                existing[str(appid)] = {"type": "game", "price": 0, "packageid": pid}

        if not pid:
            skipped += 1
            print(f"  [{idx + 1}/{len(free_ids)}] {appid} → SKIP (no package)")
            idx += 1
            time.sleep(2)
            continue

        print(f"  [{idx + 1}/{len(free_ids)}] SubID {pid} (app {appid})...", end=" ", flush=True)
        result = add_free_license(pid, appid, sessionid)
        if result == "rate_limited":
            print(f"RATE LIMITED → waiting {rate_limit_wait}s then retrying")
            time.sleep(rate_limit_wait)
            continue  # retry same appid
        elif result == "added":
            print("OK")
            added += 1
            prog["last_appid"] = appid
            save_json(PHASE4_PROG, prog)
            idx += 1
        else:
            print(f"FAILED ({result})")
            failed += 1
            idx += 1
        time.sleep(2)

    print(f"\n  Done! Added: {added}, Skipped (no pkg): {skipped}, Failed: {failed}")


if __name__ == "__main__":
    main()
